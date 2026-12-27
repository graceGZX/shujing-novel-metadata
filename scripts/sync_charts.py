#!/usr/bin/env python3
"""
Incremental Rolling Novel Metadata & Chart Sync Pipeline
--------------------------------------------------------
Runs on a daily/twice-daily schedule (e.g., GitHub Actions) to:
  1. Pull fresh books & rankings from legal open APIs (Bangumi, Gutendex, Open Library)
     and pluggable external RSS / JSON chart feeds (data/chart_feeds.json).
  2. Incrementally merge into data/synced_books.json WITHOUT dropping previously
     discovered books (rolling snowball catalog).
  3. Compare against data/rank_history.json to compute real daily/weekly/monthly
     rank deltas (`rankDelta`) and mark newly discovered entries (`isNew`).
  4. Optionally download legal API covers into raw_covers/ (skips already downloaded).

Usage:
    python3 scripts/sync_charts.py --sources bangumi,gutendex,feeds --limit 24 --commit-snapshot
    python3 scripts/sync_charts.py --sources bangumi,gutendex,openlibrary,feeds --download-covers --commit-snapshot
"""

import argparse
import hashlib
import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
RAW_COVERS_DIR = ROOT / "raw_covers"
CURATED_FILE = DATA_DIR / "books.json"
SYNCED_OUT_FILE = DATA_DIR / "synced_books.json"
RANK_HISTORY_FILE = DATA_DIR / "rank_history.json"
FEEDS_CONFIG_FILE = DATA_DIR / "chart_feeds.json"

HEADERS = {
    "User-Agent": "ShuJingNovelMetadataSync/2.0 (https://github.com/shujing-app/novel-metadata)",
    "Accept": "application/json, application/xml, text/xml",
}

TAG_TO_CATEGORY = [
    ("科幻", "科幻"),
    ("悬疑", "悬疑"),
    ("推理", "悬疑"),
    ("历史", "历史"),
    ("仙侠", "仙侠"),
    ("修真", "仙侠"),
    ("玄幻", "玄幻"),
    ("奇幻", "奇幻"),
    ("都市", "都市"),
    ("言情", "言情"),
    ("恋爱", "言情"),
    ("游戏", "游戏"),
    ("轻小说", "轻小说"),
]

PALETTE_BY_CATEGORY = {
    "玄幻": ["#161A2E", "#313C6B", "#E8C468"],
    "仙侠": ["#102624", "#1F4B45", "#8ED1B5"],
    "奇幻": ["#181A2E", "#363A66", "#C4B5FD"],
    "都市": ["#131824", "#27334F", "#64C4FF"],
    "历史": ["#2B2118", "#574330", "#DFC397"],
    "科幻": ["#0B101D", "#1B2A4A", "#5CE1C6"],
    "悬疑": ["#241421", "#4A2037", "#F07178"],
    "游戏": ["#111C2E", "#1F4273", "#64C4FF"],
    "轻小说": ["#1E2923", "#3D5748", "#E9D29C"],
    "言情": ["#2B1822", "#5C2E45", "#F2A6C4"],
    "公版名著": ["#3A181B", "#6E2B30", "#E8C78E"],
}


def normalize_key(text: str) -> str:
    s = (text or "").strip().lower()
    s = re.sub(r"[\[\(（【].*?[\]\)）】]", "", s)
    s = re.sub(r"[《》\s\-_·•:：,，.。!！?？~～'\"`]+", "", s)
    return s


def slug_for(prefix: str, key: str) -> str:
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]
    return f"{prefix}_{digest}"


def map_categories(raw_tags: List[str], default_cat: str = "轻小说") -> List[str]:
    joined = " ".join(raw_tags)
    found: List[str] = []
    for kw, cat in TAG_TO_CATEGORY:
        if kw in joined and cat not in found:
            found.append(cat)
    return found[:2] if found else [default_cat]


