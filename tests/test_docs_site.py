from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "build_docs_site.py"
SPEC = importlib.util.spec_from_file_location("build_docs_site", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
BUILDER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BUILDER)


@pytest.fixture(scope="module")
def site(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("docs") / "site"
    result = BUILDER.build_site(REPO_ROOT, out)
    assert result["out_dir"] == str(out)
    assert result["pages"] == [
        "index.html",
        "mcp.html",
        "remote-mcp.html",
        "hub.html",
        "workbench.html",
        "flow.html",
        "roadmap.html",
        "publishing.html",
        "compatibility.html",
        "changelog.html",
        "acceptance.html",
        "rollback.html",
    ]
    assert result["search_entries"] == 12
    assert result["assets_copied"] >= 1
    return out


def test_compatibility_matrix_lists_every_official_backend(site: Path) -> None:
    page = (site / "compatibility.html").read_text(encoding="utf-8")
    for name in ("agy", "claude", "codex", "copilot", "cursor", "dsh", "gemini", "grok", "kiro", "opencode", "qoder"):
        assert f"<code>{name}</code>" in page


def test_build_writes_all_pages_and_offline_assets(site: Path) -> None:
    expected = [
        *BUILDER.PAGE_TARGETS.values(),
        "search-index.json",
        "assets/site.css",
        "assets/search.js",
        ".nojekyll",
        "docs/assets/icon.svg",
        "schemas/relaypass-config.schema.json",
        "schemas/flow-spec.schema.json",
    ]
    for relative in expected:
        path = site / relative
        assert path.is_file(), relative
        assert path.stat().st_size > 0, relative


def test_search_index_covers_pages_and_real_anchors(site: Path) -> None:
    entries = json.loads((site / "search-index.json").read_text(encoding="utf-8"))
    assert {entry["url"] for entry in entries} == set(BUILDER.PAGE_TARGETS.values())
    for entry in entries:
        assert entry["title"] and entry["excerpt"]
        page = (site / entry["url"]).read_text(encoding="utf-8")
        assert entry["headings"]
        for heading in entry["headings"]:
            assert heading["title"]
            assert f'id="{heading["id"]}"' in page


def test_source_fragment_links_resolve_to_generated_headings(site: Path) -> None:
    fragments_checked = 0
    for source, output, _ in BUILDER.PAGES:
        markdown = (REPO_ROOT / source).read_text(encoding="utf-8")
        page = (site / output).read_text(encoding="utf-8")
        for fragment in re.findall(r"\]\(#([^)]+)\)", markdown):
            assert f'id="{fragment}"' in page, (source, fragment)
            fragments_checked += 1
    assert fragments_checked > 0


def test_generated_site_has_no_external_cdn_dependencies(site: Path) -> None:
    forbidden = ("fonts.googleapis.com", "cdn.jsdelivr.net", "unpkg.com", "cdnjs.cloudflare.com")
    paths = [*site.glob("*.html"), site / "assets/site.css", site / "assets/search.js"]
    for path in paths:
        content = path.read_text(encoding="utf-8")
        assert all(domain not in content for domain in forbidden), path.name
    for page in site.glob("*.html"):
        assert 'src="assets/search.js"' in page.read_text(encoding="utf-8")


def test_internal_markdown_links_resolve_inside_site(site: Path) -> None:
    index = (site / "index.html").read_text(encoding="utf-8")
    assert 'href="mcp.html"' in index
    assert 'href="changelog.html"' in index
    assert 'src="docs/assets/icon.svg"' in index
    for page in site.glob("*.html"):
        content = page.read_text(encoding="utf-8")
        for href in re.findall(r'href="([^"]+)"', content):
            target = href.partition("#")[0]
            if target.endswith(".html") and not target.startswith(("https://", "http://")):
                assert (site / target).is_file(), (page.name, href)
        assert 'href="docs/MCP.md"' not in content
        assert 'href="CHANGELOG.md"' not in content


def test_markdown_renderer_escapes_scripts_in_paragraphs_and_code() -> None:
    body, _, excerpt = BUILDER.render_markdown(
        "Before <script>alert(1)</script> after.\n\n```html\n<script>alert(2)</script>\n```\n",
        "README.md",
    )
    assert "<script>alert" not in body
    assert body.count("&lt;script&gt;") == 2
    assert "Before" in excerpt
    image = BUILDER.render_inline('<img src="docs/assets/icon.svg" onerror="alert(1)">', "README.md")
    assert image.startswith('<img src="docs/assets/icon.svg"')
    assert "onerror" not in image


def test_markdown_renderer_supports_required_constructs_and_link_rewrites() -> None:
    source = """## A *useful* heading

Text with `code`, **bold**, *italic*, and [MCP](MCP.md).

- one
- two

1. first
2. second

> quoted

| Name | Value |
| :--- | ---: |
| A | B |

---

[External](https://example.com/docs)
"""
    body, headings, _ = BUILDER.render_markdown(source, "docs/FLOW.md")
    for expected in (
        '<h2 id="a-useful-heading">',
        "<code>code</code>",
        "<strong>bold</strong>",
        "<em>italic</em>",
        '<a href="mcp.html">MCP</a>',
        "<ul><li>one</li><li>two</li></ul>",
        "<ol><li>first</li><li>second</li></ol>",
        "<blockquote><p>quoted</p></blockquote>",
        "<table>",
        "<hr>",
        '<a href="https://example.com/docs">External</a>',
    ):
        assert expected in body
    assert headings == [{"title": "A useful heading", "id": "a-useful-heading", "level": 2}]


def test_docs_workflow_is_least_privilege_and_opt_in() -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "docs.yml").read_text(encoding="utf-8")
    for expected in (
        "permissions: {}",
        "contents: read",
        "vars.DOCS_PAGES_ENABLED == 'true'",
        "!cancelled()",
        "needs.build.result == 'success'",
        "actions/checkout@v7",
        "actions/setup-python@v7",
        "actions/upload-pages-artifact@v3",
        "actions/deploy-pages@v4",
        "pages: write",
        "id-token: write",
        "name: github-pages",
        "scripts/build_docs_site.py --out site",
        "site/search-index.json",
        "site/.nojekyll",
    ):
        assert expected in workflow
