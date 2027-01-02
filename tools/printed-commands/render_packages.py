#!/usr/bin/env python3
"""Render packages.json as one static HTML page. Standard library only.

Usage:
    python3 render_packages.py                  # writes packages.html next to packages.json
    python3 render_packages.py --out page.html
"""
from __future__ import annotations

import argparse
import datetime as _dt
import html
import json
import sys
from pathlib import Path
from typing import List, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from versions import npm_key, parse_version  # noqa: E402

COLUMNS = (
    ("Package", "name"),
    ("Store", "store"),
    ("Owner", "owner"),
    ("Source", "source"),
    ("License", "license"),
    ("Live version", "live_version"),
    ("Code version", "code_version"),
    ("Release tag", "release_tag"),
    ("Last checked", "last_checked"),
    ("Notes", "note"),
)


def drift(row: dict) -> Optional[str]:
    """Say when the code on the default branch is ahead of, or behind, the live version."""
    live, code = row.get("live_version"), row.get("code_version") or ""
    if "dynamic" in code:
        return None  # read from a tag, which may sit on another branch
    if row.get("store") == "npm":
        lk, ck = (key if len(key[0]) == 3 else None for key in (npm_key(live or ""), npm_key(code)))
    else:
        lk, ck = parse_version(live or ""), parse_version(code)
    if lk is None or ck is None or lk == ck:
        return None
    return "code is ahead of the store" if ck > lk else "code is behind the store"


def notes(row: dict) -> List[str]:
    out = []
    if row.get("found_by") == "search" and not (row.get("note") or "").lower().startswith("found by search"):
        out.append("found by search")
    if row.get("deprecated"):
        out.append("deprecated" + (f", use {row['successor']}" if row.get("successor") else ""))
    d = drift(row)
    if d:
        out.append(d)
    if row.get("note"):
        out.append(row["note"])
    return out


def cell_text(row: dict, key: str) -> str:
    if key == "release_tag":
        return row.get("release_tag") or ("none" if str(row.get("tag_status", "")).startswith("none") else "not checked")
    if key == "last_checked":
        return (row.get("last_checked") or "")[:16].replace("T", " ")
    if key == "note":
        return " ".join(notes(row))
    value = row.get(key)
    return "" if value is None else str(value)


def is_link(value) -> bool:
    return isinstance(value, str) and value.startswith("https://")


def render_html(doc: dict) -> str:
    rows = doc["packages"]
    head = "".join(f"<th scope=\"col\">{html.escape(label)}</th>" for label, _ in COLUMNS)
    body = []
    for row in rows:
        cells = []
        for _, key in COLUMNS:
            text = html.escape(cell_text(row, key))
            if key == "name" and is_link(row.get("store_url")):
                text = f'<a href="{html.escape(row["store_url"])}">{text}</a>'
            elif key == "source" and is_link(row.get("source")):
                text = f'<a href="{html.escape(row["source"])}">{html.escape(row["source"].removeprefix("https://github.com/"))}</a>'
            elif key == "release_tag" and not row.get("release_tag"):
                text = f'<span class="none">{text}</span>'
            elif key == "note":
                text = "<br>".join(html.escape(n) for n in notes(row))
            cells.append(f"<td>{text}</td>")
        body.append("<tr>" + "".join(cells) + "</tr>")
    dates = [r.get("last_checked") for r in rows]
    checked = "Not all of them have been checked." if rows else ""
    if dates and all(dates):
        checked = f"The oldest check is from {html.escape(min(dates, key=_dt.datetime.fromisoformat))} (Pacific)."
    n_search = sum(1 for r in rows if r.get("found_by") == "search")
    n_none = sum(1 for r in rows if str(r.get("tag_status", "")).startswith("none"))
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Published packages</title>
<style>
  :root {{ color-scheme: light dark; --fg:#1b1b1b; --bg:#fafaf8; --line:#d8d6cf; --mute:#5c5a54; --warn:#8a4b00; }}
  @media (prefers-color-scheme: dark) {{ :root {{ --fg:#ecebe6; --bg:#17171a; --line:#3a3a40; --mute:#a3a19a; --warn:#f0b36b; }} }}
  body {{ margin:2rem auto; max-width:78rem; padding:0 1rem; font:15px/1.5 system-ui, sans-serif; color:var(--fg); background:var(--bg); }}
  h1 {{ font-size:1.4rem; margin:0 0 .25rem; }}
  p {{ margin:.25rem 0 1rem; color:var(--mute); }}
  .wrap {{ overflow-x:auto; }}
  table {{ border-collapse:collapse; width:100%; min-width:62rem; }}
  th, td {{ text-align:left; vertical-align:top; padding:.45rem .6rem; border-bottom:1px solid var(--line); }}
  th {{ font-weight:600; white-space:nowrap; }}
  td:nth-child(6), td:nth-child(7), td:nth-child(8) {{ font-variant-numeric:tabular-nums; white-space:nowrap; }}
  .none {{ color:var(--warn); }}
  a {{ color:inherit; }}
</style>
</head>
<body>
<h1>Published packages</h1>
<p>{len(rows)} packages. {n_search} found by search, {n_none} without a git tag for the live version. {checked} Source: packages.json, rewritten by refresh_packages.py from the public stores and each repo that has a manifest here.</p>
<div class="wrap">
<table>
<thead><tr>{head}</tr></thead>
<tbody>
{chr(10).join(body)}
</tbody>
</table>
</div>
</body>
</html>
"""


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--packages", type=Path, default=HERE / "packages.json")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args(argv)
    doc = json.loads(args.packages.read_text(encoding="utf-8"))
    out = args.out or args.packages.with_name("packages.html")
    if out.exists() and out.samefile(args.packages):
        print(f"error: {out} is the table itself, so nothing was written", file=sys.stderr)
        return 2
    out.write_text(render_html(doc), encoding="utf-8")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
