import argparse
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests
from tqdm import tqdm

try:
    from dotenv import dotenv_values
except ImportError:
    dotenv_values = None

logger = logging.getLogger(__name__)

GITHUB_API_BASE = "https://api.github.com"
DEFAULT_CACHE_PATH = Path(".cache/github_cache.json")
DEFAULT_CACHE_TTL = 86400
DEFAULT_MAX_CONTRIBUTORS = 100
PLACEHOLDER_TOKEN = "your_token_here"
CACHEABLE_STATUSES = {"ok", "not_found", "moved"}
# Fixed bar width keeps both the bar and stats stationary when postfix length changes.
PROGRESS_BAR_FORMAT = "{l_bar}{bar:30}{r_bar}"


def _read_dotenv_token(env_path: Path = Path(".env")) -> str:
    if not env_path.is_file():
        return ""
    if dotenv_values is not None:
        return str(dotenv_values(env_path).get("GITHUB_TOKEN") or "").strip()
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        if key.strip() == "GITHUB_TOKEN":
            return val.strip().strip('"').strip("'")
    return ""


def _empty_metadata(owner: str, repo: str, status: str) -> dict[str, Any]:
    return {
        "owner": owner,
        "repo": repo,
        "status": status,
        "stars": None,
        "forks": None,
        "contributors_count": None,
        "contributors": [] if status == "not_found" else None,
        "license": None,
        "language": None,
        "archived": None,
        "last_pushed_at": None,
    }


def _is_rate_limited_response(resp: requests.Response) -> bool:
    if resp.status_code == 429:
        return True
    if resp.status_code == 403:
        if resp.headers.get("X-RateLimit-Remaining") == "0":
            return True
        if "rate limit" in resp.text.lower():
            return True
    return False


def _parse_last_page_info(link_header: str) -> tuple[int | None, int | None]:
    # GitHub returns <url>; rel="last" when total items > per_page.
    match = re.search(r'<([^>]+)>;\s*rel="last"', link_header)
    if not match:
        return None, None
    query = parse_qs(urlparse(match.group(1)).query)
    pages = query.get("page")
    if not pages:
        return None, None
    try:
        last_page = int(pages[0])
    except ValueError:
        return None, None
    per_page = None
    per_pages = query.get("per_page")
    if per_pages:
        try:
            per_page = int(per_pages[0])
        except ValueError:
            per_page = None
    return last_page, per_page


def _parse_last_page_from_link(link_header: str) -> int | None:
    return _parse_last_page_info(link_header)[0]


