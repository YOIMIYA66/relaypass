from __future__ import annotations

import argparse
import html
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import shutil
from typing import Any

PAGES = (
    ("README.md", "index.html", "Overview"),
    ("docs/MCP.md", "mcp.html", "MCP Server"),
    ("docs/REMOTE_MCP.md", "remote-mcp.html", "Remote MCP"),
    ("docs/HUB.md", "hub.html", "Collaboration Hub"),
    ("docs/WORKBENCH.md", "workbench.html", "Local Workbench"),
    ("docs/FLOW.md", "flow.html", "Workflows"),
    ("docs/ROADMAP.md", "roadmap.html", "Roadmap"),
    ("docs/PUBLISHING.md", "publishing.html", "Publishing"),
    ("docs/COMPATIBILITY.md", "compatibility.html", "Compatibility"),
    ("CHANGELOG.md", "changelog.html", "Changelog"),
    ("ACCEPTANCE.md", "acceptance.html", "Benchmarks"),
    ("ROLLBACK.md", "rollback.html", "Rollback"),
)
PAGE_TARGETS = {source: output for source, output, _ in PAGES}
REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_BLOB_ROOT = "https://github.com/YOIMIYA66/relaypass/blob/main"
INLINE_RE = re.compile(r"`[^`\n]+`|\[[^\]]+\]\([^)]+\)|</?[A-Za-z][^>]*>")
LINK_RE = re.compile(r"^\[([^\]]+)\]\(([^)]+)\)$")
HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*#*\s*$")
LIST_RE = re.compile(r"^(\s*)([-+*]|\d+[.)])\s+(.*)$")
FENCE_RE = re.compile(r"^\s*```([^`]*)$")
HTML_BLOCK_RE = re.compile(r"^\s*</?(?:a|div|p|picture|source|img|sub)(?:\s|>|/)", re.I)
ALLOWED_TAGS = {"a", "div", "img", "p", "picture", "source", "sub"}
VOID_TAGS = {"img", "source"}
ALLOWED_ATTRS = {
    "a": {"href"},
    "div": {"align"},
    "img": {"src", "alt", "width", "height"},
    "p": {"align"},
    "picture": set(),
    "source": {"media", "srcset"},
    "sub": set(),
}


def slugify(value: str) -> str:
    value = re.sub(r"[^\w\s-]", "", value.lower())
    slug = re.sub(r"\s", "-", value).strip("-")
    return slug or "section"


def split_link_target(target: str) -> tuple[str, str]:
    match = re.match(r"^([^\s]+)(?:\s+[\"'].*[\"'])?$", target.strip())
    return (match.group(1), "") if match else ("#", "")


def rewrite_href(target: str, source: str, root: Path = REPO_ROOT) -> str:
    href, _ = split_link_target(target)
    if href.startswith("#"):
        return href
    if re.match(r"^https?://", href, re.I) or href.lower().startswith("mailto:"):
        return href
    if re.match(r"^[a-z][a-z0-9+.-]*:", href, re.I) or href.startswith("//"):
        return "#"
    path, separator, fragment = href.partition("#")
    normalized = Path(path).as_posix() if path else source
    if path:
        base = Path(source).parent
        normalized = (base / path).as_posix()
        parts: list[str] = []
        for part in normalized.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                if parts:
                    parts.pop()
            else:
                parts.append(part)
        normalized = "/".join(parts)
    mapped = PAGE_TARGETS.get(normalized)
    if mapped is not None:
        rewritten = mapped
    elif normalized.startswith("docs/assets/"):
        rewritten = normalized
    elif normalized.startswith("docs/schemas/"):
        rewritten = normalized.removeprefix("docs/")
    elif path and (root / normalized).exists():
        rewritten = f"{REPO_BLOB_ROOT}/{normalized}"
    else:
        rewritten = normalized if source.startswith("docs/") else path
    return rewritten + separator + fragment


