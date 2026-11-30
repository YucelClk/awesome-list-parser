import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from awesome_list_parser import AwesomeParserMixin, main as parser_main, parse_awesome_markdown
from github_enricher import GitHubEnricherMixin, PROGRESS_BAR_FORMAT, enrich_awesome_data, main as enricher_main


def _mock_response(status_code=200, json_data=None, headers=None, text="", history=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.text = text
    resp.history = history or []
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("No JSON")
    return resp


def test_parse_sections_items_and_sub_items():
    md = """# Awesome Widgets :rocket:

> A curated list of awesome widgets.

## Contents

- [Core](#core)

## Core [TOC](#contents)

Essential tools.

- [Alpha](https://github.com/acme/alpha) :zap: - Fast widget engine.
- [Beta](https://beta.example.org) - Project site ([Source Code](https://github.com/acme/beta.git)).
- Synchronous
  - [Gamma](https://github.com/acme/gamma) - Sync helper.
- Apache 2.0 - [License](https://www.apache.org/licenses/LICENSE-2.0)

### Nested

- [Delta](https://github.com/topics/python) - Topic link, not a repo.
"""
    data = parse_awesome_markdown(md)
    assert data["title"] == "Awesome Widgets"
    assert data["description"] == "A curated list of awesome widgets."
    assert [s["name"] for s in data["sections"]] == ["Core"]

    core = data["sections"][0]
    assert core["description"] == "Essential tools."
    assert [i["name"] for i in core["items"]] == ["Alpha", "Beta", "Synchronous", "Apache 2.0"]

    alpha, beta, sync, lic = core["items"]
    assert alpha["description"] == "Fast widget engine."
    assert alpha["github"] == {"owner": "acme", "repo": "alpha"}
    assert beta["github"] == {"owner": "acme", "repo": "beta"}
    assert sync["url"] is None
    assert sync["sub_items"][0]["github"] == {"owner": "acme", "repo": "gamma"}
    assert lic["description"] == "License"
    assert lic["github"] is None

    nested = core["subsections"][0]
    assert nested["name"] == "Nested"
    assert nested["items"][0]["github"] is None


def test_parse_html_banner_and_html_item_block():
    md = """<p align="center"><img alt="Awesome HTML" src="logo.png"><h3>HTML list intro</h3></p>

## Tools

<p>
  <a href="https://github.com/org/tool1"><b>Tool One</b></a> - First tool.<br>
  <a href="https://example.com/tool2">Tool Two</a> - Second tool.
</p>
"""
    data = parse_awesome_markdown(md)
    assert data["title"] == "Awesome HTML"
    assert data["description"] == "HTML list intro"
    items = data["sections"][0]["items"]
    assert len(items) == 2
    assert items[0]["name"] == "Tool One"
    assert items[0]["github"] == {"owner": "org", "repo": "tool1"}
    assert items[1]["github"] is None


def test_mixin_works_without_calling_super_init(tmp_path):
    class CustomPipeline(AwesomeParserMixin, GitHubEnricherMixin):
        def __init__(self):
            self.cache_path = None
            self.github_token = "test-token"
            self.include_contributors = False

    pipeline = CustomPipeline()
    parsed = pipeline.parse_awesome_markdown("# List\n\n## Sec\n\n- [Foo](https://github.com/a/b) - Desc\n")

    pipeline._init_enricher()
    pipeline._session.get = MagicMock(
        return_value=_mock_response(
            200,
            {
                "owner": {"login": "a"},
                "name": "b",
                "stargazers_count": 10,
                "forks_count": 2,
                "license": {"spdx_id": "MIT"},
                "language": "Python",
                "archived": False,
                "pushed_at": "2026-01-01T00:00:00Z",
            },
        )
    )

    pipeline.enrich_awesome_data(parsed)
    gh = parsed["sections"][0]["items"][0]["github"]
    assert gh["status"] == "ok"
    assert gh["stars"] == 10
    assert gh["contributors_count"] is None
    assert not list(tmp_path.iterdir())


def test_enricher_statuses_contributors_and_cache(tmp_path):
    cache_file = tmp_path / "cache.json"
    enricher = GitHubEnricherMixin(github_token="tok", cache_path=cache_file, include_contributors=True)

    def fake_get(url, **kwargs):
        if url.endswith("/repos/ok/repo"):
            return _mock_response(
                200,
                {
                    "owner": {"login": "ok"},
                    "name": "repo",
                    "stargazers_count": 50,
                    "forks_count": 5,
                    "license": {"spdx_id": "MIT"},
                    "language": "Python",
                    "archived": False,
                    "pushed_at": "2026-05-01T00:00:00Z",
                },
            )
        if url.endswith("/repos/ok/repo/contributors"):
            return _mock_response(
                200,
                [{"id": 1}],
                headers={"Link": '<https://api.github.com/repos/ok/repo/contributors?per_page=1&page=42>; rel="last"'},
            )
        if url.endswith("/repos/missing/repo"):
            return _mock_response(404)
        if url.endswith("/repos/moved/repo"):
            return _mock_response(
                200,
                {"owner": {"login": "new-owner"}, "name": "repo", "stargazers_count": 12},
                history=[MagicMock(status_code=301)],
            )
        if url.endswith("/repos/new-owner/repo/contributors"):
            return _mock_response(204)
        if url.endswith("/repos/slow/repo"):
            raise requests.Timeout("timed out")
        if url.endswith("/repos/limited/repo"):
            return _mock_response(429, headers={"Retry-After": "60"})
        raise AssertionError(f"Unexpected URL: {url}")

    enricher._session.get = MagicMock(side_effect=fake_get)

    data = {
        "title": "Test",
        "description": "",
        "sections": [
            {
                "name": "S",
                "level": 2,
                "description": "",
                "items": [
                    {"name": "1", "url": "u", "description": "", "github": {"owner": "ok", "repo": "repo"}, "sub_items": []},
                    {"name": "2", "url": "u", "description": "", "github": {"owner": "missing", "repo": "repo"}, "sub_items": []},
                    {"name": "3", "url": "u", "description": "", "github": {"owner": "moved", "repo": "repo"}, "sub_items": []},
                    {"name": "4", "url": "u", "description": "", "github": {"owner": "slow", "repo": "repo"}, "sub_items": []},
                    {"name": "5", "url": "u", "description": "", "github": {"owner": "limited", "repo": "repo"}, "sub_items": []},
                    {"name": "6", "url": "u", "description": "", "github": {"owner": "after", "repo": "limit"}, "sub_items": []},
                ],
                "subsections": [],
            }
        ],
    }

    enricher.enrich_awesome_data(data)
    items = data["sections"][0]["items"]
    assert items[0]["github"]["status"] == "ok"
    assert items[0]["github"]["contributors_count"] == 42
    assert items[1]["github"]["status"] == "not_found"
    assert items[2]["github"]["status"] == "moved"
    assert items[3]["github"]["status"] == "timeout"
    assert items[4]["github"]["status"] == "rate_limited"
    assert items[5]["github"]["status"] == "rate_limited"

    # Second enricher reads cached entries without hitting HTTP.
    enricher2 = GitHubEnricherMixin(github_token="tok", cache_path=cache_file, include_contributors=True)
    enricher2._session.get = MagicMock(side_effect=AssertionError("Should hit cache"))
    cached_ok = enricher2.fetch_repo_metadata("ok", "repo")
    assert cached_ok["contributors_count"] == 42


def test_enricher_cli_handles_bad_json(tmp_path):
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{not json", encoding="utf-8")
    assert enricher_main(["-i", str(bad_file)]) == 1


def test_cooperative_super_init_and_context_manager_close():
    class BaseWithArg:
        def __init__(self, label: str = "default"):
            self.label = label

    class Combined(GitHubEnricherMixin, BaseWithArg):
        pass

    with Combined(github_token="tok", cache_path=None, label="custom") as pipeline:
        assert pipeline.label == "custom"
        close_spy = MagicMock(wraps=pipeline._session.close)
        pipeline._session.close = close_spy

    close_spy.assert_called_once()


def test_redirected_repo_marks_moved_with_metadata_and_atomic_cache(tmp_path):
    cache_file = tmp_path / "cache.json"

    with GitHubEnricherMixin(github_token="tok", cache_path=cache_file, include_contributors=False) as enricher:
        enricher._session.get = MagicMock(
            return_value=_mock_response(
                200,
                {
                    "owner": {"login": "new-org"},
                    "name": "new-name",
                    "stargazers_count": 321,
                    "forks_count": 12,
                    "license": {"spdx_id": "Apache-2.0"},
                    "language": "Go",
                    "archived": False,
                    "pushed_at": "2026-06-01T00:00:00Z",
                },
            )
        )
        data = {
            "title": "T",
            "description": "",
            "sections": [
                {
                    "name": "S",
                    "level": 2,
                    "description": "",
                    "items": [
                        {
                            "name": "Old",
                            "url": "https://github.com/old-org/old-name",
                            "description": "",
                            "github": {"owner": "old-org", "repo": "old-name"},
                            "sub_items": [],
                        }
                    ],
                    "subsections": [],
                }
            ],
        }
        enricher.enrich_awesome_data(data)

    gh = data["sections"][0]["items"][0]["github"]
    assert gh["status"] == "moved"
    assert gh["owner"] == "new-org"
    assert gh["repo"] == "new-name"
    assert gh["stars"] == 321
    assert cache_file.is_file()
    assert not cache_file.with_suffix(".tmp").exists()
    cached = json.loads(cache_file.read_text(encoding="utf-8"))
    assert "old-org/old-name" in cached
    assert "new-org/new-name" in cached


def test_parser_cli_main_returns_zero():
    assert parser_main(["--sample", "vinta"]) == 0


def test_progress_bar_options_and_no_progress_flags(tmp_path):
    data = {
        "title": "Progress Test",
        "description": "",
        "sections": [
            {
                "name": "S",
                "level": 2,
                "description": "",
                "items": [
                    {
                        "name": "One",
                        "url": "https://github.com/org/one",
                        "description": "",
                        "github": {"owner": "org", "repo": "one"},
                        "sub_items": [
                            {
                                "name": "Two",
                                "url": "https://github.com/org/two",
                                "description": "",
                                "github": {"owner": "org", "repo": "two"},
                                "sub_items": [],
                            }
                        ],
                    }
                ],
                "subsections": [],
            }
        ],
    }

    with GitHubEnricherMixin(github_token="tok", cache_path=None, include_contributors=False) as enricher:
        enricher._session.get = MagicMock(
            return_value=_mock_response(
                200,
                {
                    "owner": {"login": "org"},
                    "name": "one",
                    "stargazers_count": 5,
                    "forks_count": 1,
                    "license": {"spdx_id": "MIT"},
                    "language": "Python",
                    "archived": False,
                    "pushed_at": "2026-01-01T00:00:00Z",
                },
            )
        )
        enricher.enrich_awesome_data(data, limit=1, show_progress=True, progress_desc="Enriching test")

    assert data["sections"][0]["items"][0]["github"]["status"] == "ok"
    assert "status" not in data["sections"][0]["items"][0]["sub_items"][0]["github"]

    input_json = tmp_path / "list.json"
    input_json.write_text(
        json.dumps(
            {
                "title": "Empty",
                "description": "",
                "sections": [],
            }
        ),
        encoding="utf-8",
    )
    assert enricher_main(["-i", str(input_json), "--no-progress"]) == 0
    assert parser_main(["--sample", "vinta", "--no-progress"]) == 0


def test_module_enrich_awesome_data_accepts_show_progress():
    data = {"title": "Empty", "description": "", "sections": []}
    result = enrich_awesome_data(data, cache_path=None, github_token="tok", show_progress=True)
    assert result is data


def test_progress_bar_fixed_width_bar_format(monkeypatch):
    from tqdm import tqdm

    created_bars = []
    real_tqdm = tqdm

    def tracking_tqdm(*args, **kwargs):
        kwargs["mininterval"] = 0
        bar = real_tqdm(*args, **kwargs)
        created_bars.append(bar)
        return bar

    monkeypatch.setattr("github_enricher.tqdm", tracking_tqdm)

    data = {
        "title": "Bar Format Test",
        "description": "",
        "sections": [
            {
                "name": "S",
                "level": 2,
                "description": "",
                "items": [
                    {
                        "name": "One",
                        "url": "https://github.com/Fr0sT-Brutal/awesome-pascal",
                        "description": "",
                        "github": {"owner": "Fr0sT-Brutal", "repo": "awesome-pascal"},
                        "sub_items": [],
                    }
                ],
                "subsections": [],
            }
        ],
    }

    with GitHubEnricherMixin(github_token="tok", cache_path=None, include_contributors=False) as enricher:
        enricher._session.get = MagicMock(
            return_value=_mock_response(
                200,
                {
                    "owner": {"login": "Fr0sT-Brutal"},
                    "name": "awesome-pascal",
                    "stargazers_count": 5,
                    "forks_count": 1,
                    "license": {"spdx_id": "MIT"},
                    "language": "Pascal",
                    "archived": False,
                    "pushed_at": "2026-01-01T00:00:00Z",
                },
            )
        )
        enricher.enrich_awesome_data(data, show_progress=True, progress_desc="Enriching test")

    assert len(created_bars) == 1
    assert created_bars[0].bar_format == PROGRESS_BAR_FORMAT
    assert created_bars[0].postfix == "Fr0sT-Brutal/awesome-pascal"

    short_rendered = real_tqdm.format_meter(
        n=130,
        total=500,
        elapsed=47.0,
        ncols=120,
        prefix="Enriching",
        unit="repo",
        bar_format=PROGRESS_BAR_FORMAT,
        postfix="a/b",
    )
    long_rendered = real_tqdm.format_meter(
        n=130,
        total=500,
        elapsed=47.0,
        ncols=120,
        prefix="Enriching",
        unit="repo",
        bar_format=PROGRESS_BAR_FORMAT,
        postfix="Fr0sT-Brutal/awesome-pascal-very-long-repo-name",
    )
    assert short_rendered.index("| 130/500") == long_rendered.index("| 130/500")
    assert "| 130/500 [" in long_rendered

