import argparse
import html
import json
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import mistune
from bs4 import BeautifulSoup
from tqdm import tqdm

# GitHub top-level routes that look like <owner>/<something> but are not repositories.
RESERVED_GITHUB_OWNERS = {
    "topics",
    "orgs",
    "organizations",
    "sponsors",
    "marketplace",
    "explore",
    "trending",
    "collections",
    "events",
    "features",
    "pricing",
    "about",
    "contact",
    "security",
    "login",
    "join",
    "settings",
    "notifications",
    "new",
    "search",
    "pulls",
    "issues",
    "codespaces",
    "copilot",
    "enterprise",
    "team",
    "readme",
    "customer-stories",
    "apps",
    "site",
    "users",
    "blog",
    "advisories",
    "watching",
    "stars",
    "dashboard",
    "account",
    "billing",
}

TOC_SECTION_NAMES = {"contents", "table of contents", "categories"}

FOOTER_SECTION_NAMES = {
    "contributing",
    "contribution",
    "contribute",
    "license",
    "licensing",
    "credits",
    "acknowledgements",
    "acknowledgments",
    "maintainers",
    "authors",
}

SELF_REF_GITHUB_SEGMENTS = {
    "blob",
    "tree",
    "raw",
    "actions",
    "commits",
    "commits.atom",
    "graphs",
    "pulls",
    "issues",
    "releases",
    "stargazers",
    "forks",
}

SOURCE_LINK_LABELS = {"source code", "source", "repo", "repository", "github"}

# Fixed bar width keeps both the bar and stats stationary when postfix length changes.
PROGRESS_BAR_FORMAT = "{l_bar}{bar:30}{r_bar}"


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _ast_to_text(node: dict[str, Any], skip_anchor_links: bool = False) -> str:
    ntype = node.get("type")
    if ntype in ("image", "inline_html", "block_html"):
        return ""
    if ntype in ("softbreak", "linebreak"):
        return " "
    if ntype == "link":
        url = node.get("attrs", {}).get("url", "")
        if skip_anchor_links and url.startswith("#"):
            return ""
    if "raw" in node:
        return node["raw"]
    if "children" in node:
        return "".join(_ast_to_text(child, skip_anchor_links=skip_anchor_links) for child in node["children"])
    return ""


def _clean_heading_name(node: dict[str, Any]) -> str:
    # Strip [TOC](#...) anchor links and emoji shortcodes common in awesome headings.
    text = _ast_to_text(node, skip_anchor_links=True)
    text = re.sub(r":[a-zA-Z0-9_+-]+:", "", text)
    return _clean_text(text)


def _clean_item_description(text: str) -> str:
    cleaned = _clean_text(text)
    # Strip leading status markers (e.g. `:zap:`, `⚠`) and dash/colon separators.
    cleaned = re.sub(r"^(?:(?::[a-zA-Z0-9_+-]+:|⚠|\*)\s*)*[-–—:]\s*", "", cleaned)
    return cleaned.strip()


def _clean_category_label(raw_text: str) -> tuple[str, str]:
    cleaned = _clean_text(re.sub(r":[a-zA-Z0-9_+-]+:", "", raw_text))
    if not cleaned:
        return "", ""

    dash_match = re.search(r"\s+[-–—]\s+", cleaned)
    if dash_match:
        name = cleaned[: dash_match.start()]
        description = cleaned[dash_match.end() :].strip()
    elif ": " in cleaned:
        name, description = cleaned.split(": ", 1)
        description = description.strip()
    else:
        name, description = cleaned, ""

    name = re.sub(r"[:–—-]+\s*$", "", name).strip()
    return name, description


def _unwrap_link(node: dict[str, Any]) -> dict[str, Any] | None:
    ntype = node.get("type")
    if ntype == "link":
        return node
    if ntype in ("strong", "emphasis"):
        for child in node.get("children", []):
            found = _unwrap_link(child)
            if found is not None:
                return found
    return None


def _find_first_link(children: list[dict[str, Any]]) -> tuple[int, dict[str, Any] | None]:
    for idx, child in enumerate(children):
        found = _unwrap_link(child)
        if found is not None:
            return idx, found
    return -1, None