def safe_html_tag(tag: str, source: str, root: Path = REPO_ROOT) -> str | None:
    class TagParser(HTMLParser):
        name = ""
        attrs: list[tuple[str, str | None]] = []
        closing = False
        self_closing = False

        def handle_starttag(self, name: str, attrs: list[tuple[str, str | None]]) -> None:
            self.name, self.attrs = name.lower(), attrs

        def handle_startendtag(self, name: str, attrs: list[tuple[str, str | None]]) -> None:
            self.handle_starttag(name, attrs)
            self.self_closing = True

        def handle_endtag(self, name: str) -> None:
            self.name, self.closing = name.lower(), True

    parser = TagParser(convert_charrefs=True)
    try:
        parser.feed(tag)
        parser.close()
    except (ValueError, AssertionError):
        return None
    name = parser.name
    if name not in ALLOWED_TAGS or (parser.closing and name in VOID_TAGS):
        return None
    if parser.closing:
        return f"</{name}>"
    rendered: list[str] = []
    for key, value in parser.attrs:
        key = key.lower()
        if key not in ALLOWED_ATTRS[name] or value is None:
            continue
        if key in {"href", "src", "srcset"}:
            value = rewrite_href(value, source, root)
            if value == "#":
                continue
        if key == "align" and value != "center":
            continue
        if key in {"width", "height"} and not re.fullmatch(r"\d+%?", value):
            continue
        rendered.append(f' {key}="{html.escape(value, quote=True)}"')
    suffix = " /" if parser.self_closing or name in VOID_TAGS else ""
    return f"<{name}{''.join(rendered)}{suffix}>"


def render_inline(text: str, source: str, root: Path = REPO_ROOT) -> str:
    tokens: list[str] = []

    def stash(value: str) -> str:
        tokens.append(value)
        return f"\x00{len(tokens) - 1}\x00"

    def replace(match: re.Match[str]) -> str:
        value = match.group(0)
        if value.startswith("`"):
            return stash(f"<code>{html.escape(value[1:-1])}</code>")
        link = LINK_RE.match(value)
        if link:
            label, target = link.groups()
            label_html = html.escape(label)
            label_html = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", r"<strong>\1\2</strong>", label_html)
            href = rewrite_href(target, source, root)
            return stash(f'<a href="{html.escape(href, quote=True)}">{label_html}</a>')
        safe = safe_html_tag(value, source, root)
        return stash(safe) if safe is not None else value

    rendered = html.escape(INLINE_RE.sub(replace, text))
    rendered = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", r"<strong>\1\2</strong>", rendered)
    rendered = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)|(?<!\w)_([^_\n]+)_(?!\w)", r"<em>\1\2</em>", rendered)
    for index, token in enumerate(tokens):
        rendered = rendered.replace(f"\x00{index}\x00", token)
    return rendered


def is_table_separator(line: str) -> bool:
    cells = split_table_row(line)
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell.strip()) for cell in cells)


def split_table_row(line: str) -> list[str]:
    stripped = line.strip().strip("|")
    return [cell.strip().replace(r"\|", "|") for cell in re.split(r"(?<!\\)\|", stripped)]


def is_block_start(lines: list[str], index: int) -> bool:
    line = lines[index]
    return bool(
        not line.strip()
        or FENCE_RE.match(line)
        or HEADING_RE.match(line)
        or LIST_RE.match(line)
        or re.match(r"^\s*>", line)
        or HTML_BLOCK_RE.match(line)
        or re.match(r"^\s{0,3}((\*\s*){3,}|(-\s*){3,}|(_\s*){3,})$", line)
        or (index + 1 < len(lines) and "|" in line and is_table_separator(lines[index + 1]))
    )


def render_table(lines: list[str], index: int, source: str, root: Path = REPO_ROOT) -> tuple[str, int]:
    headers = split_table_row(lines[index])
    aligns = []
    for cell in split_table_row(lines[index + 1]):
        align = "center" if cell.startswith(":") and cell.endswith(":") else cell.strip(":") and "left"
        aligns.append("right" if cell.startswith(":") is False and cell.endswith(":") else align)
    output = ["<table>", "<thead><tr>"]
    for column, value in enumerate(headers):
        style = f' style="text-align:{aligns[column]}"' if column < len(aligns) and aligns[column] else ""
        output.append(f'<th scope="col"{style}>{render_inline(value, source, root)}</th>')
    output.append("</tr></thead><tbody>")
    index += 2
    while index < len(lines) and lines[index].strip() and "|" in lines[index]:
        output.append("<tr>")
        for column, value in enumerate(split_table_row(lines[index])):
            style = f' style="text-align:{aligns[column]}"' if column < len(aligns) and aligns[column] else ""
            output.append(f"<td{style}>{render_inline(value, source, root)}</td>")
        output.append("</tr>")
        index += 1
    output.append("</tbody></table>")
    return "".join(output), index


