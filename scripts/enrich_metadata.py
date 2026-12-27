#!/usr/bin/env python3
"""
Optional metadata & cover enricher using legal public APIs (Bangumi & Open Library).
Downloads real covers into raw_covers/{book_id}.jpg when externalIds are configured,
then you can re-run `python3 scripts/build.py` to crop to 3:4 WebP and re-extract colors.

Usage:
    python3 scripts/enrich_metadata.py --bangumi-search "无职转生"
    python3 scripts/enrich_metadata.py --sync-covers
"""

import argparse
import json
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parent.parent
BOOKS_FILE = ROOT / "data" / "books.json"
RAW_COVERS_DIR = ROOT / "raw_covers"

HEADERS = {
    "User-Agent": "NovelPosterWallMetadata/1.0 (https://github.com/yourname/novel-metadata)",
    "Accept": "application/json",
}


def search_bangumi(keyword: str) -> None:
    url = "https://api.bgm.tv/v0/search/subjects"
    resp = requests.post(
        url,
        headers=HEADERS,
        json={"keyword": keyword, "filter": {"type": [1]}},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    for item in data.get("data", [])[:5]:
        print(
            f"[Bangumi #{item['id']}] {item.get('name_cn') or item.get('name')} "
            f"| rating={item.get('score')} | cover={(item.get('images') or {}).get('large')}"
        )


def sync_covers_from_external_ids() -> None:
    books = json.loads(BOOKS_FILE.read_text(encoding="utf-8"))
    RAW_COVERS_DIR.mkdir(parents=True, exist_ok=True)
    for b in books:
        ext = b.get("externalIds") or {}
        bgm_id = ext.get("bangumi")
        if not bgm_id:
            continue
        target = RAW_COVERS_DIR / f"{b['id']}.jpg"
        if target.exists():
            print(f"Skip {b['id']}: raw cover already exists")
            continue
        resp = requests.get(f"https://api.bgm.tv/v0/subjects/{bgm_id}", headers=HEADERS, timeout=15)
        resp.raise_for_status()
        img_url = (resp.json().get("images") or {}).get("large")
        if not img_url:
            print(f"No cover image for {b['id']} (Bangumi #{bgm_id})")
            continue
        img_resp = requests.get(img_url, headers=HEADERS, timeout=20)
        img_resp.raise_for_status()
        target.write_bytes(img_resp.content)
        print(f"Downloaded raw cover -> {target}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Enrich metadata/covers from legal public APIs.")
    parser.add_argument("--bangumi-search", help="Search Bangumi books (type=1) by keyword")
    parser.add_argument("--sync-covers", action="store_true", help="Download covers for books with externalIds.bangumi")
    args = parser.parse_args()

    if args.bangumi_search:
        search_bangumi(args.bangumi_search)
    if args.sync_covers:
        sync_covers_from_external_ids()
    if not args.bangumi_search and not args.sync_covers:
        parser.print_help()


if __name__ == "__main__":
    main()