class GitHubEnricherMixin:
    """Enriches parsed awesome-list items with GitHub REST API metadata."""

    github_token: str | None = None
    cache_path: Path | str | None = DEFAULT_CACHE_PATH
    cache_ttl: int = DEFAULT_CACHE_TTL
    include_contributors: bool = True
    max_contributors: int = DEFAULT_MAX_CONTRIBUTORS
    request_timeout: float = 10.0
    _enricher_ready: bool = False

    def __init__(
        self,
        github_token: str | None = None,
        cache_path: Path | str | None = DEFAULT_CACHE_PATH,
        cache_ttl: int = DEFAULT_CACHE_TTL,
        include_contributors: bool = True,
        max_contributors: int = DEFAULT_MAX_CONTRIBUTORS,
        request_timeout: float = 10.0,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.github_token = github_token
        self.cache_path = Path(cache_path) if cache_path is not None else None
        self.cache_ttl = cache_ttl
        self.include_contributors = include_contributors
        self.max_contributors = max_contributors
        self.request_timeout = request_timeout
        self._enricher_ready = False
        self._init_enricher()

    def close(self) -> None:
        if getattr(self, "_enricher_ready", False):
            self._session.close()

    def __enter__(self) -> "GitHubEnricherMixin":
        self._init_enricher()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def _init_enricher(self) -> None:
        # Lazy setup lets subclasses mix this in without calling super().__init__().
        if self._enricher_ready:
            return

        if self.cache_path is not None:
            self.cache_path = Path(self.cache_path)

        raw_token = self.github_token if self.github_token is not None else os.getenv("GITHUB_TOKEN") or _read_dotenv_token()
        token = raw_token.strip()
        if not token or token == PLACEHOLDER_TOKEN:
            token = ""
            logger.warning(
                "GITHUB_TOKEN not found in environment or .env; using unauthenticated requests (60 req/hr limit)."
            )

        self._session = requests.Session()
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "awesome-list-parser",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._session.headers.update(headers)

        self._cache: dict[str, dict[str, Any]] = self._load_cache()
        self._cache_dirty = False
        self._fetches_since_save = 0
        self._rate_limited = False
        self._enricher_ready = True

    def _load_cache(self) -> dict[str, dict[str, Any]]:
        if self.cache_path is None or not self.cache_path.is_file():
            return {}
        try:
            raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to read cache %s: %s", self.cache_path, exc)
            return {}

    def _save_cache(self) -> None:
        if self.cache_path is None or not self._cache_dirty:
            return
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        # Write to a sibling temp file then swap so an interrupted run never corrupts the cache.
        tmp_path = self.cache_path.with_suffix(".tmp")
        tmp_path.write_text(
            json.dumps(self._cache, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, self.cache_path)
        self._cache_dirty = False
        self._fetches_since_save = 0

    def _get_cached_entry(self, owner: str, repo: str) -> dict[str, Any] | None:
        key = f"{owner.lower()}/{repo.lower()}"
        entry = self._cache.get(key)
        if not isinstance(entry, dict):
            return None
        fetched_at = entry.get("fetched_at")
        if not isinstance(fetched_at, (int, float)):
            return None
        if (time.time() - fetched_at) >= self.cache_ttl:
            return None
        return entry

    def _store_cache_entry(
        self,
        owner: str,
        repo: str,
        metadata: dict[str, Any],
        include_contributors: bool,
    ) -> None:
        if metadata.get("status") not in CACHEABLE_STATUSES:
            return
        entry = {
            "fetched_at": time.time(),
            "include_contributors": include_contributors,
            "data": metadata,
        }
        orig_key = f"{owner.lower()}/{repo.lower()}"
        self._cache[orig_key] = entry
        canon_owner = metadata.get("owner") or owner
        canon_repo = metadata.get("repo") or repo
        canon_key = f"{canon_owner.lower()}/{canon_repo.lower()}"
        if canon_key != orig_key:
            self._cache[canon_key] = entry
        self._cache_dirty = True
        self._fetches_since_save += 1
        if self._fetches_since_save >= 25:
            self._save_cache()

    def _fetch_contributors_page(self, owner: str, repo: str) -> tuple[int | None, list[dict[str, Any]]]:
        self._init_enricher()
        if self._rate_limited:
            return None, []

        url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/contributors"
        # per_page=100 gets top 100 contributors and lets us estimate total count from Link rel="last" in one call.
        try:
            resp = self._session.get(
                url,
                params={"per_page": 100},
                timeout=self.request_timeout,
            )
        except requests.Timeout:
            logger.warning("Contributors request timed out for %s/%s", owner, repo)
            return None, []
        except requests.RequestException as exc:
            logger.warning("Contributors request failed for %s/%s: %s", owner, repo, exc)
            return None, []

        if resp.status_code == 204:
            return 0, []

        if _is_rate_limited_response(resp):
            self._rate_limited = True
            logger.warning("Rate limited while fetching contributors for %s/%s", owner, repo)
            return None, []

        # GitHub returns 403 for huge repos whose contributor list is too big to compute via REST.
        if resp.status_code != 200:
            return None, []

        try:
            payload = resp.json()
        except (json.JSONDecodeError, ValueError):
            return None, []
        if not isinstance(payload, list):
            return None, []

        contributors: list[dict[str, Any]] = []
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            login = entry.get("login")
            if not login:
                continue
            contributors.append(
                {
                    "username": login,
                    "url": entry.get("html_url") or f"https://github.com/{login}",
                    "contributions": entry.get("contributions", 0),
                }
            )

        last_page, link_per_page = _parse_last_page_info(resp.headers.get("Link", ""))
        if last_page is not None:
            contributors_count = last_page * (link_per_page or 100)
        else:
            contributors_count = len(payload)

        return contributors_count, contributors

    def fetch_contributors(
        self,
        owner: str,
        repo: str,
        max_contributors: int | None = None,
    ) -> tuple[int | None, list[dict[str, Any]]]:
        count, contributors = self._fetch_contributors_page(owner, repo)
        cap = max(self.max_contributors if max_contributors is None else max_contributors, 0)
        return count, contributors[:cap]

    def fetch_contributors_count(self, owner: str, repo: str) -> int | None:
        return self._fetch_contributors_page(owner, repo)[0]

    def fetch_repo_metadata(
        self,
        owner: str,
        repo: str,
        include_contributors: bool | None = None,
        max_contributors: int | None = None,
    ) -> dict[str, Any]:
        self._init_enricher()
        want_contributors = self.include_contributors if include_contributors is None else include_contributors
        cap = max(self.max_contributors if max_contributors is None else max_contributors, 0)

        cached = self._get_cached_entry(owner, repo)
        if cached is not None:
            data = dict(cached["data"])
            has_contributors = isinstance(data.get("contributors"), list)
            # Legacy cache entries predating `contributors` are treated as stale when contributors are requested.
            if (
                want_contributors
                and data.get("status") in ("ok", "moved")
                and (not cached.get("include_contributors", False) or not has_contributors)
            ):
                if not self._rate_limited:
                    canon_owner = data.get("owner") or owner
                    canon_repo = data.get("repo") or repo
                    count, contribs = self._fetch_contributors_page(canon_owner, canon_repo)
                    data["contributors_count"] = count
                    data["contributors"] = contribs
                    if not self._rate_limited:
                        self._store_cache_entry(owner, repo, dict(data), include_contributors=True)
                else:
                    data["contributors"] = []

            if not want_contributors:
                data["contributors"] = []
            elif isinstance(data.get("contributors"), list):
                data["contributors"] = list(data["contributors"][:cap])
            elif data.get("status") == "not_found":
                data["contributors"] = []
            else:
                data.setdefault("contributors", None)
            return data

        if self._rate_limited:
            return _empty_metadata(owner, repo, status="rate_limited")

        url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}"
        try:
            resp = self._session.get(url, timeout=self.request_timeout, allow_redirects=True)
        except requests.Timeout:
            logger.warning("Request timed out for %s/%s", owner, repo)
            return _empty_metadata(owner, repo, status="timeout")
        except requests.RequestException as exc:
            logger.warning("Request failed for %s/%s: %s", owner, repo, exc)
            return _empty_metadata(owner, repo, status="error")

        if _is_rate_limited_response(resp):
            self._rate_limited = True
            reset_at = resp.headers.get("X-RateLimit-Reset") or resp.headers.get("Retry-After")
            hint = f" (reset/retry: {reset_at})" if reset_at else ""
            logger.warning("GitHub rate limit hit at %s/%s%s", owner, repo, hint)
            return _empty_metadata(owner, repo, status="rate_limited")

        if resp.status_code in (404, 410, 451):
            meta = _empty_metadata(owner, repo, status="not_found")
            self._store_cache_entry(owner, repo, meta, include_contributors=want_contributors)
            return meta

        if resp.status_code != 200:
            logger.warning("HTTP %s for %s/%s", resp.status_code, owner, repo)
            return _empty_metadata(owner, repo, status="error")

        try:
            payload = resp.json()
        except (json.JSONDecodeError, ValueError):
            return _empty_metadata(owner, repo, status="error")

        canon_owner = (payload.get("owner") or {}).get("login") or owner
        canon_repo = payload.get("name") or repo
        moved = bool(getattr(resp, "history", None)) or (canon_owner.lower(), canon_repo.lower()) != (
            owner.lower(),
            repo.lower(),
        )
        license_info = payload.get("license") or {}
        if want_contributors:
            contributors_count, contributors = self._fetch_contributors_page(canon_owner, canon_repo)
            fetched_contributors_ok = not self._rate_limited
        else:
            contributors_count, contributors = None, []
            fetched_contributors_ok = False

        metadata = {
            "owner": canon_owner,
            "repo": canon_repo,
            "status": "moved" if moved else "ok",
            "stars": payload.get("stargazers_count"),
            "forks": payload.get("forks_count"),
            "contributors_count": contributors_count,
            "contributors": contributors,
            "license": license_info.get("spdx_id"),
            "language": payload.get("language"),
            "archived": payload.get("archived"),
            "last_pushed_at": payload.get("pushed_at"),
        }
        self._store_cache_entry(owner, repo, metadata, include_contributors=fetched_contributors_ok)
        result = dict(metadata)
        result["contributors"] = list(contributors[:cap])
        return result

    def enrich_awesome_data(
        self,
        data: dict[str, Any],
        limit: int | None = None,
        include_contributors: bool | None = None,
        max_contributors: int | None = None,
        show_progress: bool = False,
        progress_desc: str = "Enriching repos",
    ) -> dict[str, Any]:
        """Enrich items with GitHub metadata in place, optionally capping at limit repos."""
        self._init_enricher()
        enriched_count = 0
        total_repos = _count_github_repos(data.get("sections") or [])
        target_total = min(total_repos, limit) if limit is not None else total_repos
        pbar = tqdm(
            total=target_total,
            desc=progress_desc,
            unit="repo",
            bar_format=PROGRESS_BAR_FORMAT,
            disable=not show_progress or target_total == 0,
            leave=False,
        )

        def walk_items(items: list[dict[str, Any]]) -> None:
            nonlocal enriched_count
            for item in items:
                gh = item.get("github")
                if gh and gh.get("owner") and gh.get("repo"):
                    if limit is None or enriched_count < limit:
                        pbar.set_postfix_str(f"{gh['owner']}/{gh['repo']}", refresh=False)
                        item["github"] = self.fetch_repo_metadata(
                            gh["owner"],
                            gh["repo"],
                            include_contributors=include_contributors,
                            max_contributors=max_contributors,
                        )
                        enriched_count += 1
                        pbar.update(1)
                walk_items(item.get("sub_items") or [])

        def walk_sections(sections: list[dict[str, Any]]) -> None:
            for sec in sections:
                walk_items(sec.get("items") or [])
                walk_sections(sec.get("subsections") or [])

        try:
            walk_sections(data.get("sections") or [])
        finally:
            pbar.close()
            self._save_cache()

        return data


def enrich_awesome_data(
    data: dict[str, Any],
    *,
    limit: int | None = None,
    include_contributors: bool = True,
    max_contributors: int = DEFAULT_MAX_CONTRIBUTORS,
    cache_path: Path | str | None = DEFAULT_CACHE_PATH,
    cache_ttl: int = DEFAULT_CACHE_TTL,
    github_token: str | None = None,
    show_progress: bool = False,
    progress_desc: str = "Enriching repos",
) -> dict[str, Any]:
    with GitHubEnricherMixin(
        github_token=github_token,
        cache_path=cache_path,
        cache_ttl=cache_ttl,
        include_contributors=include_contributors,
        max_contributors=max_contributors,
    ) as enricher:
        return enricher.enrich_awesome_data(
            data,
            limit=limit,
            include_contributors=include_contributors,
            max_contributors=max_contributors,
            show_progress=show_progress,
            progress_desc=progress_desc,
        )


def _count_github_repos(sections: list[dict[str, Any]]) -> int:
    total = 0

    def walk_items(items: list[dict[str, Any]]) -> None:
        nonlocal total
        for item in items:
            gh = item.get("github")
            if isinstance(gh, dict) and gh.get("owner") and gh.get("repo"):
                total += 1
            walk_items(item.get("sub_items") or [])

    for sec in sections:
        walk_items(sec.get("items") or [])
        total += _count_github_repos(sec.get("subsections") or [])

    return total


def _count_github_statuses(sections: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {"total_github": 0, "enriched": 0, "ok": 0, "not_found": 0, "moved": 0, "other_err": 0}

    def walk_items(items: list[dict[str, Any]]) -> None:
        for item in items:
            gh = item.get("github")
            if isinstance(gh, dict):
                counts["total_github"] += 1
                status = gh.get("status")
                if status is not None:
                    counts["enriched"] += 1
                    if status == "ok":
                        counts["ok"] += 1
                    elif status == "not_found":
                        counts["not_found"] += 1
                    elif status == "moved":
                        counts["moved"] += 1
                    else:
                        counts["other_err"] += 1
            walk_items(item.get("sub_items", []))

    for sec in sections:
        walk_items(sec.get("items", []))
        sub_counts = _count_github_statuses(sec.get("subsections", []))
        for key, val in sub_counts.items():
            counts[key] += val

    return counts


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Stage 2: Enrich awesome-list JSON files with GitHub metadata.")
    parser.add_argument(
        "-i",
        "--input",
        type=Path,
        default=Path("outputs"),
        help="Input Stage 1 JSON file or directory (default: outputs).",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output JSON file or directory (default: overwrite input file(s)).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of GitHub repos to enrich per file.",
    )
    parser.add_argument(
        "--no-contributors",
        action="store_true",
        help="Skip fetching contributors to halve API calls.",
    )
    parser.add_argument(
        "--max-contributors",
        type=int,
        default=DEFAULT_MAX_CONTRIBUTORS,
        help=f"Maximum contributors to include per repo (default: {DEFAULT_MAX_CONTRIBUTORS}).",
    )
    parser.add_argument(
        "--cache-file",
        type=Path,
        default=DEFAULT_CACHE_PATH,
        help=f"Local JSON cache path (default: {DEFAULT_CACHE_PATH}).",
    )
    parser.add_argument(
        "--cache-ttl",
        type=int,
        default=DEFAULT_CACHE_TTL,
        help=f"Cache TTL in seconds (default: {DEFAULT_CACHE_TTL}).",
    )
    parser.add_argument(
        "--no-progress",
        action="store_true",
        help="Disable progress bars.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    args = _build_cli_parser().parse_args(argv)
    input_path: Path = args.input
    if not input_path.exists():
        print(f"Error: input path not found: {input_path}", file=sys.stderr)
        return 1

    files = [input_path] if input_path.is_file() else sorted(input_path.glob("*.json"))
    if not files:
        print(f"No JSON files found at {input_path}", file=sys.stderr)
        return 1

    show_progress = not args.no_progress
    file_bar = tqdm(
        files,
        desc="Files",
        unit="file",
        bar_format=PROGRESS_BAR_FORMAT,
        disable=not show_progress or len(files) <= 1,
        leave=False,
    )

    try:
        with GitHubEnricherMixin(
            cache_path=args.cache_file,
            cache_ttl=args.cache_ttl,
            include_contributors=not args.no_contributors,
            max_contributors=args.max_contributors,
        ) as enricher:
            for src in file_bar:
                file_bar.set_postfix_str(src.name, refresh=False)
                try:
                    data = json.loads(src.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    print(f"Error reading {src}: {exc}", file=sys.stderr)
                    return 1

                enricher.enrich_awesome_data(
                    data,
                    limit=args.limit,
                    show_progress=show_progress,
                    progress_desc=f"Enriching {src.name}",
                )

                if args.output is None:
                    dst = src
                elif args.output.suffix.lower() == ".json" and len(files) == 1:
                    dst = args.output
                else:
                    args.output.mkdir(parents=True, exist_ok=True)
                    dst = args.output / src.name

                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

                stats = _count_github_statuses(data.get("sections", []))
                tqdm.write(
                    f"{src.name} -> {dst} | enriched={stats['enriched']}/{stats['total_github']} "
                    f"(ok={stats['ok']}, not_found={stats['not_found']}, moved={stats['moved']}, err={stats['other_err']})"
                )
    finally:
        file_bar.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