def render_list(
    lines: list[str],
    index: int,
    source: str,
    headings: list[dict[str, Any]],
    slugs: dict[str, int],
    root: Path = REPO_ROOT,
) -> tuple[str, int]:
    first = LIST_RE.match(lines[index])
    assert first is not None
    base_indent = len(first.group(1).expandtabs(4))
    ordered = first.group(2)[0].isdigit()
    tag = "ol" if ordered else "ul"
    output = [f"<{tag}>"]
    while index < len(lines):
        match = LIST_RE.match(lines[index])
        if not match or len(match.group(1).expandtabs(4)) != base_indent or match.group(2)[0].isdigit() != ordered:
            break
        item = [match.group(3)]
        index += 1
        while index < len(lines):
            sibling = LIST_RE.match(lines[index])
            if sibling and len(sibling.group(1).expandtabs(4)) == base_indent:
                break
            if not lines[index].strip():
                following = index + 1
                while following < len(lines) and not lines[following].strip():
                    following += 1
                if following == len(lines) or len(lines[following]) - len(lines[following].lstrip()) <= base_indent:
                    break
            if lines[index].strip() and len(lines[index]) - len(lines[index].lstrip()) <= base_indent:
                break
            cut = min(base_indent + 2, len(lines[index]) - len(lines[index].lstrip()))
            item.append(lines[index][cut:])
            index += 1
        if len(item) == 1:
            content = render_inline(item[0], source, root)
        else:
            content = render_blocks(item, source, headings, slugs, root)
        output.append(f"<li>{content}</li>")
    output.append(f"</{tag}>")
    return "".join(output), index


def render_blocks(
    lines: list[str],
    source: str,
    headings: list[dict[str, Any]],
    slugs: dict[str, int],
    root: Path = REPO_ROOT,
) -> str:
    output: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        fence = FENCE_RE.match(line)
        if fence:
            language = fence.group(1).strip().split(maxsplit=1)[0] if fence.group(1).strip() else ""
            index += 1
            code: list[str] = []
            while index < len(lines) and not re.match(r"^\s*```\s*$", lines[index]):
                code.append(lines[index])
                index += 1
            index += index < len(lines)
            class_name = f' class="language-{html.escape(language, quote=True)}"' if language else ""
            output.append(f"<pre><code{class_name}>{html.escape(chr(10).join(code) + chr(10))}</code></pre>")
            continue
        heading = HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            title = heading.group(2).strip()
            base = slugify(title)
            slugs[base] = slugs.get(base, 0) + 1
            slug = base if slugs[base] == 1 else f"{base}-{slugs[base] - 1}"
            headings.append({"title": re.sub(r"[`*_]", "", title), "id": slug, "level": level})
            output.append(f'<h{level} id="{slug}">{render_inline(title, source, root)}</h{level}>')
            index += 1
            continue
        if re.match(r"^\s{0,3}((\*\s*){3,}|(-\s*){3,}|(_\s*){3,})$", line):
            output.append("<hr>")
            index += 1
            continue
        if LIST_RE.match(line):
            rendered, index = render_list(lines, index, source, headings, slugs, root)
            output.append(rendered)
            continue
        if re.match(r"^\s*>", line):
            quoted = []
            while index < len(lines) and re.match(r"^\s*>", lines[index]):
                quoted.append(re.sub(r"^\s*>\s?", "", lines[index]))
                index += 1
            output.append(f"<blockquote>{render_blocks(quoted, source, headings, slugs, root)}</blockquote>")
            continue
        if index + 1 < len(lines) and "|" in line and is_table_separator(lines[index + 1]):
            rendered, index = render_table(lines, index, source, root)
            output.append(rendered)
            continue
        if HTML_BLOCK_RE.match(line):
            while index < len(lines) and HTML_BLOCK_RE.match(lines[index]):
                output.append(render_inline(lines[index], source, root))
                index += 1
            continue
        paragraph = [line.strip()]
        index += 1
        while index < len(lines) and not is_block_start(lines, index):
            paragraph.append(lines[index].strip())
            index += 1
        output.append(f"<p>{render_inline(' '.join(paragraph), source, root)}</p>")
    return "\n".join(output)


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        if data.strip():
            self.parts.append(data.strip())


