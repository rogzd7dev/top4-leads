#!/usr/bin/env python3
"""M3 multi-track pack splitter.

One command splits a cleaned.csv by its track field into per-track
directories. Each track directory contains: cleaned.csv (that track's
subset), free_sample_10.csv, paid_pack_40.csv and report.md (a short
per-track table). Both input shapes are supported: a single mixed-track
file and per-track files. Splitting follows clean_leads' rules: grade D
never enters a pack, the free pack takes the first 10 surviving rows, the
paid pack the next 40, and the input order is preserved (clean_leads output
is already sorted by grade priority) - no re-sorting, no grade changes.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import clean_leads as cl

UNCLASSIFIED = "Unclassified"


def track_dir_name(track: str) -> str:
    """One safe path component: no separators, no leading dot (so never ".."),
    and short enough for any file system."""
    name = re.sub(r"[\x00-\x1f/\\:\*\?\"<>\|\s]+", "_", (track or "").strip())
    return name.strip("_.")[:60] or UNCLASSIFIED


def write_track_report(path: str, track: str, rows: list[dict], generated_at: str):
    by_grade: dict[str, int] = {}
    for r in rows:
        by_grade[r.get("grade", "")] = by_grade.get(r.get("grade", ""), 0) + 1
    dist = ", ".join(f"{g} {by_grade.get(g, 0)}" for g in "ABCD")
    lines = [f"# Track pack: {track}", "",
             f"Generated at (UTC): {generated_at} total {len(rows)} leads - grade distribution: {dist}", ""]
    for r in rows:
        lines.append(f"- [{r.get('grade', '-')}] {r.get('name', '') or '(unnamed)'}"
                     f" | {r.get('round', '') or '-'} | {r.get('website', '') or '-'}")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def split_tracks(cleaned_path: str, out_dir: str,
                 generated_at: str = "") -> dict:
    with open(cleaned_path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    if not generated_at:
        generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    groups: dict[str, list[dict]] = {}
    order: list[str] = []
    for r in rows:
        # Track names are normalized by removing all whitespace, and the result is used as the grouping key and group name;
        # the original track column in cleaned.csv is left untouched.
        track = re.sub(r"\s+", "", r.get("track", "") or "") or UNCLASSIFIED
        if track not in groups:
            groups[track] = []
            order.append(track)
        groups[track].append(r)
    os.makedirs(out_dir, exist_ok=True)
    summary: dict[str, dict] = {}
    used: set[str] = set()
    for track in order:
        sub = groups[track]
        # Two tracks may map to one name ("A/B" and "A_B", or only differ in
        # case, which some file systems ignore): number the later one.
        base = dir_name = track_dir_name(track)
        n = 2
        while dir_name.lower() in used:
            dir_name = f"{base}_{n}"
            n += 1
        used.add(dir_name.lower())
        tdir = os.path.join(out_dir, dir_name)
        os.makedirs(tdir, exist_ok=True)
        cl.write_csv(os.path.join(tdir, "cleaned.csv"), sub)
        alive = [r for r in sub if r.get("grade") != "D"]
        cl.write_csv(os.path.join(tdir, "free_sample_10.csv"),
                     alive[:cl.FREE_PACK_SIZE])
        cl.write_csv(os.path.join(tdir, "paid_pack_40.csv"),
                     alive[cl.FREE_PACK_SIZE:cl.FREE_PACK_SIZE + cl.PAID_PACK_SIZE])
        write_track_report(os.path.join(tdir, "report.md"), track, sub, generated_at)
        summary[track] = {
            "dir": dir_name,
            "total": len(sub),
            "grades": {g: sum(1 for r in sub if r.get("grade") == g) for g in "ABCD"},
            "free_pack": min(len(alive), cl.FREE_PACK_SIZE),
            "paid_pack": max(0, min(len(alive) - cl.FREE_PACK_SIZE, cl.PAID_PACK_SIZE)),
        }
    return {"tracks": summary, "total": len(rows)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Split cleaned.csv  into per-track packs")
    ap.add_argument("input", help="cleaned.csv path")
    ap.add_argument("--out-dir", default="tracks-out", help="per-track pack output root directory")
    args = ap.parse_args(argv)
    try:
        summary = split_tracks(args.input, args.out_dir)
    except (OSError, ValueError, csv.Error) as e:
        print(f"error: {args.input}: {e}", file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
