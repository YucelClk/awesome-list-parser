# awesome-list-parser

Parses awesome-list Markdown files into structured JSON and optionally enriches GitHub repository links with metadata from the GitHub REST API.

## What it does

1. **Stage 1 (`awesome_list_parser.py`)**: Parses Markdown via `mistune`'s AST renderer (with `BeautifulSoup` fallback for raw HTML headers and `<p>...<br>...</p>` item blocks) into a tree of sections, subsections, items, and nested `sub_items` (including non-link category bullets with `url: null` at arbitrary depth). Extracts the list's `source_url` (explicit `--source-url`/`source_url`, auto-detected from header/footer links/badges, or `<owner>-<repo>-README.md` filename fallback in the CLI) and `{owner, repo}` pairs from GitHub links and trailing `(Source Code)` / `GitHub` links while ignoring GitHub top-level routes such as `/topics` or `/orgs`.
2. **Stage 2 (`github_enricher.py`)**: Queries `api.github.com/repos/{owner}/{repo}` and `/contributors?per_page=100` for each extracted repo, caches responses on disk with a configurable TTL (default 24 hours), and writes status and stats (`stars`, `forks`, `contributors_count`, `contributors`, `license`, `language`, `archived`, `last_pushed_at`) back into each item's `github` field.

## Installation

Python 3.11+ is required.

```bash
pip install -r requirements.txt
```

Or install as an editable package with CLI entrypoints (`awesome-list-parser`, `github-enricher`):

```bash
pip install -e ".[dev]"
```

For Stage 2 enrichment, copy `.env_example` to `.env` and set a GitHub personal access token (no scopes needed for public repos):

```env
GITHUB_TOKEN=ghp_your_token_here
```

## Python usage

```python
from pathlib import Path

from awesome_list_parser import AwesomeParserMixin, parse_awesome_markdown
from github_enricher import GitHubEnricherMixin, enrich_awesome_data


class Pipeline(AwesomeParserMixin, GitHubEnricherMixin):
    pass


pipeline = Pipeline(cache_path=".cache/github_cache.json", include_contributors=True, max_contributors=100)
data = pipeline.parse_awesome_markdown(
    Path("samples/vinta-awesome-python-README.md").read_text(encoding="utf-8"),
    source_url=None,
)
pipeline.enrich_awesome_data(data, limit=10)
```

For quick one-off calls, use `parse_awesome_markdown(md_text, source_url=None)` and `enrich_awesome_data(data, limit=10)`. Passing `cache_path=None` disables disk caching.

## CLI usage

Parse all Markdown files in `samples/` into `outputs/`:

```bash
python awesome_list_parser.py
```

Parse a single matching sample with an explicit source URL and enrich up to 20 GitHub repos:

```bash
python awesome_list_parser.py --sample vinta --source-url https://github.com/vinta/awesome-python --enrich --limit 20
```

Run Stage 2 on existing Stage 1 JSON files in `outputs/` (skipping contributors or capping the returned contributors array):

```bash
python github_enricher.py -i outputs/vinta-awesome-python-README.json --no-contributors
python github_enricher.py -i outputs/vinta-awesome-python-README.json --max-contributors 25
```

Both CLIs show `tqdm` progress bars by default (per file and per GitHub repo during Stage 2). Pass `--no-progress` to either script to suppress progress bars in logs or CI.

## Output JSON shape

```json
{
  "title": "Awesome Python",
  "description": "A curated list of awesome Python frameworks, libraries, software and resources.",
  "source_url": "https://github.com/vinta/awesome-python",
  "sections": [
    {
      "name": "Web Frameworks",
      "level": 2,
      "description": "Full stack web frameworks.",
      "items": [
        {
          "name": "Django",
          "url": "https://www.djangoproject.com/",
          "description": "The most popular web framework in Python.",
          "github": {
            "owner": "django",
            "repo": "django",
            "status": "ok",
            "stars": 81500,
            "forks": 32100,
            "contributors_count": 2650,
            "contributors": [
              {
                "username": "timgraham",
                "url": "https://github.com/timgraham",
                "contributions": 4100
              }
            ],
            "license": "BSD-3-Clause",
            "language": "Python",
            "archived": false,
            "last_pushed_at": "2026-11-28T14:20:00Z"
          },
          "sub_items": []
        },
        {
          "name": "Synchronous",
          "url": null,
          "description": "",
          "github": null,
          "sub_items": []
        }
      ],
      "subsections": []
    }
  ]
}
```

Before Stage 2 runs, `github` is either `{"owner": "...", "repo": "..."}` (without `contributors` / `contributors_count`) or `null`. After Stage 2 runs, `github.status` is one of `"ok"`, `"moved"`, `"not_found"`, `"rate_limited"`, `"timeout"`, or `"error"`. When a repository redirects to a different `owner` or `repo`, Stage 2 resolves the canonical name and populates its metadata with `status: "moved"`.

## Known edge cases and limitations

- **Rate limits**: Unauthenticated GitHub API requests are capped at 60/hour. Once rate-limited, remaining items in the run are marked `status: "rate_limited"` without further network calls.
- **Contributors and caching**: Enabled by default and cost one extra API call per repository (`per_page=100` captures up to the top 100 contributors in `github.contributors` while estimating `contributors_count` from the `Link` header's `rel="last"` page when there are more than 100). Pass `--no-contributors` or `include_contributors=False` to halve API usage (`contributors` is set to `[]`), or `--max-contributors N` / `max_contributors=N` to cap the array length. Unavailable or `not_found` repos set `contributors` to `[]`, while unenriched/errored statuses (`rate_limited`, `timeout`, `error`) leave `contributors` as `null`. Legacy cache entries in `.cache/github_cache.json` missing `contributors` are automatically refreshed when `include_contributors=True`. GitHub returns HTTP 403 on `/contributors` for very large repositories (such as `torvalds/linux`), in which case `contributors_count` stays `null` and `contributors` is `[]`.
- **Source URL detection**: `source_url` prefers an explicit `source_url` / `--source-url` argument, otherwise scores self-referencing header/footer GitHub links and badges (ignoring universal `sindresorhus/awesome` badges and `"Inspired by ..."` links), and in the CLI falls back to `<owner>-<repo>-README.md` filenames when Markdown detection finds nothing (otherwise `null`).
- **HTML blocks**: Raw HTML item lists are only parsed when structured as `<p>...<a href="...">...</a>...<br>...</p>`. Other custom HTML tables or badge grids are skipped.
- **Non-GitHub hosts**: Links to GitLab, Bitbucket, Codeberg, or project homepages leave `github: null` unless a trailing link labeled `Source Code`, `Source`, `Repo`, `Repository`, or `GitHub` points to GitHub.