def render_markdown(
    markdown: str, source: str, root: Path = REPO_ROOT
) -> tuple[str, list[dict[str, Any]], str]:
    headings: list[dict[str, Any]] = []
    body = render_blocks(markdown.splitlines(), source, headings, {}, root)
    extractor = TextExtractor()
    extractor.feed(body)
    excerpt = " ".join(" ".join(extractor.parts).split())[:600]
    return body, headings, excerpt


SITE_CSS = """
:root{color-scheme:light dark;--bg:#fff;--panel:#f5f7fa;--text:#17202a;--muted:#5d6b7a;--line:#dce2e8;--accent:#0969da;--code:#eff2f5}
*{box-sizing:border-box}html{scroll-behavior:smooth}body{margin:0;background:var(--bg);color:var(--text);font:16px/1.65 system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}.topbar{position:sticky;top:0;z-index:5;display:flex;align-items:center;gap:1rem;height:4rem;padding:0 1.5rem;background:var(--bg);border-bottom:1px solid var(--line)}
.brand{font-weight:750;color:var(--text)}.menu{display:none}.layout{display:grid;grid-template-columns:17rem minmax(0,1fr);max-width:90rem;margin:auto}.sidebar{position:sticky;top:4rem;height:calc(100vh - 4rem);overflow:auto;padding:1.25rem;border-right:1px solid var(--line);background:var(--panel)}
.sidebar input{width:100%;padding:.65rem .75rem;color:var(--text);background:var(--bg);border:1px solid var(--line);border-radius:.45rem}.sidebar nav ul,.search-results{list-style:none;padding:0}.sidebar nav a{display:block;padding:.35rem .55rem;border-radius:.35rem;color:var(--text)}.sidebar nav a:hover,.sidebar nav a[aria-current=page]{background:var(--bg);color:var(--accent);text-decoration:none}
.search-results a{display:block;padding:.5rem}.search-results small{display:block;color:var(--muted)}main{min-width:0;padding:2.5rem clamp(1.25rem,5vw,4.5rem);max-width:78rem}article{max-width:75ch}h1,h2,h3,h4{line-height:1.25;scroll-margin-top:5rem}h1{font-size:2.35rem}h2{margin-top:2.5rem;padding-bottom:.35rem;border-bottom:1px solid var(--line)}
img{max-width:100%;height:auto}pre{overflow:auto;padding:1rem;background:var(--code);border:1px solid var(--line);border-radius:.5rem}code{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:.9em;background:var(--code);padding:.12em .3em;border-radius:.25rem}pre code{padding:0;background:none}blockquote{margin-left:0;padding:.25rem 1rem;color:var(--muted);border-left:4px solid var(--accent)}
table{display:block;max-width:100%;overflow:auto;border-collapse:collapse}th,td{padding:.55rem .75rem;border:1px solid var(--line);text-align:left}th{background:var(--panel)}hr{border:0;border-top:1px solid var(--line);margin:2.5rem 0}.footer{margin-top:4rem;color:var(--muted);font-size:.9rem}
@media(prefers-color-scheme:dark){:root{--bg:#0d1117;--panel:#111821;--text:#e6edf3;--muted:#9daab8;--line:#303a46;--accent:#69aef8;--code:#161e27}}
@media(max-width:800px){.menu{display:inline-block;padding:.4rem .65rem;color:var(--text);background:var(--panel);border:1px solid var(--line);border-radius:.4rem}.layout{display:block}.sidebar{display:none;position:fixed;top:4rem;left:0;width:min(85vw,20rem);z-index:4}.sidebar.open{display:block}main{padding:1.5rem 1.1rem}h1{font-size:2rem}}
""".strip()