def download_cover_if_needed(book_id: str, image_url: Optional[str]) -> bool:
    if not image_url or not image_url.startswith("http"):
        return False
    RAW_COVERS_DIR.mkdir(parents=True, exist_ok=True)
    target = RAW_COVERS_DIR / f"{book_id}.jpg"
    if target.exists():
        return True
    try:
        resp = requests.get(image_url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        if len(resp.content) > 2048:
            target.write_bytes(resp.content)
            return True
    except Exception as exc:
        print(f"  [cover skip] {book_id}: {exc}")
    return False


# MARK: - Adapter 1: Bangumi Public API v0 (New Releases + Trending Heat + High Rating)

def fetch_bangumi(limit: int, download_covers: bool) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    # Mix of heat (daily/weekly trending), rank (acclaim), and date (fresh new books)
    queries = [
        ("轻小说", "heat", "轻小说"),
        ("小说", "heat", "奇幻"),
        ("轻小说", "rank", "轻小说"),
        ("科幻", "rank", "科幻"),
        ("推理", "rank", "悬疑"),
    ]
    seen_ids = set()
    per_query = max(6, limit // len(queries) + 2)

    for tag, sort_mode, fallback_cat in queries:
        try:
            resp = requests.post(
                "https://api.bgm.tv/v0/search/subjects",
                headers=HEADERS,
                params={"limit": per_query, "offset": 0},
                json={
                    "keyword": "",
                    "sort": sort_mode,
                    "filter": {"type": [1], "tag": [tag]},
                },
                timeout=20,
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            print(f"[Bangumi] skip tag={tag} sort={sort_mode}: {exc}")
            continue

        for idx, item in enumerate(payload.get("data", [])):
            bgm_id = str(item.get("id", ""))
            if not bgm_id or bgm_id in seen_ids:
                continue
            seen_ids.add(bgm_id)

            title = (item.get("name_cn") or item.get("name") or "").strip()
            if not title:
                continue
            # Filter out obvious manga/artbook volumes if tagged exclusively as 漫画
            raw_tags = [t.get("name", "") for t in (item.get("tags") or [])[:10] if t.get("name")]
            if "漫画" in raw_tags and "轻小说" not in raw_tags and "小说" not in raw_tags:
                continue

            cats = map_categories(raw_tags + [tag], default_cat=fallback_cat)
            rating_obj = item.get("rating") or {}
            score = round(float(rating_obj.get("score") or item.get("score") or 8.2), 1)
            if score <= 0:
                score = 8.2
            rank_num = int(rating_obj.get("rank") or 9999)
            col_total = int((item.get("collection") or {}).get("collect") or 0)
            popularity = max(760, min(958, 885 - idx * 5 + min(75, col_total // 180)))

            book_id = f"bgm_{bgm_id}"
            img_url = (item.get("images") or {}).get("large") or (item.get("images") or {}).get("common")
            if download_covers:
                download_cover_if_needed(book_id, img_url)

            summary = (item.get("summary") or "").strip() or f"来自 Bangumi 公开书目库的《{title}》精选条目。"
            if len(summary) > 220:
                summary = summary[:218] + "…"

            year = None
            date_str = item.get("date") or ""
            if len(date_str) >= 4 and date_str[:4].isdigit():
                year = int(date_str[:4])

            results.append(
                {
                    "id": book_id,
                    "title": title,
                    "aliases": [item.get("name")] if item.get("name") and item.get("name") != title else [],
                    "author": "Bangumi 书目",
                    "language": "zh-Hans",
                    "licenseType": "metadata_only",
                    "status": "completed" if rank_num < 400 else "ongoing",
                    "wordCount": 1200000,
                    "year": year,
                    "categories": cats,
                    "tags": raw_tags[:5] or cats,
                    "rating": score,
                    "popularity": popularity,
                    "chartSignals": {
                        "daily": popularity + (18 if sort_mode == "heat" else 2),
                        "weekly": popularity + 8,
                        "monthly": popularity,
                        "heatLabel": f"Bangumi #{rank_num}" if rank_num < 9999 else f"Bangumi {col_total}收藏",
                        "sourceTag": "Bangumi",
                    },
                    "tagline": f"Bangumi 热门{cats[0]}推荐（★{score:.1f}）",
                    "summary": summary,
                    "seriesId": None,
                    "seriesOrder": None,
                    "externalIds": {"bangumi": bgm_id},
                    "coverStyle": {
                        "palette": PALETTE_BY_CATEGORY.get(cats[0], PALETTE_BY_CATEGORY["轻小说"]),
                        "motif": "classic",
                    },
                }
            )
    print(f"[Bangumi] fetched {len(results)} entries")
    return results


# MARK: - Adapter 2: Gutendex / Project Gutenberg Chinese Public Domain

def fetch_gutendex(limit: int) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    try:
        resp = requests.get(
            "https://gutendex.com/books",
            headers=HEADERS,
            params={"languages": "zh", "sort": "popular"},
            timeout=20,
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        print(f"[Gutendex] skipped: {exc}")
        return results

    for idx, item in enumerate((payload.get("results") or [])[:limit]):
        raw_title = (item.get("title") or "").strip()
        if not raw_title:
            continue
        title = raw_title.split("\r")[0].split("\n")[0].strip()
        authors = item.get("authors") or []
        author = authors[0].get("name", "古典名家") if authors else "古典名家"
        downloads = int(item.get("download_count") or 0)
        gid = item.get("id")
        book_id = f"pd_gutenberg_{gid}"
        pop = max(720, min(915, 860 - idx * 6))

        results.append(
            {
                "id": book_id,
                "title": title,
                "aliases": [],
                "author": author,
                "language": "zh-Hans",
                "licenseType": "public_domain",
                "status": "completed",
                "wordCount": 350000,
                "year": None,
                "categories": ["公版名著", "古典文学"],
                "tags": ["公版直读", "Project Gutenberg", "经典名著"],
                "rating": 9.0,
                "popularity": pop,
                "chartSignals": {
                    "daily": pop - 6,
                    "weekly": pop + 4,
                    "monthly": pop + 14,
                    "heatLabel": f"{downloads} 次下载",
                    "sourceTag": "Gutenberg",
                },
                "tagline": "公版经典文献，支持免版权壁垒自由阅读",
                "summary": f"收录于 Project Gutenberg 公共领域书库的中文典籍《{title}》，作者 {author}。",
                "seriesId": None,
                "seriesOrder": None,
                "publicDomainUrl": f"https://www.gutenberg.org/ebooks/{gid}",
                "coverStyle": {
                    "palette": PALETTE_BY_CATEGORY["公版名著"],
                    "motif": "classic",
                },
            }
        )
    print(f"[Gutendex] fetched {len(results)} entries")
    return results


# MARK: - Adapter 3: Open Library Daily/Weekly/Monthly Trending API (Optional Global Bestsellers)

def fetch_openlibrary(limit: int) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    seen = set()
    for period in ("daily", "weekly"):
        try:
            resp = requests.get(
                f"https://openlibrary.org/trending/{period}.json",
                headers=HEADERS,
                params={"limit": max(5, limit // 2)},
                timeout=20,
            )
            resp.raise_for_status()
            works = resp.json().get("works") or []
        except Exception as exc:
            print(f"[OpenLibrary:{period}] skipped: {exc}")
            continue

        for idx, w in enumerate(works):
            title = (w.get("title") or "").strip()
            if not title or title.lower() in seen:
                continue
            seen.add(title.lower())
            authors = w.get("author_name") or []
            author = authors[0] if authors else "Open Library"
            ol_key = (w.get("key") or title).split("/")[-1]
            book_id = f"ol_{re.sub(r'[^a-z0-9_]', '', ol_key.lower())[:20]}" or slug_for("ol", title)
            pop = max(750, 915 - idx * 6)
            year = w.get("first_publish_year")
            results.append(
                {
                    "id": book_id,
                    "title": title,
                    "aliases": [],
                    "author": author,
                    "language": "en",
                    "licenseType": "metadata_only",
                    "status": "completed",
                    "wordCount": 320000,
                    "year": year if isinstance(year, int) else None,
                    "categories": ["奇幻", "出版经典"],
                    "tags": ["全球热榜", "Open Library"],
                    "rating": 8.6,
                    "popularity": pop,
                    "chartSignals": {
                        "daily": pop + (16 if period == "daily" else 0),
                        "weekly": pop + (16 if period == "weekly" else 4),
                        "monthly": pop,
                        "heatLabel": f"OL {period} #{idx + 1}",
                        "sourceTag": "OpenLibrary",
                    },
                    "tagline": f"Open Library 全球{period}热读榜单作品",
                    "summary": f"登上 Open Library {period} 趋势榜的《{title}》（作者：{author}）。",
                    "seriesId": None,
                    "seriesOrder": None,
                    "coverStyle": {
                        "palette": PALETTE_BY_CATEGORY["奇幻"],
                        "motif": "classic",
                    },
                }
            )
    print(f"[OpenLibrary] fetched {len(results)} entries")
    return results


# MARK: - Adapter 4: Pluggable RSS / JSON External Feeds (Chinese Web Novel Daily/Weekly/Monthly Charts)

def fetch_configured_feeds(download_covers: bool) -> List[Dict[str, Any]]:
    if not FEEDS_CONFIG_FILE.exists():
        return []
    cfg = json.loads(FEEDS_CONFIG_FILE.read_text(encoding="utf-8"))
    results: List[Dict[str, Any]] = []

    for feed in cfg.get("feeds", []):
        if not feed.get("enabled"):
            continue
        url = feed.get("url", "").strip()
        if not url:
            continue
        feed_type = (feed.get("type") or "json").lower()
        period = (feed.get("period") or "daily").lower()
        default_cat = feed.get("category") or "玄幻"
        source_name = feed.get("name") or "外部榜单"

        try:
            resp = requests.get(url, headers=HEADERS, timeout=20)
            resp.raise_for_status()
            if feed_type == "json":
                items = resp.json()
                if isinstance(items, dict):
                    items = items.get("items") or items.get("books") or items.get("data") or []
                for idx, raw in enumerate(items[:60]):
                    title = (raw.get("title") or "").strip()
                    if not title:
                        continue
                    author = (raw.get("author") or source_name).strip()
                    cats = raw.get("categories") or [raw.get("category") or default_cat]
                    book_id = slug_for("ext", f"{normalize_key(title)}_{normalize_key(author)}")
                    if download_covers:
                        download_cover_if_needed(book_id, raw.get("coverUrl"))
                    rank = int(raw.get("rank") or (idx + 1))
                    base_score = max(780, 998 - rank * 4)
                    results.append(
                        {
                            "id": book_id,
                            "title": title,
                            "aliases": raw.get("aliases") or [],
                            "author": author,
                            "language": "zh-Hans",
                            "licenseType": "metadata_only",
                            "status": raw.get("status") or "ongoing",
                            "wordCount": int(raw.get("wordCount") or 1500000),
                            "year": raw.get("year") or datetime.now(timezone.utc).year,
                            "categories": cats,
                            "tags": raw.get("tags") or cats,
                            "rating": float(raw.get("rating") or 8.7),
                            "popularity": base_score,
                            "chartSignals": {
                                "daily": base_score + (24 if period == "daily" else 4),
                                "weekly": base_score + (24 if period == "weekly" else 4),
                                "monthly": base_score + (24 if period == "monthly" else 0),
                                "heatLabel": raw.get("heatLabel") or f"{source_name} #{rank}",
                                "sourceTag": source_name,
                            },
                            "tagline": raw.get("tagline") or f"{source_name}上榜新热作品",
                            "summary": raw.get("summary") or f"来自 {source_name} 的上榜小说《{title}》。",
                            "seriesId": None,
                            "seriesOrder": None,
                            "coverStyle": {
                                "palette": PALETTE_BY_CATEGORY.get(cats[0], PALETTE_BY_CATEGORY["玄幻"]),
                                "motif": "classic",
                            },
                        }
                    )
            elif feed_type == "rss":
                root = ET.fromstring(resp.content)
                entries = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
                for idx, entry in enumerate(entries[:40]):
                    t_el = entry.find("title")
                    if t_el is None:
                        t_el = entry.find("{http://www.w3.org/2005/Atom}title")
                    raw_title = (t_el.text or "").strip() if t_el is not None else ""
                    if not raw_title:
                        continue
                    # Parse optional "《书名》 - 作者" or "书名 / 作者" patterns from RSS titles
                    title = raw_title
                    author = source_name
                    m = re.match(r"^[《「【]?([^》」】\-–/]+)[》」】]?\s*[\-–/]\s*(.+)$", raw_title)
                    if m:
                        title = m.group(1).strip()
                        author = m.group(2).strip()
                    book_id = slug_for("rss", f"{normalize_key(title)}_{normalize_key(author)}")
                    base_score = max(780, 990 - idx * 5)
                    results.append(
                        {
                            "id": book_id,
                            "title": title,
                            "aliases": [],
                            "author": author,
                            "language": "zh-Hans",
                            "licenseType": "metadata_only",
                            "status": "ongoing",
                            "wordCount": 1200000,
                            "year": datetime.now(timezone.utc).year,
                            "categories": [default_cat],
                            "tags": [default_cat, source_name],
                            "rating": 8.6,
                            "popularity": base_score,
                            "chartSignals": {
                                "daily": base_score + (22 if period == "daily" else 0),
                                "weekly": base_score + (22 if period == "weekly" else 0),
                                "monthly": base_score + (22 if period == "monthly" else 0),
                                "heatLabel": f"{source_name} #{idx + 1}",
                                "sourceTag": source_name,
                            },
                            "tagline": f"{source_name}热榜收录",
                            "summary": f"通过外部 RSS 榜单订阅同步的条目《{title}》。",
                            "seriesId": None,
                            "seriesOrder": None,
                            "coverStyle": {
                                "palette": PALETTE_BY_CATEGORY.get(default_cat, PALETTE_BY_CATEGORY["玄幻"]),
                                "motif": "classic",
                            },
                        }
                    )
            print(f"[Feed:{source_name}] synced OK")
        except Exception as exc:
            print(f"[Feed:{source_name}] skipped: {exc}")

    return results


# MARK: - Rolling Snowball Merge + Real Rank History Delta Computation

def rolling_merge(incoming: List[Dict[str, Any]], now_iso: str) -> Dict[str, Any]:
    curated: List[Dict[str, Any]] = json.loads(CURATED_FILE.read_text(encoding="utf-8"))
    curated_keys = set()
    for b in curated:
        curated_keys.add(normalize_key(b["title"]))
        for a in b.get("aliases", []):
            curated_keys.add(normalize_key(a))

    existing_synced: List[Dict[str, Any]] = []
    if SYNCED_OUT_FILE.exists():
        try:
            existing_synced = json.loads(SYNCED_OUT_FILE.read_text(encoding="utf-8"))
        except Exception:
            existing_synced = []

    by_norm_title: Dict[str, Dict[str, Any]] = {}
    for b in existing_synced:
        k = normalize_key(b.get("title", ""))
        if k and k not in curated_keys:
            by_norm_title[k] = b

    new_added = 0
    updated_existing = 0

    for item in incoming:
        k = normalize_key(item.get("title", ""))
        if not k or k in curated_keys:
            continue
        if k in by_norm_title:
            # Update dynamic fields while preserving stable id & firstSeenAt
            old = by_norm_title[k]
            old["rating"] = item.get("rating") or old.get("rating")
            old["popularity"] = max(int(old.get("popularity") or 0), int(item.get("popularity") or 0))
            old["status"] = item.get("status") or old.get("status")
            old["wordCount"] = max(int(old.get("wordCount") or 0), int(item.get("wordCount") or 0))
            old["chartSignals"] = item.get("chartSignals") or old.get("chartSignals") or {}
            old["lastSeenAt"] = now_iso
            if not old.get("firstSeenAt"):
                old["firstSeenAt"] = now_iso
            updated_existing += 1
        else:
            item["firstSeenAt"] = now_iso
            item["lastSeenAt"] = now_iso
            by_norm_title[k] = item
            new_added += 1

    # Cap rolling pool cleanly to highest-signal 800 synced books to keep mobile catalog snappy
    merged = sorted(
        by_norm_title.values(),
        key=lambda x: (-(x.get("popularity") or 0), x.get("lastSeenAt") or "", x.get("id") or ""),
    )[:800]

    SYNCED_OUT_FILE.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"total_synced": len(merged), "new_added": new_added, "updated": updated_existing}


def update_rank_history_snapshot(commit_snapshot: bool, now_iso: str) -> None:
    """Computes real daily/weekly/monthly rank positions and persists history for build.py delta calculation."""
    today_str = now_iso[:10]
    history: Dict[str, Any] = {
        "lastSnapshotDate": "",
        "previousRanks": {"daily": {}, "weekly": {}, "monthly": {}},
        "currentRanks": {"daily": {}, "weekly": {}, "monthly": {}},
    }
    if RANK_HISTORY_FILE.exists():
        try:
            history = json.loads(RANK_HISTORY_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass

    curated = json.loads(CURATED_FILE.read_text(encoding="utf-8"))
    synced = json.loads(SYNCED_OUT_FILE.read_text(encoding="utf-8")) if SYNCED_OUT_FILE.exists() else []
    combined = curated + [s for s in synced if s.get("id") not in {c["id"] for c in curated}]

    def rank_ids(period: str) -> Dict[str, int]:
        rows = []
        for b in combined:
            sig = b.get("chartSignals") or {}
            pop = int(b.get("popularity") or 800)
            score = int(sig.get(period) or pop)
            rows.append((score, float(b.get("rating") or 8.0), b["id"]))
        rows.sort(key=lambda x: (-x[0], -x[1], x[2]))
        return {bid: idx for idx, (_, _, bid) in enumerate(rows[:100], start=1)}

    new_ranks = {p: rank_ids(p) for p in ("daily", "weekly", "monthly")}

    # Rotate currentRanks -> previousRanks ONLY when moving to a new UTC day (so reruns same day keep today's delta!)
    if history.get("lastSnapshotDate") and history["lastSnapshotDate"] != today_str and history.get("currentRanks"):
        history["previousRanks"] = history["currentRanks"]
    elif not history.get("previousRanks", {}).get("daily"):
        history["previousRanks"] = new_ranks

    history["currentRanks"] = new_ranks
    history["lastSnapshotDate"] = today_str
    history["updatedAt"] = now_iso

    if commit_snapshot or not RANK_HISTORY_FILE.exists():
        RANK_HISTORY_FILE.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[RankHistory] updated snapshot for {today_str} -> {RANK_HISTORY_FILE}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Incremental rolling sync for novel metadata & charts.")
    parser.add_argument(
        "--sources",
        default="bangumi,gutendex,feeds",
        help="Comma-separated adapters: bangumi, gutendex, openlibrary, feeds",
    )
    parser.add_argument("--limit", type=int, default=24, help="Max items per adapter")
    parser.add_argument("--download-covers", action="store_true", help="Download real covers into raw_covers/")
    parser.add_argument("--commit-snapshot", action="store_true", help="Update data/rank_history.json snapshot")
    args = parser.parse_args()

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    selected = {s.strip().lower() for s in args.sources.split(",") if s.strip()}
    collected: List[Dict[str, Any]] = []

    if "bangumi" in selected:
        collected.extend(fetch_bangumi(limit=args.limit, download_covers=args.download_covers))
    if "gutendex" in selected:
        collected.extend(fetch_gutendex(limit=min(12, args.limit)))
    if "openlibrary" in selected:
        collected.extend(fetch_openlibrary(limit=min(12, args.limit)))
    if "feeds" in selected:
        collected.extend(fetch_configured_feeds(download_covers=args.download_covers))

    stats = rolling_merge(collected, now_iso=now_iso)
    update_rank_history_snapshot(commit_snapshot=args.commit_snapshot, now_iso=now_iso)
    print(
        f"Rolling Sync OK: +{stats['new_added']} new books, {stats['updated']} updated, "
        f"rolling synced pool = {stats['total_synced']} books."
    )
    print("Next step: run `python3 scripts/build.py` to incrementally rebuild CDN dist/.")


if __name__ == "__main__":
    main()
