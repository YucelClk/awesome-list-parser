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


def _find_first_link(children: list[dict[str, Any]]) -> tuple[int, dict[str, Any] | None]:
    for idx, child in enumerate(children):
        ctype = child.get("type")
        if ctype == "link":
            return idx, child
        if ctype in ("strong", "emphasis"):
            for grandchild in child.get("children", []):
                if grandchild.get("type") == "link":
                    return idx, grandchild
    return -1, None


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
                return None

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

        # Keep non-link bullets only when they group nested sub-items (e.g. "- Synchronous").
        if not sub_items:
            return None

        raw_text = _clean_text("".join(_ast_to_text(c) for c in inline_children))
        if " - " in raw_text:
            name, description = raw_text.split(" - ", 1)
            name, description = name.strip(), description.strip()
        else:
            name, description = raw_text, ""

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

    def parse_awesome_markdown(self, md_text: str) -> dict[str, Any]:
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
            "sections": sections,
        }


_DEFAULT_PARSER = AwesomeParserMixin()


def parse_awesome_markdown(md_text: str) -> dict[str, Any]:
    return _DEFAULT_PARSER.parse_awesome_markdown(md_text)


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
    enrich: bool = False,
    limit: int | None = None,
    include_contributors: bool = True,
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
            parsed = parse_awesome_markdown(md_text)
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
    parser.add_argument("--enrich", action="store_true", help="Run Stage 2 GitHub metadata enrichment.")
    parser.add_argument("--limit", type=int, default=None, help="Max GitHub repos to enrich per file.")
    parser.add_argument("--no-contributors", action="store_true", help="Skip contributors_count fetch in Stage 2.")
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
        enrich=args.enrich,
        limit=args.limit,
        include_contributors=not args.no_contributors,
        cache_file=args.cache_file,
        cache_ttl=args.cache_ttl,
        show_progress=not args.no_progress,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
