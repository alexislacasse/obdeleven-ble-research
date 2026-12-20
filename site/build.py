#!/usr/bin/env python3
"""Build the project website (GitHub Pages) from the Markdown docs.

The site is generated, never edited by hand: ``site/index.md`` is the home
page and ``docs/*.md`` become one page each, so the docs stay the single
source of truth.

    pip install "markdown==3.11.5"
    python site/build.py                 # writes build/site/
    python -m http.server -d build/site  # preview at http://localhost:8000

Links between docs (``protocol.md#8-...``) are rewritten to the generated
pages; links to code and other repository files point to GitHub.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import posixpath
import re
import shutil
import unicodedata
from pathlib import Path

import markdown

ROOT = Path(__file__).resolve().parent.parent
SITE_SRC = ROOT / "site"

REPO = "alexislacasse/obdeleven-ble-research"
REPO_URL = f"https://github.com/{REPO}"
SITE_URL = "https://alexislacasse.github.io/obdeleven-ble-research/"

# source file (relative to ROOT) -> output page, title, description
PAGES = [
    {
        "src": "site/index.md",
        "out": "index.html",
        "nav": "Home",
        "title": "OBDeleven BLE protocol: open documentation, Python client and firmware emulators",
        "description": (
            "Open documentation of the Bluetooth LE protocol used by the OBDeleven "
            "OBD-II car diagnostics adapter, a Python client for it, and emulators "
            "that run the adapter's real gen2 and gen3 STM32 firmware for testing "
            "without hardware."
        ),
        "toc": False,
    },
    {
        "src": "docs/introduction.md",
        "out": "introduction.html",
        "nav": "Introduction",
        "title": "Introduction to car diagnostics: ECUs, CAN, K-line, UDS and Bluetooth LE",
        "description": (
            "A beginner's guide from \"OBD is for car diagnostics\" to bytes on the "
            "wire: ECUs, CAN bus, K-line, ISO-TP, UDS, KWP2000, VW TP2.0, Bluetooth "
            "LE and how the OBDeleven adapter bridges them."
        ),
        "toc": True,
    },
    {
        "src": "docs/protocol.md",
        "out": "protocol.html",
        "nav": "Protocol",
        "title": "OBDeleven adapter BLE protocol reference (frames, commands, sessions)",
        "description": (
            "Byte-level reference of the OBDeleven adapter protocol: BLE GATT "
            "service FFE0/FFE1, frame format, CRC, scrambling, command opcodes, "
            "CAN / ISO-TP / TP2.0 / TP1.6 / K-line sessions and the radio firmware."
        ),
        "toc": True,
    },
    {
        "src": "docs/emulator.md",
        "out": "emulator.html",
        "nav": "Emulators",
        "title": "Emulating STM32 car-adapter firmware with Unicorn (gen2 and gen3)",
        "description": (
            "How the OBDeleven gen2 (STM32F105) and gen3 (STM32G0) firmware run in "
            "a Unicorn-based Cortex-M emulator with simulated peripherals, Bluetooth "
            "radio, CAN bus and K-line ECUs."
        ),
        "toc": True,
    },
]

SRC_TO_OUT = {p["src"]: p["out"] for p in PAGES}
SRC_TO_OUT["README.md"] = "index.html"


def github_slug(value: str, separator: str = "-") -> str:
    """Heading ids the way GitHub makes them, so existing #anchors keep working."""
    value = unicodedata.normalize("NFKC", value).strip().lower()
    value = re.sub(r"[^\w\- ]", "", value)
    return value.replace(" ", separator)


def rewrite_href(href: str, src: str) -> str:
    if re.match(r"^[a-z][a-z0-9+.-]*:", href) or href.startswith(("#", "//")):
        return href
    path, _, anchor = href.partition("#")
    if not path:
        return href
    target = posixpath.normpath(posixpath.join(posixpath.dirname(src), path))
    if target in SRC_TO_OUT:
        out = SRC_TO_OUT[target]
        return out + (f"#{anchor}" if anchor else "")
    kind = "tree" if (ROOT / target).is_dir() else "blob"
    return f"{REPO_URL}/{kind}/main/{target}" + (f"#{anchor}" if anchor else "")