SEARCH_JS = """
"use strict";
const input=document.getElementById("site-search"),results=document.getElementById("search-results"),nav=document.getElementById("site-nav");
const sidebar=document.getElementById("sidebar"),toggle=document.getElementById("menu-toggle");let pages=[];
toggle.addEventListener("click",()=>{const open=sidebar.classList.toggle("open");toggle.setAttribute("aria-expanded",String(open));});
document.addEventListener("keydown",event=>{if(event.key==="Escape"){sidebar.classList.remove("open");toggle.setAttribute("aria-expanded","false");}});
function link(url,label){const a=document.createElement("a");a.href=url;a.textContent=label;return a;}
function show(items){results.replaceChildren();for(const page of items){const li=document.createElement("li");li.append(link(page.url,page.title));for(const heading of page.headings){const a=link(page.url+"#"+heading.id,heading.title);a.className="heading-result";li.append(a);}results.append(li);}results.hidden=!input.value;nav.hidden=Boolean(input.value);}
input.addEventListener("input",async()=>{if(!pages.length){try{pages=await (await fetch("search-index.json")).json();}catch{return;}}const query=input.value.trim().toLowerCase();if(!query){show([]);return;}show(pages.filter(page=>[page.title,page.excerpt,...page.headings.map(h=>h.title)].join(" ").toLowerCase().includes(query)));});
""".strip()

PAGE_TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark"><title>{title} · relaypass</title><link rel="stylesheet" href="assets/site.css">
<script src="assets/search.js" defer></script></head><body>
<header class="topbar"><button id="menu-toggle" class="menu" type="button" aria-label="Toggle navigation" aria-expanded="false" aria-controls="sidebar">Menu</button><a class="brand" href="index.html">relaypass docs</a></header>
<div class="layout"><aside class="sidebar" id="sidebar"><label for="site-search">Search documentation</label><input id="site-search" type="search" placeholder="Search…" autocomplete="off">
<div id="search-results" class="search-results" hidden></div><nav id="site-nav" aria-label="Documentation"><ul>{navigation}</ul></nav></aside>
<main><article>{body}</article><footer class="footer">Generated locally from repository Markdown. No external styles, scripts, fonts, or tracking.</footer></main></div>
</body></html>"""


def copy_assets(root: Path, out_dir: Path) -> int:
    source = root / "docs" / "assets"
    count = 0
    for path in sorted(source.rglob("*")):
        if path.is_file():
            target = out_dir / "docs" / "assets" / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            count += 1
    schemas_dir = root / "docs" / "schemas"
    if schemas_dir.is_dir():
        for path in sorted(schemas_dir.rglob("*.json")):
            if path.is_file():
                target = out_dir / "schemas" / path.relative_to(schemas_dir)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
                count += 1
    return count


def build_site(root: Path, out_dir: Path) -> dict[str, Any]:
    root = root.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    assets_dir = out_dir / "assets"
    assets_dir.mkdir(exist_ok=True)
    (assets_dir / "site.css").write_text(SITE_CSS + "\n", encoding="utf-8")
    (assets_dir / "search.js").write_text(SEARCH_JS + "\n", encoding="utf-8")
    (out_dir / ".nojekyll").write_text("Generated documentation site.\n", encoding="utf-8")
    search_entries: list[dict[str, Any]] = []
    pages: list[str] = []
    for source, output, title in PAGES:
        markdown = (root / source).read_text(encoding="utf-8")
        body, headings, excerpt = render_markdown(markdown, source, root)
        navigation = "".join(
            f'<li><a href="{target}"{current}>{label}</a></li>'
            for _, target, label in PAGES
            for current in [' aria-current="page"' if target == output else ""]
        )
        page = PAGE_TEMPLATE.format(title=html.escape(title), navigation=navigation, body=body)
        (out_dir / output).write_text(page, encoding="utf-8")
        pages.append(output)
        search_entries.append({"title": title, "url": output, "headings": headings, "excerpt": excerpt})
    (out_dir / "search-index.json").write_text(json.dumps(search_entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    copied = copy_assets(root, out_dir)
    return {"out_dir": str(out_dir), "pages": pages, "search_entries": len(search_entries), "assets_copied": copied}


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the offline relaypass documentation site")
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root (default: current directory)")
    parser.add_argument("--out", type=Path, default=Path("site"), help="Output directory (default: site)")
    args = parser.parse_args()
    result = build_site(args.root, args.out)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
