#!/usr/bin/env python3
"""
Enrich Novel Metadata with Verified Public Real HD Cover URLs
-------------------------------------------------------------
Queries unauthenticated public book-catalog metadata endpoints (WeRead public
search, Bangumi Open API v0, Open Library) for real book cover image URLs,
verifies every URL returns HTTP 200 image bytes, and stores pure metadata URLs
in data/cover_urls.json (no copyrighted image binaries stored in git).

Usage:
    python3 scripts/enrich_covers.py [--workers 6] [--limit 0] [--refresh]
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
RAW_COVERS_DIR = ROOT / "raw_covers"
COVER_URLS_PATH = DATA_DIR / "cover_urls.json"

MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
BGM_UA = "ShuJingApp/1.0 (https://github.com/graceGZX/shujing-novel-metadata)"


def normalize_title(text: str) -> str:
    s = text.strip().lower()
    s = re.sub(r"\.(txt|epub|azw3|mobi|pdf|cbz)$", "", s, flags=re.I)
    s = re.sub(r"[\[\(（【].*?[\]\)）】]", " ", s)
    s = s.replace("《", " ").replace("》", " ")
    s = re.sub(
        r"(精校版?|全本|完结|未删减|无错|校对版?|典藏版?|珍藏版?|完整版?|番外|合集)",
        "",
        s,
    )
    s = re.sub(r"[\s\-_·•:：,，.。!！?？~～'\"`]+", "", s)
    return s


def has_raw_cover(book_id: str) -> bool:
    for ext in (".webp", ".png", ".jpg", ".jpeg"):
        if (RAW_COVERS_DIR / f"{book_id}{ext}").is_file():
            return True
    return False


def hd_variant(cover_url: str) -> str:
    if "/s_" in cover_url and ("myqcloud.com" in cover_url or "weread.qq.com" in cover_url):
        return cover_url.replace("/s_", "/t6_")
    return cover_url


def verify_image_url(url: str, timeout: int = 12) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": MOBILE_UA, "Range": "bytes=0-4095"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status not in (200, 206):
                return False
            ct = (resp.headers.get("Content-Type") or "").lower()
            cl = resp.headers.get("Content-Length")
            chunk = resp.read(4096)
            if len(chunk) < 256:
                return False
            # Reject known tiny 1x1 or HTML error pages
            if "text/html" in ct or "application/json" in ct:
                return False
            if cl and cl.isdigit() and int(cl) < 1024:
                return False
            return True
    except Exception:
        return False


def score_candidate(cand_title: str, cand_author: str, norm_title: str, norm_author: str) -> int:
    item_norm = normalize_title(cand_title)
    item_author = cand_author.strip().lower()
    if not item_norm:
        return 0
    score = 0
    if item_norm == norm_title:
        score += 700
    elif item_norm.startswith(norm_title) or norm_title.startswith(item_norm):
        score += 520
    elif item_norm in norm_title or norm_title in item_norm:
        score += 360

    if norm_author and norm_author not in ("佚名", "本地导入", "bangumi 书目"):
        if item_author == norm_author:
            score += 450
        elif norm_author in item_author or item_author in norm_author:
            score += 320
    return score


def query_weread(title: str, author: str) -> Optional[Tuple[str, str]]:
    norm_title = normalize_title(title)
    norm_author = author.strip().lower()
    queries = [title]
    if author and author not in ("佚名",):
        queries.append(f"{title} {author}")

    for q in queries:
        url = (
            "https://weread.qq.com/web/search/global?keyword="
            + urllib.parse.quote(q)
            + "&maxIdx=0&fragmentSize=120&count=6"
        )
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": MOBILE_UA, "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=18) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        except Exception:
            continue

        best_score = 0
        best_cov = None
        for w in data.get("books") or []:
            bi = w.get("bookInfo") or {}
            cov = (bi.get("cover") or "").strip()
            if not cov.startswith("http"):
                continue
            sc = score_candidate(bi.get("title") or "", bi.get("author") or "", norm_title, norm_author)
            if sc > best_score:
                best_score = sc
                best_cov = cov

        if best_cov and best_score >= 450:
            hd = hd_variant(best_cov)
            if hd != best_cov and verify_image_url(hd):
                return hd, "weread"
            if verify_image_url(best_cov):
                return best_cov, "weread"
    return None


def query_bangumi(title: str, author: str) -> Optional[Tuple[str, str]]:
    norm_title = normalize_title(title)
    norm_author = author.strip().lower()
    url = "https://api.bgm.tv/v0/search/subjects?limit=6"
    payload = json.dumps({"keyword": title, "filter": {"type": [1]}}).encode("utf-8")
    try:
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={
                "User-Agent": BGM_UA,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=14) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except Exception:
        return None

    best_score = 0
    best_cov = None
    for item in data.get("data") or []:
        t = (item.get("name_cn") or item.get("name") or "").strip()
        imgs = item.get("images") or {}
        cov = imgs.get("large") or imgs.get("common") or imgs.get("medium") or ""
        if not cov.startswith("http"):
            continue
        sc = score_candidate(t, "", norm_title, norm_author)
        if sc > best_score:
            best_score = sc
            best_cov = cov

    if best_cov and best_score >= 500 and verify_image_url(best_cov):
        return best_cov, "bangumi"
    return None


def resolve_one(book: Dict[str, Any]) -> Tuple[str, Optional[Tuple[str, str]]]:
    bid = book["id"]
    title = book["title"]
    author = book.get("author", "")
    hit = query_weread(title, author)
    if hit:
        return bid, hit
    # Try aliases on WeRead if present
    for alias in (book.get("aliases") or [])[:2]:
        if alias and alias != title:
            hit = query_weread(alias, author)
            if hit:
                return bid, hit
    # Fallback to Bangumi (great for Japanese light novels)
    hit = query_bangumi(title, author)
    if hit:
        return bid, hit
    return bid, None


def main() -> None:
    parser = argparse.ArgumentParser(description="Enrich catalog books with verified real HD cover URLs.")
    parser.add_argument("--workers", type=int, default=6, help="Parallel lookup threads (default 6)")
    parser.add_argument("--limit", type=int, default=0, help="Max new books to resolve this run (0 = all)")
    parser.add_argument("--refresh", action="store_true", help="Re-resolve even if already cached")
    args = parser.parse_args()

    books = json.loads((DATA_DIR / "books.json").read_text(encoding="utf-8"))
    synced_path = DATA_DIR / "synced_books.json"
    if synced_path.exists():
        synced = json.loads(synced_path.read_text(encoding="utf-8"))
        seen = {b["id"] for b in books}
        for sb in synced:
            if sb.get("id") and sb["id"] not in seen:
                books.append(sb)
                seen.add(sb["id"])

    existing: Dict[str, Any] = {}
    if COVER_URLS_PATH.exists() and not args.refresh:
        try:
            existing = json.loads(COVER_URLS_PATH.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    # Prioritize Home hero & sections first, then high popularity books
    sections_cfg = json.loads((DATA_DIR / "sections.json").read_text(encoding="utf-8"))
    priority_ids: List[str] = [h["bookId"] for h in sections_cfg.get("hero", [])]
    for sec in sections_cfg.get("sections", []):
        priority_ids.extend(sec.get("bookIds", []))
    priority_rank = {bid: i for i, bid in enumerate(priority_ids)}

    pending = [
        b
        for b in books
        if not has_raw_cover(b["id"]) and (args.refresh or b["id"] not in existing)
    ]
    pending.sort(key=lambda b: (priority_rank.get(b["id"], 99999), -(b.get("popularity") or 0)))

    if args.limit > 0:
        pending = pending[: args.limit]

    print(
        f"Total books: {len(books)} | Already mapped: {len(existing)} | Pending lookup: {len(pending)}",
        flush=True,
    )
    if not pending:
        print("Nothing to enrich.")
        return

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    t0 = time.time()
    resolved_count = 0
    missed_count = 0

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(resolve_one, b): b for b in pending}
        for idx, fut in enumerate(as_completed(futures), start=1):
            b = futures[fut]
            try:
                bid, hit = fut.result()
            except Exception:
                bid, hit = b["id"], None
            if hit:
                url, src = hit
                existing[bid] = {"url": url, "source": src, "verifiedAt": now_iso}
                resolved_count += 1
            else:
                missed_count += 1
            if idx % 25 == 0 or idx == len(pending):
                elapsed = time.time() - t0
                print(
                    f"  [{idx}/{len(pending)}] resolved={resolved_count} missed={missed_count} ({elapsed:.1f}s)",
                    flush=True,
                )
                # Periodic checkpoint so partial progress is never lost
                sorted_out = dict(sorted(existing.items()))
                COVER_URLS_PATH.write_text(
                    json.dumps(sorted_out, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )

    sorted_out = dict(sorted(existing.items()))
    COVER_URLS_PATH.write_text(
        json.dumps(sorted_out, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        f"Done in {time.time() - t0:.1f}s -> {COVER_URLS_PATH} "
        f"(total mapped: {len(sorted_out)}, new: {resolved_count}, missed: {missed_count})",
        flush=True,
    )


if __name__ == "__main__":
    main()
