#!/usr/bin/env python3
"""M3 static HTML free-sample preview page generator.

Input: any subset CSV of cleaned output (free_sample_10.csv, cleaned.csv, ...).
Output: a single self-contained preview.html - all CSS inline, no external
resources, no scripts. Displayed fields: project name / track / round /
grade / website / contact points (missing values show a placeholder).
All text is passed through html.escape before entering the page.
"""

from __future__ import annotations

import argparse
import csv
import html
import sys

CSS = """
body{font-family:-apple-system,'Segoe UI',Roboto,'Helvetica Neue',Arial,sans-serif;
margin:0;background:#f6f7f9;color:#1c2333}
header{background:#12355b;color:#fff;padding:28px 20px}
header h1{margin:0 0 6px;font-size:24px}
header p{margin:0;opacity:.85;font-size:13px}
main{max-width:960px;margin:0 auto;padding:20px}
.card{background:#fff;border:1px solid #e2e6ee;border-radius:10px;
padding:16px 18px;margin-bottom:12px}
.card h2{margin:0 0 8px;font-size:18px;display:inline-block}
.grade{display:inline-block;margin-left:10px;padding:1px 10px;border-radius:20px;
background:#eef3ff;color:#12355b;font-weight:700;font-size:13px}
.meta{font-size:13px;color:#5a6a86;margin:2px 0}
.meta b{color:#1c2333}
a{color:#1663c7;text-decoration:none}
footer{max-width:960px;margin:0 auto;padding:0 20px 28px;font-size:12px;color:#8a97ad}
"""


def render_preview(rows: list[dict], title: str, limit: int = 0) -> str:
    """rows is a list of dicts from a cleaned CSV; when limit > 0, only the first limit rows are used."""
    shown = rows[:limit] if limit and limit > 0 else list(rows)
    esc = html.escape
    parts = ["<!DOCTYPE html>", '<html lang="en">', "<head>",
             '<meta charset="utf-8">',
             '<meta name="viewport" content="width=device-width, initial-scale=1">',
             f"<title>{esc(title)}</title>",
             f"<style>{CSS}</style>", "</head>", "<body>",
             f"<header><h1>{esc(title)}</h1>"
             f"<p>{len(shown)}  sample rows (source data: {len(rows)} rows)</p></header>",
             "<main>"]
    for r in shown:
        name = esc(r.get("name", "") or "(unnamed)")
        track = esc(r.get("track", "") or "-")
        round_ = esc(r.get("round", "") or "-")
        grade = esc(r.get("grade", "") or "-")
        website = (r.get("website", "") or "").strip()
        wurl = website if "://" in website else "https://" + website
        if website and not wurl.lower().startswith(("http://", "https://")):
            site_html = esc(website)  # shown, but never a clickable javascript: link
        elif website:
            site_html = f'<a href="{esc(wurl, quote=True)}">{esc(website)}</a>'
        else:
            site_html = "- (website TBD - placeholder)"
        contacts = esc(r.get("contacts", "") or "") or "- (contact point TBD - placeholder)"
        parts.append(
            '<div class="card">'
            f"<h2>{name}</h2><span class=\"grade\">{grade}</span>"
            f"<p class=\"meta\">Track: <b>{track}</b>  Round: <b>{round_}</b></p>"
            f"<p class=\"meta\">Website: {site_html}</p>"
            f"<p class=\"meta\">Public contact points: {contacts}</p>"
            "</div>")
    parts.append("</main>")
    parts.append("<footer>This page is a static sample showcase page, generated offline by a local script, "
                 "with no external resources or scripts.</footer>")
    parts.append("</body></html>")
    return "\n".join(parts)


def load_rows(path: str) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Static HTML free sample showcase page generator")
    ap.add_argument("input", help="Input CSV (free_sample_10.csv  or  cleaned subset)")
    ap.add_argument("--out", default="preview.html", help="Output HTML path")
    ap.add_argument("--title", default="Top 4 leads free sample", help="page title")
    ap.add_argument("--limit", type=int, default=0,
                    help="maximum rows to display (0=all, default 0)")
    args = ap.parse_args(argv)
    try:
        rows = load_rows(args.input)
        page = render_preview(rows, args.title, args.limit)
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(page)
    except (OSError, ValueError, csv.Error) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    shown = min(len(rows), args.limit) if args.limit > 0 else len(rows)
    print(f"preview: rows={len(rows)} shown={shown} out={args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
