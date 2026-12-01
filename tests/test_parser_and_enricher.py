import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from awesome_list_parser import (
    AwesomeParserMixin,
    infer_source_url_from_filename,
    main as parser_main,
    parse_awesome_markdown,
    run_stage1,
)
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
    assert gh["contributors"] == []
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
            assert kwargs.get("params") == {"per_page": 100}
            return _mock_response(
                200,
                [
                    {"login": "alice", "html_url": "https://github.com/alice", "contributions": 90},
                    {"login": "bob", "contributions": 15},
                ],
                headers={
                    "Link": '<https://api.github.com/repos/ok/repo/contributors?per_page=100&page=3>; rel="last"'
                },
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
    assert items[0]["github"]["contributors_count"] == 300
    assert items[0]["github"]["contributors"] == [
        {"username": "alice", "url": "https://github.com/alice", "contributions": 90},
        {"username": "bob", "url": "https://github.com/bob", "contributions": 15},
    ]
    assert items[1]["github"]["status"] == "not_found"
    assert items[1]["github"]["contributors"] == []
    assert items[2]["github"]["status"] == "moved"
    assert items[2]["github"]["contributors_count"] == 0
    assert items[2]["github"]["contributors"] == []
    assert items[3]["github"]["status"] == "timeout"
    assert items[3]["github"]["contributors"] is None
    assert items[4]["github"]["status"] == "rate_limited"
    assert items[4]["github"]["contributors"] is None
    assert items[5]["github"]["status"] == "rate_limited"
    assert items[5]["github"]["contributors"] is None

    # Second enricher reads cached entries without hitting HTTP.
    enricher2 = GitHubEnricherMixin(github_token="tok", cache_path=cache_file, include_contributors=True)
    enricher2._session.get = MagicMock(side_effect=AssertionError("Should hit cache"))
    cached_ok = enricher2.fetch_repo_metadata("ok", "repo")
    assert cached_ok["contributors_count"] == 300
    assert len(cached_ok["contributors"]) == 2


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
    assert gh["contributors"] == []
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


def test_source_url_explicit_override_and_cli_fallback(tmp_path):
    md = "# Plain List\n\n## Tools\n\n- [Foo](https://github.com/a/b)\n"

    assert parse_awesome_markdown(md)["source_url"] is None
    assert parse_awesome_markdown(md, source_url="https://github.com/custom/list")["source_url"] == "https://github.com/custom/list"

    parser = AwesomeParserMixin()
    assert parser.parse_awesome_markdown(md, source_url="https://github.com/org/repo")["source_url"] == "https://github.com/org/repo"

    assert infer_source_url_from_filename("sindresorhus-awesome-readme.md") == "https://github.com/sindresorhus/awesome"
    assert infer_source_url_from_filename("awesome-selfhosted-awesome-selfhosted-README.md") == "https://github.com/awesome-selfhosted/awesome-selfhosted"
    assert infer_source_url_from_filename("my-org-awesome-tools-README.md") == "https://github.com/my-org/awesome-tools"
    assert infer_source_url_from_filename("notes.md") is None

    samples_dir = tmp_path / "samples"
    outputs_dir = tmp_path / "outputs"
    samples_dir.mkdir()
    (samples_dir / "acme-awesome-widgets-README.md").write_text(md, encoding="utf-8")

    run_stage1(samples_dir, outputs_dir)
    fallback_json = json.loads((outputs_dir / "acme-awesome-widgets-README.json").read_text(encoding="utf-8"))
    assert fallback_json["source_url"] == "https://github.com/acme/awesome-widgets"

    run_stage1(samples_dir, outputs_dir, source_url="https://github.com/override/repo")
    override_json = json.loads((outputs_dir / "acme-awesome-widgets-README.json").read_text(encoding="utf-8"))
    assert override_json["source_url"] == "https://github.com/override/repo"


def test_source_url_auto_detection_headers_footers_and_exclusions():
    # Ignores universal awesome badge and "inspired by" links, picks shields/trackawesomelist/footer self-refs.
    md_header = """# Awesome Widgets [![Awesome](https://awesome.re/badge.svg)](https://github.com/sindresorhus/awesome)

[![Last Commit](https://img.shields.io/github/last-commit/acme/awesome-widgets)](https://github.com/acme/awesome-widgets/commits/main)

> Inspired by [awesome-python](https://github.com/vinta/awesome-python).

## Tools

- [One](https://github.com/other/one)
"""
    assert parse_awesome_markdown(md_header)["source_url"] == "https://github.com/acme/awesome-widgets"

    md_footer = """# Awesome Things

Curated things.

## Items

- [Thing](https://github.com/some/thing)

## Contributing

See [CONTRIBUTING](https://github.com/maintainer/awesome-things/blob/main/CONTRIBUTING.md).
"""
    assert parse_awesome_markdown(md_footer)["source_url"] == "https://github.com/maintainer/awesome-things"

    md_track = """# Awesome Stuff [![Track](https://www.trackawesomelist.com/badge.svg)](https://www.trackawesomelist.com/foo/awesome-stuff/)

## Items

- [Item](https://github.com/bar/baz)
"""
    assert parse_awesome_markdown(md_track)["source_url"] == "https://github.com/foo/awesome-stuff"


def test_nested_non_link_category_bullets_and_arbitrary_depth():
    md = """# Awesome Nested

## Section

- **Packages**
  - [PkgA](https://github.com/a/a) - First package.
  - *Subgroup*:
    - [PkgB](https://github.com/b/b) - Deep package.
      - [PkgC](https://github.com/c/c) - Level 4 package.
- Resources:
  - Category — Useful resources
    - [ResA](https://example.org/res) - Resource A.
- [Anchor Group](#anchor-group)
  - [ChildOfAnchor](https://github.com/d/d) - Kept because child is real.
- [Empty Anchor Group](#empty)
  - [AnchorChild](#anchor-child)
"""
    data = parse_awesome_markdown(md)
    items = data["sections"][0]["items"]
    assert [i["name"] for i in items] == ["Packages", "Resources", "Anchor Group"]

    packages, resources, anchor_group = items
    assert packages["url"] is None
    assert packages["github"] is None
    assert [s["name"] for s in packages["sub_items"]] == ["PkgA", "Subgroup"]

    subgroup = packages["sub_items"][1]
    assert subgroup["url"] is None
    assert subgroup["sub_items"][0]["name"] == "PkgB"
    assert subgroup["sub_items"][0]["sub_items"][0]["name"] == "PkgC"

    assert resources["url"] is None
    cat = resources["sub_items"][0]
    assert cat["name"] == "Category"
    assert cat["description"] == "Useful resources"
    assert cat["sub_items"][0]["name"] == "ResA"

    assert anchor_group["url"] is None
    assert anchor_group["sub_items"][0]["name"] == "ChildOfAnchor"


def test_samples_source_url_and_sindresorhus_nested_categories():
    samples_dir = Path(__file__).resolve().parent.parent / "samples"
    expected_urls = {
        "avelino-awesome-go-README.md": "https://github.com/avelino/awesome-go",
        "awesome-selfhosted-awesome-selfhosted-README.md": "https://github.com/awesome-selfhosted/awesome-selfhosted",
        "fffaraz-awesome-cpp-README.md": "https://github.com/fffaraz/awesome-cpp",
        "sindresorhus-awesome-readme.md": "https://github.com/sindresorhus/awesome",
        "trimstray-the-book-of-secret-knowledge-README.md": "https://github.com/trimstray/the-book-of-secret-knowledge",
        "vinta-awesome-python-README.md": "https://github.com/vinta/awesome-python",
    }

    parsed_by_name = {}
    for filename, expected_url in expected_urls.items():
        data = parse_awesome_markdown((samples_dir / filename).read_text(encoding="utf-8"))
        assert data["source_url"] == expected_url
        parsed_by_name[filename] = data

    sindre = parsed_by_name["sindresorhus-awesome-readme.md"]
    platforms = next(s for s in sindre["sections"] if s["name"] == "Platforms")
    by_name = {item["name"]: item for item in platforms["items"]}

    assert by_name["Linux"]["url"] is None
    assert len(by_name["Linux"]["sub_items"]) == 5
    assert by_name["macOS"]["url"] is None
    assert by_name["macOS"]["description"] == "Operating system for Apple's Mac computers."
    assert len(by_name["macOS"]["sub_items"]) == 3
    assert by_name["Node.js"]["sub_items"][0]["name"] == "Cross-Platform"

    langs = next(s for s in sindre["sections"] if s["name"] == "Programming Languages")
    js_item = next(i for i in langs["items"] if i["name"] == "JavaScript")
    assert len(js_item["sub_items"]) >= 15


def test_contributors_array_edge_cases_and_max_contributors(tmp_path):
    cache_file = tmp_path / "cache.json"
    with GitHubEnricherMixin(github_token="tok", cache_path=cache_file, max_contributors=2) as enricher:
        def fake_get(url, **kwargs):
            if url.endswith("/repos/org/small"):
                return _mock_response(200, {"owner": {"login": "org"}, "name": "small", "stargazers_count": 5})
            if url.endswith("/repos/org/small/contributors"):
                return _mock_response(
                    200,
                    [
                        {"login": "u1", "html_url": "https://github.com/u1", "contributions": 30},
                        {"login": "u2", "html_url": "https://github.com/u2", "contributions": 20},
                        {"login": "u3", "html_url": "https://github.com/u3", "contributions": 10},
                    ],
                )
            if url.endswith("/repos/org/huge"):
                return _mock_response(200, {"owner": {"login": "org"}, "name": "huge", "stargazers_count": 100})
            if url.endswith("/repos/org/huge/contributors"):
                return _mock_response(403, text="too many contributors")
            if url.endswith("/repos/org/err"):
                return _mock_response(500)
            raise AssertionError(f"Unexpected URL: {url}")

        enricher._session.get = MagicMock(side_effect=fake_get)

        small = enricher.fetch_repo_metadata("org", "small")
        assert small["contributors_count"] == 3
        assert len(small["contributors"]) == 2
        assert [c["username"] for c in small["contributors"]] == ["u1", "u2"]

        huge = enricher.fetch_repo_metadata("org", "huge")
        assert huge["status"] == "ok"
        assert huge["contributors_count"] is None
        assert huge["contributors"] == []

        err = enricher.fetch_repo_metadata("org", "err")
        assert err["status"] == "error"
        assert err["contributors"] is None

        # Disabling contributors on a warm cache returns [] without HTTP calls.
        enricher._session.get = MagicMock(side_effect=AssertionError("Should hit cache"))
        disabled = enricher.fetch_repo_metadata("org", "small", include_contributors=False)
        assert disabled["contributors"] == []

        # Higher max_contributors still reads all 3 cached entries.
        all_cached = enricher.fetch_repo_metadata("org", "small", max_contributors=10)
        assert len(all_cached["contributors"]) == 3


def test_legacy_cache_migration_without_contributors(tmp_path):
    import time

    cache_file = tmp_path / "legacy_cache.json"
    legacy_cache = {
        "org/legacy": {
            "fetched_at": time.time(),
            "include_contributors": True,
            "data": {
                "owner": "org",
                "repo": "legacy",
                "status": "ok",
                "stars": 77,
                "forks": 8,
                "contributors_count": 12,
                "license": "MIT",
                "language": "Python",
                "archived": False,
                "last_pushed_at": "2026-01-01T00:00:00Z",
            },
        }
    }
    cache_file.write_text(json.dumps(legacy_cache), encoding="utf-8")

    # With include_contributors=False, returns contributors=[] without HTTP calls.
    with GitHubEnricherMixin(github_token="tok", cache_path=cache_file, include_contributors=False) as enricher_off:
        enricher_off._session.get = MagicMock(side_effect=AssertionError("Should not hit HTTP"))
        meta_off = enricher_off.fetch_repo_metadata("org", "legacy")
        assert meta_off["stars"] == 77
        assert meta_off["contributors"] == []

    # With include_contributors=True, legacy entry missing `contributors` is refreshed and upgraded in cache.
    with GitHubEnricherMixin(github_token="tok", cache_path=cache_file, include_contributors=True) as enricher_on:
        enricher_on._session.get = MagicMock(
            return_value=_mock_response(
                200,
                [{"login": "maintainer", "html_url": "https://github.com/maintainer", "contributions": 50}],
            )
        )
        meta_on = enricher_on.fetch_repo_metadata("org", "legacy")
        assert meta_on["contributors_count"] == 1
        assert meta_on["contributors"] == [
            {"username": "maintainer", "url": "https://github.com/maintainer", "contributions": 50}
        ]
        enricher_on._save_cache()

    upgraded = json.loads(cache_file.read_text(encoding="utf-8"))
    assert len(upgraded["org/legacy"]["data"]["contributors"]) == 1