def _title_to_slug(title: str) -> str:
    slug = title.lower().replace("c++", "cpp").replace("c#", "csharp")
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    return slug.strip("-")


def _extract_repo_from_badge_url(url: str) -> dict[str, str] | None:
    if not url:
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None

    host = (parsed.hostname or "").lower()
    segments = [seg for seg in parsed.path.split("/") if seg]
    owner, repo = "", ""

    if host == "img.shields.io" and len(segments) >= 4 and segments[0].lower() == "github":
        if len(segments) >= 6 and segments[1].lower() == "actions" and segments[2].lower() == "workflow":
            owner, repo = segments[4], segments[5]
        else:
            owner, repo = segments[2], segments[3]
    elif host in ("trackawesomelist.com", "www.trackawesomelist.com") and len(segments) >= 2:
        owner, repo = segments[0], segments[1]
    else:
        return None

    if not owner or not repo or owner.lower() in RESERVED_GITHUB_OWNERS:
        return None
    return {"owner": owner, "repo": repo}


def _classify_github_path(url: str) -> str:
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return "other"
    segments = [seg for seg in parsed.path.split("/") if seg]
    rest = segments[2:]
    if not rest:
        return "direct"
    if rest[0].lower() in SELF_REF_GITHUB_SEGMENTS:
        return "self_ref"
    return "other"


def _is_awesome_badge(link_url: str, img_src: str = "", img_alt: str = "") -> bool:
    repo = AwesomeParserMixin.extract_github_repo(link_url)
    if not repo or (repo["owner"].lower(), repo["repo"].lower()) != ("sindresorhus", "awesome"):
        return False
    if img_alt.strip().lower() == "awesome":
        return True
    src_lower = img_src.lower()
    if any(tok in src_lower for tok in ("awesome.re", "badge.svg", "awesome.png", "sindresorhus/awesome")):
        return True
    # Only treat an image-wrapped direct root link as the universal badge; RSS/commits links belong to the list itself.
    return bool(img_src) and _classify_github_path(link_url) == "direct"


def infer_source_url_from_filename(path: Path | str) -> str | None:
    """Infer canonical GitHub repo URL from an `<owner>-<repo>-README.md` filename."""
    stem = Path(path).stem
    match = re.match(r"^(.+)-readme$", stem, flags=re.IGNORECASE)
    if not match:
        return None

    base = match.group(1)
    if "-" not in base:
        return None

    owner = repo = ""
    parts = base.split("-")
    for i in range(1, len(parts)):
        left = "-".join(parts[:i])
        right = "-".join(parts[i:])
        if left.lower() == right.lower():
            owner, repo = left, right
            break

    if not owner:
        awesome_match = re.match(r"^([A-Za-z0-9_.-]+)-(awesome(?:-[A-Za-z0-9_.-]+)?)$", base, flags=re.IGNORECASE)
        if awesome_match:
            owner, repo = awesome_match.group(1), awesome_match.group(2)
        else:
            owner, repo = base.split("-", 1)

    if not owner or not repo or owner.lower() in RESERVED_GITHUB_OWNERS:
        return None
    return f"https://github.com/{owner}/{repo}"