def render(page: dict, template: str, nav_pages: list[dict], updated: str) -> str:
    text = (ROOT / page["src"]).read_text(encoding="utf-8")
    md = markdown.Markdown(
        extensions=["tables", "fenced_code", "toc", "sane_lists", "md_in_html"],
        extension_configs={"toc": {"slugify": github_slug, "toc_depth": "2"}},
        output_format="html",
    )
    body = md.convert(text)
    body = re.sub(
        r'href="([^"]+)"',
        lambda m: 'href="%s"' % html.escape(rewrite_href(html.unescape(m.group(1)), page["src"])),
        body,
    )
    # wide tables scroll inside their own box on small screens
    body = body.replace("<table>", '<div class="table"><table>').replace("</table>", "</table></div>")

    toc = ""
    if page["toc"] and md.toc_tokens:
        items = []
        tokens = md.toc_tokens
        if len(tokens) == 1 and tokens[0]["level"] == 1:  # the page title: list its sections
            tokens = tokens[0]["children"]
        for tok in tokens:
            for t in [tok] + tok.get("children", []):
                items.append(f'<li><a href="#{t["id"]}">{t["name"]}</a></li>')
        toc = (
            '<details class="toc"><summary>On this page</summary><ul>'
            + "".join(items)
            + "</ul></details>"
        )

    # contents list goes right after the page title
    if toc and "</h1>" in body:
        body = body.replace("</h1>", "</h1>\n" + toc, 1)
        toc = ""

    nav = "".join(
        '<a href="{out}"{cur}>{nav}</a>'.format(
            out=p["out"], nav=p["nav"], cur=' aria-current="page"' if p is page else ""
        )
        for p in nav_pages
    )
    source = f'{REPO_URL}/blob/main/{page["src"]}'
    canonical = SITE_URL + ("" if page["out"] == "index.html" else page["out"])

    jsonld = ""
    if page["out"] == "index.html":
        jsonld = json.dumps(
            {
                "@context": "https://schema.org",
                "@type": "SoftwareSourceCode",
                "name": "obdeleven-ble-research",
                "description": page["description"],
                "url": SITE_URL,
                "codeRepository": REPO_URL,
                "programmingLanguage": "Python",
                "license": "https://opensource.org/licenses/MIT",
                "keywords": "OBDeleven, OBD-II, Bluetooth LE, CAN bus, UDS, K-line, "
                "reverse engineering, firmware emulation, STM32, Unicorn",
            },
            indent=1,
        )
        jsonld = f'<script type="application/ld+json">\n{jsonld}\n</script>'

    return (
        template.replace("{{title}}", html.escape(page["title"]))
        .replace("{{description}}", html.escape(page["description"]))
        .replace("{{canonical}}", canonical)
        .replace("{{site_url}}", SITE_URL)
        .replace("{{repo_url}}", REPO_URL)
        .replace("{{source_url}}", source)
        .replace("{{updated}}", updated)
        .replace("{{jsonld}}", jsonld)
        .replace("{{nav}}", nav)
        .replace("{{toc}}", toc)
        .replace("{{body}}", body)
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=ROOT / "build" / "site")
    args = ap.parse_args()

    out: Path = args.out
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    template = (SITE_SRC / "template.html").read_text(encoding="utf-8")
    today = dt.date.today().isoformat()
    for page in PAGES:
        (out / page["out"]).write_text(render(page, template, PAGES, today), encoding="utf-8")

    shutil.copy(SITE_SRC / "style.css", out / "style.css")
    (out / ".nojekyll").write_text("")
    (out / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {SITE_URL}sitemap.xml\n")
    urls = "".join(
        f"  <url><loc>{SITE_URL}{'' if p['out'] == 'index.html' else p['out']}</loc>"
        f"<lastmod>{today}</lastmod></url>\n"
        for p in PAGES
    )
    (out / "sitemap.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{urls}</urlset>\n"
    )
    not_found = {
        "src": "site/404.md", "out": "404.html", "nav": "", "toc": False,
        "title": "Page not found", "description": "This page does not exist.",
    }
    page_404 = render(not_found, template, PAGES, today)
    page_404 = re.sub(r'<link rel="canonical"[^>]*>\n|<meta property="og:url"[^>]*>\n', "", page_404)
    page_404 = page_404.replace(
        "<head>",
        '<head>\n<meta name="robots" content="noindex">\n'
        '<base href="/obdeleven-ble-research/">',  # 404 is served at any path depth
        1,
    )
    (out / "404.html").write_text(page_404, encoding="utf-8")
    print(f"site written to {out} ({len(PAGES)} pages)")


if __name__ == "__main__":
    main()