class AwesomeParserMixin:
    """AST-based Markdown parser for awesome lists."""

    _ast_markdown = mistune.create_markdown(renderer="ast")

    @staticmethod
    def extract_github_repo(url: str | None) -> dict[str, str] | None:
        if not url:
            return None
        try:
            parsed = urlparse(url.strip())
        except ValueError:
            return None

        if parsed.scheme not in ("http", "https"):
            return None

        host = (parsed.hostname or "").lower()
        if host not in ("github.com", "www.github.com"):
            return None

        segments = [seg for seg in parsed.path.split("/") if seg]
        if len(segments) < 2:
            return None

        owner, repo = segments[0], segments[1]
        if owner.lower() in RESERVED_GITHUB_OWNERS:
            return None

        if repo.endswith(".git"):
            repo = repo[:-4]

        if not owner or not repo:
            return None

        return {"owner": owner, "repo": repo}

    def _find_source_github(self, children: list[dict[str, Any]]) -> dict[str, str] | None:
        # Many self-hosted items link to a project homepage first and put the repo in a trailing "(Source Code)" link.
        for node in children:
            if node.get("type") == "link":
                label = _clean_text(_ast_to_text(node)).lower()
                if label in SOURCE_LINK_LABELS:
                    repo = self.extract_github_repo(node.get("attrs", {}).get("url", ""))
                    if repo:
                        return repo
            if "children" in node:
                found = self._find_source_github(node["children"])
                if found:
                    return found
        return None

    def _extract_title_and_description(self, preamble_nodes: list[dict[str, Any]]) -> tuple[str, str]:
        title = ""
        desc_parts: list[str] = []
        blockquote_desc = ""
        html_chunks: list[str] = []

        for node in preamble_nodes:
            ntype = node.get("type")
            if ntype == "heading" and node.get("attrs", {}).get("level") == 1 and not title:
                title = _clean_heading_name(node)
            elif ntype == "paragraph":
                children = node.get("children", [])
                if len(children) == 1 and children[0].get("type") == "strong":
                    strong_text = _clean_text(_ast_to_text(node))
                    if strong_text.endswith(":"):
                        continue
                text = _clean_text(_ast_to_text(node))
                if text:
                    desc_parts.append(text)
            elif ntype == "block_quote":
                text = _clean_text(_ast_to_text(node))
                if text and not blockquote_desc:
                    blockquote_desc = text
            elif ntype == "block_html":
                html_chunks.append(node.get("raw", ""))

        # Prefer blockquotes that describe the list itself over sponsor/slack intro paragraphs.
        if blockquote_desc and any(kw in blockquote_desc.lower() for kw in ("curated list", "awesome", "collection")):
            description = blockquote_desc
        elif desc_parts:
            description = desc_parts[0]
        else:
            description = ""

        # Fall back to HTML headers for lists whose banner/intro is raw HTML.
        if (not title or not description) and html_chunks:
            soup = BeautifulSoup("\n".join(html_chunks), "html.parser")
            if not title:
                h1 = soup.find("h1")
                if h1 and _clean_text(h1.get_text()):
                    title = _clean_text(h1.get_text())
            if not title:
                for img in soup.find_all("img", alt=True):
                    alt = _clean_text(str(img["alt"]))
                    if alt and alt.lower() not in ("master", "logo", "badge", "pull requests") and "license" not in alt.lower():
                        title = alt
                        break
            if not title:
                a_tag = soup.find("a", href=True)
                if a_tag:
                    gh = self.extract_github_repo(str(a_tag["href"]))
                    if gh:
                        title = gh["repo"].replace("-", " ").title()
            if not description:
                heading = soup.find(["h3", "h4"])
                if heading and _clean_text(heading.get_text()):
                    description = _clean_text(heading.get_text())
                else:
                    for p_tag in soup.find_all("p"):
                        p_text = _clean_text(p_tag.get_text())
                        if p_text and not any(
                            skip in p_text.lower()
                            for skip in ("special thanks", "supported by", "what is an awesome list")
                        ):
                            description = p_text
                            break

        return title, description

    def _parse_list_node(self, list_node: dict[str, Any]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for child in list_node.get("children", []):
            if child.get("type") != "list_item":
                continue
            item = self._parse_list_item(child)
            if item is not None:
                items.append(item)
        return items

    def _parse_list_item(self, li_node: dict[str, Any]) -> dict[str, Any] | None:
        inline_children: list[dict[str, Any]] = []
        sub_items: list[dict[str, Any]] = []

        for child in li_node.get("children", []):
            ctype = child.get("type")
            if ctype in ("block_text", "paragraph"):
                if not inline_children:
                    inline_children = child.get("children", [])
            elif ctype == "list":
                sub_items.extend(self._parse_list_node(child))

        idx, link_node = _find_first_link(inline_children)
        if link_node is not None:
            url = link_node.get("attrs", {}).get("url", "").strip()
            if url.startswith("#"):
                # Keep anchor-only bullets (e.g. "- [Category](#cat)") when they wrap real child items.
                if not sub_items:
                    return None
            else:
                link_name = _clean_text(_ast_to_text(link_node))
                if idx == 0:
                    name = link_name
                    rest_text = "".join(_ast_to_text(c) for c in inline_children[idx + 1 :])
                    description = _clean_item_description(rest_text)
                else:
                    # Handles "Label - [link](url)" entries such as license lists or DB drivers.
                    prefix = _clean_text("".join(_ast_to_text(c) for c in inline_children[:idx]))
                    prefix = re.sub(r"[-–—:]\s*$", "", prefix).strip()
                    rest_text = _clean_item_description("".join(_ast_to_text(c) for c in inline_children[idx + 1 :]))
                    if prefix:
                        name = prefix
                        description = f"{link_name} - {rest_text}" if rest_text else link_name
                    else:
                        name = link_name
                        description = rest_text

                if not name:
                    return None

                github = self.extract_github_repo(url)
                if github is None:
                    github = self._find_source_github(inline_children[idx + 1 :])

                return {
                    "name": name,
                    "url": url,
                    "description": description,
                    "github": github,
                    "sub_items": sub_items,
                }

        # Keep non-link bullets (and anchor links that group real sub-items) as category items.
        if not sub_items:
            return None

        raw_text = "".join(_ast_to_text(c) for c in inline_children)
        name, description = _clean_category_label(raw_text)
        if not name:
            return None

        return {
            "name": name,
            "url": None,
            "description": description,
            "github": None,
            "sub_items": sub_items,
        }

    def _parse_html_items(self, raw_html: str) -> list[dict[str, Any]]:
        # Some lists format entries inside `<p>...<a href="..."><b>Name</b></a> - desc<br>...</p>` blocks.
        stripped = raw_html.strip()
        if not re.match(r"^<p>\s*", stripped, flags=re.IGNORECASE):
            return []

        inner = re.sub(r"^<p>\s*|\s*</p>\s*$", "", stripped, flags=re.IGNORECASE)
        parts = re.split(r"<br\s*/?>", inner, flags=re.IGNORECASE)
        items: list[dict[str, Any]] = []

        for part in parts:
            part = part.strip()
            if not part:
                continue
            soup = BeautifulSoup(part, "html.parser")
            a_tag = soup.find("a", href=True)
            if not a_tag:
                continue
            url = str(a_tag["href"]).strip()
            if url.startswith("#"):
                continue
            name = _clean_text(a_tag.get_text())
            if not name:
                continue
            a_tag.extract()
            description = _clean_item_description(soup.get_text())
            items.append(
                {
                    "name": name,
                    "url": url,
                    "description": description,
                    "github": self.extract_github_repo(url),
                    "sub_items": [],
                }
            )
        return items

    @staticmethod
    def _prune_toc_sections(sections: list[dict[str, Any]]) -> list[dict[str, Any]]:
        pruned: list[dict[str, Any]] = []
        for sec in sections:
            sec["subsections"] = AwesomeParserMixin._prune_toc_sections(sec["subsections"])
            if sec["name"].lower() in TOC_SECTION_NAMES and not sec["items"] and not sec["subsections"]:
                continue
            pruned.append(sec)
        return pruned

    def _collect_url_candidates(
        self,
        nodes: list[dict[str, Any]],
        *,
        is_footer: bool,
        record: Any,
    ) -> None:
        direct_signal = "footer_self_ref" if is_footer else "preamble_direct"
        self_ref_signal = "footer_self_ref" if is_footer else "preamble_self_ref"

        def handle_link(link_url: str, img_src: str = "", img_alt: str = "") -> None:
            if not link_url or _is_awesome_badge(link_url, img_src, img_alt):
                return
            if img_src:
                badge_repo = _extract_repo_from_badge_url(img_src)
                if badge_repo:
                    record(badge_repo, "preamble_badge")
            link_badge = _extract_repo_from_badge_url(link_url)
            if link_badge:
                record(link_badge, "preamble_badge")
            gh_repo = self.extract_github_repo(link_url)
            if gh_repo:
                kind = _classify_github_path(link_url)
                if kind == "self_ref":
                    record(gh_repo, self_ref_signal)
                elif kind == "direct":
                    record(gh_repo, direct_signal)

        def scan_html(raw_html: str) -> None:
            if not raw_html or ("<a" not in raw_html.lower() and "<img" not in raw_html.lower()):
                return
            soup = BeautifulSoup(raw_html, "html.parser")
            for a_tag in soup.find_all("a", href=True):
                img = a_tag.find("img")
                img_src = str(img.get("src", "")) if img else ""
                img_alt = str(img.get("alt", "")) if img else ""
                handle_link(str(a_tag["href"]), img_src=img_src, img_alt=img_alt)
            for img in soup.find_all("img", src=True):
                if img.find_parent("a") is None:
                    badge_repo = _extract_repo_from_badge_url(str(img["src"]))
                    if badge_repo:
                        record(badge_repo, "preamble_badge")

        def walk_inline(children: list[dict[str, Any]], check_inspiration: bool) -> None:
            preceding_parts: list[str] = []
            for child in children:
                ctype = child.get("type")
                if ctype == "link":
                    preceding = "".join(preceding_parts).lower()
                    if check_inspiration and any(
                        phrase in preceding for phrase in ("inspired by", "based on", "similar to")
                    ):
                        preceding_parts.append(_ast_to_text(child))
                        continue
                    link_url = child.get("attrs", {}).get("url", "").strip()
                    img_src = ""
                    img_alt = ""
                    for sub in child.get("children", []):
                        if sub.get("type") == "image":
                            img_src = sub.get("attrs", {}).get("url", "").strip()
                            img_alt = "".join(_ast_to_text(c) for c in sub.get("children", []))
                            break
                    handle_link(link_url, img_src=img_src, img_alt=img_alt)
                    preceding_parts.append(_ast_to_text(child))
                elif ctype == "image":
                    badge_repo = _extract_repo_from_badge_url(child.get("attrs", {}).get("url", ""))
                    if badge_repo:
                        record(badge_repo, "preamble_badge")
                elif ctype == "inline_html":
                    scan_html(child.get("raw", ""))
                elif "children" in child:
                    walk_inline(child["children"], check_inspiration=check_inspiration)
                    preceding_parts.append(_ast_to_text(child))
                else:
                    preceding_parts.append(_ast_to_text(child))

        for node in nodes:
            ntype = node.get("type")
            if ntype in ("block_html", "inline_html"):
                scan_html(node.get("raw", ""))
            elif ntype in ("paragraph", "block_quote"):
                walk_inline(node.get("children", []), check_inspiration=True)
            elif "children" in node:
                if ntype in ("heading",):
                    walk_inline(node.get("children", []), check_inspiration=False)
                else:
                    self._collect_url_candidates(node.get("children", []), is_footer=is_footer, record=record)

    def _detect_source_url(
        self,
        preamble_nodes: list[dict[str, Any]],
        body_nodes: list[dict[str, Any]],
        title: str,
    ) -> str | None:
        # Score distinct signal types per repo so a lone "inspired by" or badge link does not win.
        candidates: dict[tuple[str, str], dict[str, Any]] = {}

        def record(repo_dict: dict[str, str], signal: str) -> None:
            owner, repo = repo_dict["owner"], repo_dict["repo"]
            key = (owner.lower(), repo.lower())
            entry = candidates.get(key)
            if entry is None:
                entry = {"owner": owner, "repo": repo, "signals": set(), "count": 0}
                candidates[key] = entry
            entry["signals"].add(signal)
            entry["count"] += 1

        self._collect_url_candidates(preamble_nodes, is_footer=False, record=record)

        footer_nodes: list[dict[str, Any]] = []
        footer_level: int | None = None
        for node in body_nodes:
            if node.get("type") == "heading":
                level = node.get("attrs", {}).get("level", 2)
                heading_name = _clean_heading_name(node).lower()
                if heading_name in FOOTER_SECTION_NAMES:
                    footer_level = level
                    continue
                if footer_level is not None and level <= footer_level:
                    footer_level = None
            elif footer_level is not None:
                footer_nodes.append(node)

        if footer_nodes:
            self._collect_url_candidates(footer_nodes, is_footer=True, record=record)

        if not candidates:
            return None

        signal_weights = {
            "preamble_self_ref": 3,
            "preamble_badge": 3,
            "preamble_direct": 1,
            "footer_self_ref": 4,
        }
        title_slug = _title_to_slug(title)

        def score(entry: dict[str, Any]) -> tuple[int, int]:
            total = sum(signal_weights.get(sig, 0) for sig in entry["signals"])
            repo_lower = entry["repo"].lower()
            if title_slug and (
                repo_lower == title_slug or repo_lower.replace("-", "") == title_slug.replace("-", "")
            ):
                total += 10
            return total, entry["count"]

        best = max(candidates.values(), key=score)
        return f"https://github.com/{best['owner']}/{best['repo']}"

    def parse_awesome_markdown(self, md_text: str, source_url: str | None = None) -> dict[str, Any]:
        """Parse an awesome-list Markdown document into sections and items."""
        ast = self._ast_markdown(md_text)

        first_h2_idx = len(ast)
        for idx, node in enumerate(ast):
            if node.get("type") == "heading" and node.get("attrs", {}).get("level", 0) >= 2:
                first_h2_idx = idx
                break

        preamble_nodes = ast[:first_h2_idx]
        body_nodes = ast[first_h2_idx:]

        title, description = self._extract_title_and_description(preamble_nodes)
        resolved_source_url = (
            source_url.strip()
            if source_url and source_url.strip()
            else self._detect_source_url(preamble_nodes, body_nodes, title)
        )

        sections: list[dict[str, Any]] = []
        stack: list[dict[str, Any]] = []
        has_items_in_current = False

        for node in body_nodes:
            ntype = node.get("type")
            if ntype == "heading":
                level = node["attrs"]["level"]
                name = _clean_heading_name(node)
                sec: dict[str, Any] = {
                    "name": name,
                    "level": level,
                    "description": "",
                    "items": [],
                    "subsections": [],
                }
                while stack and stack[-1]["level"] >= level:
                    stack.pop()
                if stack:
                    stack[-1]["subsections"].append(sec)
                else:
                    sections.append(sec)
                stack.append(sec)
                has_items_in_current = False
            elif stack:
                current = stack[-1]
                if ntype == "list":
                    parsed_items = self._parse_list_node(node)
                    if parsed_items:
                        current["items"].extend(parsed_items)
                        has_items_in_current = True
                elif ntype == "block_html":
                    parsed_items = self._parse_html_items(node.get("raw", ""))
                    if parsed_items:
                        current["items"].extend(parsed_items)
                        has_items_in_current = True
                elif ntype == "paragraph" and not has_items_in_current and not current["subsections"]:
                    children = node.get("children", [])
                    if len(children) == 1 and children[0].get("type") == "strong":
                        continue
                    para_text = _clean_text(_ast_to_text(node))
                    if not para_text or "back to top" in para_text.lower():
                        continue
                    current["description"] = (
                        f"{current['description']} {para_text}".strip()
                        if current["description"]
                        else para_text
                    )

        sections = self._prune_toc_sections(sections)

        return {
            "title": title,
            "description": description,
            "source_url": resolved_source_url,
            "sections": sections,
        }


_DEFAULT_PARSER = AwesomeParserMixin()


def parse_awesome_markdown(md_text: str, source_url: str | None = None) -> dict[str, Any]:
    return _DEFAULT_PARSER.parse_awesome_markdown(md_text, source_url=source_url)


def _count_stats(sections: list[dict[str, Any]]) -> tuple[int, int, int]:
    sec_count = 0
    item_count = 0
    gh_count = 0

    def walk_items(items: list[dict[str, Any]]) -> tuple[int, int]:
        ic, gc = 0, 0
        for item in items:
            ic += 1
            if item.get("github") is not None:
                gc += 1
            sub_ic, sub_gc = walk_items(item.get("sub_items", []))
            ic += sub_ic
            gc += sub_gc
        return ic, gc

    for sec in sections:
        sec_count += 1
        ic, gc = walk_items(sec.get("items", []))
        item_count += ic
        gh_count += gc
        sub_sc, sub_ic, sub_gc = _count_stats(sec.get("subsections", []))
        sec_count += sub_sc
        item_count += sub_ic
        gh_count += sub_gc

    return sec_count, item_count, gh_count


def run_stage1(
    samples_dir: Path,
    outputs_dir: Path,
    sample_filter: str | None = None,
    source_url: str | None = None,
    enrich: bool = False,
    limit: int | None = None,
    include_contributors: bool = True,
    max_contributors: int = 100,
    cache_file: Path = Path(".cache/github_cache.json"),
    cache_ttl: int = 86400,
    show_progress: bool = False,
) -> None:
    outputs_dir.mkdir(parents=True, exist_ok=True)
    sample_files = sorted(samples_dir.glob("*.md"))
    if sample_filter:
        sample_files = [p for p in sample_files if sample_filter in p.name]

    enricher = None
    if enrich:
        from github_enricher import GitHubEnricherMixin

        enricher = GitHubEnricherMixin(
            cache_path=cache_file,
            cache_ttl=cache_ttl,
            include_contributors=include_contributors,
            max_contributors=max_contributors,
        )

    file_bar = tqdm(
        sample_files,
        desc="Parsing samples",
        unit="file",
        bar_format=PROGRESS_BAR_FORMAT,
        disable=not show_progress,
        leave=False,
    )

    try:
        for sample_path in file_bar:
            file_bar.set_postfix_str(sample_path.name, refresh=False)
            md_text = sample_path.read_text(encoding="utf-8")
            parsed = parse_awesome_markdown(md_text, source_url=source_url)
            if parsed["source_url"] is None:
                parsed["source_url"] = infer_source_url_from_filename(sample_path)
            if enricher is not None:
                enricher.enrich_awesome_data(
                    parsed,
                    limit=limit,
                    show_progress=show_progress,
                    progress_desc=f"Enriching {sample_path.name}",
                )

            out_path = outputs_dir / f"{sample_path.stem}.json"
            out_path.write_text(json.dumps(parsed, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

            sec_count, item_count, gh_count = _count_stats(parsed["sections"])
            tqdm.write(
                f"{sample_path.name} -> {out_path.name} | "
                f"title={parsed['title']!r} | sections={sec_count}, items={item_count}, github={gh_count}"
            )
    finally:
        file_bar.close()
        if enricher is not None:
            enricher.close()


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Parse awesome-list Markdown files into JSON.")
    parser.add_argument("--sample", type=str, default=None, help="Only process sample filenames containing this text.")
    parser.add_argument("--source-url", type=str, default=None, help="Explicit source repository URL for parsed lists.")
    parser.add_argument("--enrich", action="store_true", help="Run Stage 2 GitHub metadata enrichment.")
    parser.add_argument("--limit", type=int, default=None, help="Max GitHub repos to enrich per file.")
    parser.add_argument("--no-contributors", action="store_true", help="Skip contributors fetch in Stage 2.")
    parser.add_argument(
        "--max-contributors",
        type=int,
        default=100,
        help="Max contributors to include per repo in Stage 2 (default: 100).",
    )
    parser.add_argument("--cache-file", type=Path, default=Path(".cache/github_cache.json"), help="Stage 2 cache file.")
    parser.add_argument("--cache-ttl", type=int, default=86400, help="Stage 2 cache TTL in seconds.")
    parser.add_argument("--no-progress", action="store_true", help="Disable progress bars.")
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    base_dir = Path(__file__).resolve().parent
    args = _build_cli_parser().parse_args(argv)
    run_stage1(
        base_dir / "samples",
        base_dir / "outputs",
        sample_filter=args.sample,
        source_url=args.source_url,
        enrich=args.enrich,
        limit=args.limit,
        include_contributors=not args.no_contributors,
        max_contributors=args.max_contributors,
        cache_file=args.cache_file,
        cache_ttl=args.cache_ttl,
        show_progress=not args.no_progress,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
