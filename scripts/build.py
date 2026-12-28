#!/usr/bin/env python3
"""
Novel Metadata Build Pipeline
-----------------------------
Validates data/*.json, normalizes 3:4 WebP covers (or renders print-grade
procedural hardcover fallbacks), extracts dominant/accent colors from pixels,
and emits CDN-ready artifacts into dist/.

Usage:
    python3 scripts/build.py [--cdn-base https://cdn.example.com]
"""

import argparse
import colorsys
from concurrent.futures import ProcessPoolExecutor
import gzip
import hashlib
import json
import math
import os
import random
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont, ImageOps

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
RAW_COVERS_DIR = ROOT / "raw_covers"
DIST_DIR = ROOT / "dist"
COVERS_OUT_DIR = DIST_DIR / "covers"
BOOKS_OUT_DIR = DIST_DIR / "books"

COVER_SIZE = (600, 800)  # Standard 3:4 portrait poster ratio
SCHEMA_VERSION = 1

FONT_SERIF_CANDIDATES = [
    "/System/Library/Fonts/Supplemental/Songti.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSerifCJK-Bold.ttc",
]
FONT_SANS_CANDIDATES = [
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
]


def load_font(candidates: List[str], size: int, index: int = 0) -> ImageFont.FreeTypeFont:
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size, index=index)
            except Exception:
                try:
                    return ImageFont.truetype(path, size=size)
                except Exception:
                    continue
    return ImageFont.load_default()


def hex_to_rgb(hex_color: str) -> Tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def rgb_to_hex(rgb: Tuple[int, int, int]) -> str:
    return "#{:02X}{:02X}{:02X}".format(
        max(0, min(255, int(rgb[0]))),
        max(0, min(255, int(rgb[1]))),
        max(0, min(255, int(rgb[2]))),
    )


def normalize_title(text: str) -> str:
    """Mirror of iOS BookTitleNormalizer: strips noise brackets, editions, and punctuation."""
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


def validate_data(
    books: List[Dict[str, Any]],
    series_list: List[Dict[str, Any]],
    sections_cfg: Dict[str, Any],
) -> None:
    errors: List[str] = []
    book_ids = set()
    series_ids = {s["id"] for s in series_list}

    slug_re = re.compile(r"^[a-z0-9_\-]{3,64}$")
    required_book_fields = ["id", "title", "author", "status", "categories", "summary", "licenseType"]

    for idx, b in enumerate(books):
        for field in required_book_fields:
            if field not in b or b[field] in (None, "", []):
                errors.append(f"books[{idx}] missing required field '{field}'")
        bid = b.get("id", "")
        if not slug_re.match(bid):
            errors.append(f"books[{idx}] invalid id '{bid}'")
        if bid in book_ids:
            errors.append(f"duplicate book id '{bid}'")
        book_ids.add(bid)

        if b.get("status") not in ("completed", "ongoing", "hiatus"):
            errors.append(f"{bid}: invalid status '{b.get('status')}'")
        if b.get("licenseType") not in ("metadata_only", "public_domain"):
            errors.append(f"{bid}: invalid licenseType '{b.get('licenseType')}'")
        if b.get("licenseType") == "metadata_only" and b.get("publicDomainUrl"):
            errors.append(f"{bid}: metadata_only entry must NOT set publicDomainUrl")
        if b.get("seriesId") and b["seriesId"] not in series_ids:
            errors.append(f"{bid}: unknown seriesId '{b['seriesId']}'")
        rating = b.get("rating")
        if rating is not None and not (0 <= rating <= 10):
            errors.append(f"{bid}: rating out of range [0, 10]")

    for item in sections_cfg.get("hero", []):
        if item.get("bookId") not in book_ids:
            errors.append(f"hero references unknown bookId '{item.get('bookId')}'")

    for sec in sections_cfg.get("sections", []):
        sid = sec.get("id", "<unnamed>")
        for bid in sec.get("bookIds", []):
            if bid not in book_ids:
                errors.append(f"section '{sid}' references unknown bookId '{bid}'")
        for ser_id in sec.get("seriesIds", []):
            if ser_id not in series_ids:
                errors.append(f"section '{sid}' references unknown seriesId '{ser_id}'")

    if errors:
        print("Validation FAILED:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        sys.exit(1)


def find_raw_cover(book_id: str) -> Optional[Path]:
    for ext in (".webp", ".png", ".jpg", ".jpeg"):
        candidate = RAW_COVERS_DIR / f"{book_id}{ext}"
        if candidate.is_file():
            return candidate
    return None


def extract_palette(img: Image.Image) -> Dict[str, Any]:
    """
    Extracts an iOS-backdrop-friendly dominantColor (darkened if overly bright)
    and a high-contrast accentColor from the cover image pixels.
    """
    small = img.convert("RGB").resize((64, 85), Image.Resampling.BILINEAR)
    quantized = small.quantize(colors=12, method=Image.Quantize.MEDIANCUT)
    palette_data = quantized.getpalette()
    counts = sorted(quantized.getcolors() or [], reverse=True)

    swatches: List[Tuple[int, Tuple[int, int, int], Tuple[float, float, float]]] = []
    for count, idx in counts:
        r, g, b = palette_data[idx * 3 : idx * 3 + 3]
        h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
        swatches.append((count, (r, g, b), (h, s, v)))

    if not swatches:
        return {"dominantColor": "#1A2230", "accentColor": "#D4AF6A", "isDark": True}

    # Dominant: highest weight color with reasonable depth for ambient backdrop
    dom_rgb = swatches[0][1]
    for count, rgb, (h, s, v) in swatches[:5]:
        if 0.08 <= v <= 0.65:
            dom_rgb = rgb
            break
    # Clamp brightness slightly so dark-mode iOS ambient headers stay legible
    dh, ds, dv = colorsys.rgb_to_hsv(*(c / 255.0 for c in dom_rgb))
    backdrop_v = min(max(dv, 0.14), 0.38)
    backdrop_s = min(max(ds, 0.22), 0.72)
    br, bg, bb = colorsys.hsv_to_rgb(dh, backdrop_s, backdrop_v)
    dominant_hex = rgb_to_hex((int(br * 255), int(bg * 255), int(bb * 255)))

    # Accent: best vibrancy * visibility score
    best_accent = swatches[0][1]
    best_score = -1.0
    for count, rgb, (h, s, v) in swatches:
        score = (s * 0.75 + v * 0.45) * (1.0 if v > 0.4 else 0.4)
        if score > best_score:
            best_score = score
            best_accent = rgb
    ah, a_s, av = colorsys.rgb_to_hsv(*(c / 255.0 for c in best_accent))
    ar, ag, ab = colorsys.hsv_to_rgb(ah, max(a_s, 0.35), max(av, 0.72))
    accent_hex = rgb_to_hex((int(ar * 255), int(ag * 255), int(ab * 255)))

    avg_lum = sum(0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2] for _, rgb, _ in swatches[:3]) / (
        3.0 * 255.0
    )
    return {
        "dominantColor": dominant_hex,
        "accentColor": accent_hex,
        "isDark": avg_lum < 0.55,
    }


def render_procedural_cover(book: Dict[str, Any]) -> Image.Image:
    """Renders a 600x800 editorial hardcover fallback poster when no raw cover is present."""
    w, h = COVER_SIZE
    style = book.get("coverStyle") or {}
    palette = style.get("palette") or ["#162032", "#2B405E", "#E5C17B"]
    motif = style.get("motif") or "classic"

    c1 = hex_to_rgb(palette[0])
    c2 = hex_to_rgb(palette[1])
    c_accent = hex_to_rgb(palette[2] if len(palette) > 2 else "#E5C17B")

    # 1. Vertical gradient base + radial top-right light
    img = Image.new("RGB", (w, h), c1)
    pixels = img.load()
    for y in range(h):
        ty = y / float(h - 1)
        # Smooth curve favoring deep bottom
        blend = math.sin(ty * math.pi * 0.85)
        r0 = c1[0] * (1 - blend) + c2[0] * blend
        g0 = c1[1] * (1 - blend) + c2[1] * blend
        b0 = c1[2] * (1 - blend) + c2[2] * blend
        for x in range(w):
            # Subtle spine shadow on far left + gentle highlight on upper right
            spine = 0.72 + 0.28 * min(1.0, x / 28.0) if x < 28 else 1.0
            dx = (x - w * 0.78) / w
            dy = (y - h * 0.22) / h
            glow = max(0.0, 1.0 - math.sqrt(dx * dx + dy * dy) * 1.9) * 0.18
            rr = int(min(255, (r0 * spine) + c_accent[0] * glow))
            gg = int(min(255, (g0 * spine) + c_accent[1] * glow))
            bb = int(min(255, (b0 * spine) + c_accent[2] * glow))
            pixels[x, y] = (rr, gg, bb)

    # 2. Subtle deterministic paper grain
    rng = random.Random(book["id"])
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # Spine crease line
    draw.line([(26, 0), (26, h)], fill=(255, 255, 255, 24), width=1)
    draw.line([(28, 0), (28, h)], fill=(0, 0, 0, 60), width=2)

    # 3. Motif artwork (subtle geometric/atmospheric graphics)
    ac_soft = (c_accent[0], c_accent[1], c_accent[2], 42)
    ac_mid = (c_accent[0], c_accent[1], c_accent[2], 88)
    ac_strong = (c_accent[0], c_accent[1], c_accent[2], 170)

    if motif == "mystic":
        cx, cy = int(w * 0.62), int(h * 0.66)
        for radius in (135, 195, 255):
            draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], outline=ac_soft, width=2)
        for deg in range(0, 360, 15):
            rad = math.radians(deg)
            r1 = 180 if deg % 45 == 0 else 188
            r2 = 205
            draw.line(
                [cx + r1 * math.cos(rad), cy + r1 * math.sin(rad), cx + r2 * math.cos(rad), cy + r2 * math.sin(rad)],
                fill=ac_mid,
                width=2,
            )
        # Subtle diamond star
        pts = [(cx, cy - 90), (cx + 22, cy - 22), (cx + 90, cy), (cx + 22, cy + 22), (cx, cy + 90), (cx - 22, cy + 22), (cx - 90, cy), (cx - 22, cy - 22)]
        draw.polygon(pts, outline=ac_mid)
    elif motif == "xianxia":
        # Layered ink mountain silhouettes at bottom
        for layer, (base_y, amp, alpha) in enumerate([(620, 75, 45), (670, 58, 70), (725, 42, 95)]):
            poly = [(0, h)]
            phase = rng.uniform(0, 6.28)
            for px in range(0, w + 15, 15):
                py = base_y - abs(math.sin(px * 0.0085 + phase) * amp + math.cos(px * 0.017 + layer) * (amp * 0.4))
                poly.append((px, py))
            poly.append((w, h))
            draw.polygon(poly, fill=(8, 12, 18, alpha))
        # Crescent moon halo
        draw.ellipse([400, 110, 500, 210], outline=ac_mid, width=2)
        draw.ellipse([416, 126, 484, 194], fill=(c_accent[0], c_accent[1], c_accent[2], 24))
    elif motif == "scifi":
        # Fine orbital arcs + coordinate ticks
        for r in (220, 320, 420):
            draw.arc([w - r, h - r - 60, w + r, h + r - 60], 170, 290, fill=ac_soft, width=2)
        for gx in range(70, w - 40, 45):
            for gy in range(470, h - 90, 45):
                draw.ellipse([gx - 1, gy - 1, gx + 1, gy + 1], fill=ac_mid)
    elif motif == "urban":
        # Bold editorial diagonal stripes
        for offset in range(-120, 260, 46):
            draw.line([(w - 220 + offset, h), (w + 60 + offset, h - 380)], fill=ac_soft, width=14)
    else:
        # Classic editorial double frame + corner ornaments
        draw.rectangle([52, 46, w - 42, h - 46], outline=ac_soft, width=2)
        draw.rectangle([62, 56, w - 52, h - 56], outline=ac_mid, width=1)

    # Fine outer framing line (consistent cohesive shelf look across all genres)
    draw.rectangle([48, 42, w - 38, h - 42], outline=(c_accent[0], c_accent[1], c_accent[2], 70), width=1)

    # 4. Typography
    cat_font = load_font(FONT_SANS_CANDIDATES, 22)
    author_font = load_font(FONT_SANS_CANDIDATES, 26)
    meta_font = load_font(FONT_SANS_CANDIDATES, 20)

    # Category pill at top-left
    primary_cat = book["categories"][0]
    badge_text = f" {primary_cat} "
    if book.get("licenseType") == "public_domain":
        badge_text = f" 公版直读 · {primary_cat} "
    bbox = draw.textbbox((0, 0), badge_text, font=cat_font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    bx, by = 78, 86
    draw.rounded_rectangle(
        [bx, by, bx + tw + 24, by + th + 16],
        radius=16,
        fill=(c_accent[0], c_accent[1], c_accent[2], 42),
        outline=ac_strong,
        width=1,
    )
    draw.text((bx + 12, by + 6), badge_text, font=cat_font, fill=(248, 245, 238, 235))

    # Main title (adaptive sizing & clean wrapping)
    title = book["title"]
    if len(title) <= 4:
        title_size = 92
        max_chars = 4
    elif len(title) <= 6:
        title_size = 76
        max_chars = 5
    else:
        title_size = 64
        max_chars = 6

    title_font = load_font(FONT_SERIF_CANDIDATES, title_size, index=1)
    lines: List[str] = []
    curr = ""
    for ch in title:
        curr += ch
        if len(curr) >= max_chars:
            lines.append(curr)
            curr = ""
    if curr:
        lines.append(curr)

    ty_cursor = 188
    for line in lines:
        # Soft drop shadow for legibility
        draw.text((80, ty_cursor + 3), line, font=title_font, fill=(0, 0, 0, 110))
        draw.text((78, ty_cursor), line, font=title_font, fill=(252, 249, 242, 250))
        ty_cursor += int(title_size * 1.24)

    # Accent divider bar under title
    bar_y = ty_cursor + 18
    draw.rectangle([78, bar_y, 178, bar_y + 4], fill=ac_strong)

    # Tagline / subtitle
    tagline = (book.get("tagline") or "").strip()
    if tagline:
        sub_y = bar_y + 24
        wrapped = [tagline[i : i + 17] for i in range(0, min(len(tagline), 34), 17)]
        for wl in wrapped:
            draw.text((78, sub_y), wl, font=meta_font, fill=(235, 232, 224, 190))
            sub_y += 30

    # Bottom footer: Author + Rating / WordCount
    footer_y = h - 128
    draw.line([(78, footer_y - 18), (w - 68, footer_y - 18)], fill=(255, 255, 255, 38), width=1)
    draw.text((78, footer_y), f"{book['author']} 著", font=author_font, fill=(248, 245, 238, 235))

    meta_parts = []
    if book.get("rating"):
        meta_parts.append(f"★ {book['rating']:.1f}")
    wc = book.get("wordCount") or 0
    if wc >= 10000:
        meta_parts.append(f"{wc // 10000}万字")
    status_label = {"completed": "已完结", "ongoing": "连载中", "hiatus": "暂缓"}.get(book["status"], "")
    if status_label:
        meta_parts.append(status_label)
    draw.text((78, footer_y + 38), " · ".join(meta_parts), font=meta_font, fill=(c_accent[0], c_accent[1], c_accent[2], 220))

    # Small red/gold seal stamp at bottom right for classic/xianxia aesthetics
    stamp_text = book["categories"][0][0]
    stamp_box = [w - 118, footer_y + 4, w - 72, footer_y + 50]
    draw.rounded_rectangle(stamp_box, radius=6, outline=ac_strong, width=2, fill=(c_accent[0], c_accent[1], c_accent[2], 32))
    stamp_font = load_font(FONT_SERIF_CANDIDATES, 26, index=1)
    sb = draw.textbbox((0, 0), stamp_text, font=stamp_font)
    sw, sh = sb[2] - sb[0], sb[3] - sb[1]
    draw.text(
        (stamp_box[0] + (46 - sw) / 2, stamp_box[1] + (46 - sh) / 2 - 3),
        stamp_text,
        font=stamp_font,
        fill=(252, 249, 242, 235),
    )

    return Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")


def process_cover(book: Dict[str, Any]) -> Tuple[Path, Dict[str, Any], str]:
    raw_path = find_raw_cover(book["id"])
    if raw_path:
        with Image.open(raw_path) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            final_img = ImageOps.fit(im, COVER_SIZE, method=Image.Resampling.LANCZOS)
        source_kind = "raw"
    else:
        final_img = render_procedural_cover(book)
        source_kind = "generated"

    out_path = COVERS_OUT_DIR / f"{book['id']}.webp"
    final_img.save(out_path, format="WEBP", quality=86, method=6)
    colors = extract_palette(final_img)
    return out_path, colors, source_kind


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json(path: Path, data: Any, minify: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if minify:
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    else:
        text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    path.write_text(text, encoding="utf-8")


def build_preview_html(home_data: Dict[str, Any], catalog_items: List[Dict[str, Any]], books_map: Dict[str, Dict[str, Any]]) -> str:
    """Generates an original iOS editorial Novel Poster Wall preview with a top Peek swipeable book wall."""
    embedded = json.dumps(
        {"home": home_data, "catalog": catalog_items, "books": books_map},
        ensure_ascii=False,
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>书境 · iOS 原创小说海报墙预览</title>
<style>
  :root {{
    --stage-bg: radial-gradient(circle at 22% 16%, #1f2433 0%, #0a0c12 58%, #050609 100%);
    --phone-bg: #0f1116;
    --phone-card: rgba(255,255,255,0.06);
    --phone-text: #f5f4f0;
    --phone-muted: rgba(242,239,232,0.58);
    --phone-border: rgba(255,255,255,0.10);
    --tab-bg: rgba(18,20,26,0.82);
    --serif: "Songti SC", "STSong", "Noto Serif CJK SC", Georgia, serif;
    --sans: -apple-system, BlinkMacSystemFont, "SF Pro Display", "PingFang SC", sans-serif;
  }}
  body.light {{
    --phone-bg: #f6f4ef;
    --phone-card: rgba(28,25,23,0.05);
    --phone-text: #1c1917;
    --phone-muted: rgba(28,25,23,0.55);
    --phone-border: rgba(28,25,23,0.09);
    --tab-bg: rgba(252,250,246,0.86);
  }}
  * {{ box-sizing: border-box; -webkit-tap-highlight-color: transparent; }}
  body {{
    margin: 0; min-height: 100vh;
    background: var(--stage-bg); color: #f5f4f0; font-family: var(--sans);
    -webkit-font-smoothing: antialiased;
    display: flex; flex-direction: column; align-items: center; padding: 18px 16px 36px;
  }}
  .stage-bar {{
    width: 100%; max-width: 960px;
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px;
    margin-bottom: 16px; padding: 10px 16px;
    background: rgba(255,255,255,0.06); backdrop-filter: blur(18px);
    border: 1px solid rgba(255,255,255,0.10); border-radius: 16px;
  }}
  .stage-title {{ font-size: 14px; font-weight: 600; display: flex; align-items: center; gap: 8px; }}
  .badge {{ font-size: 11px; padding: 2px 8px; border-radius: 999px; background: rgba(212,175,106,0.16); color: #e8c78e; border: 1px solid rgba(212,175,106,0.34); }}
  .stage-controls {{ display: flex; align-items: center; gap: 8px; flex: 1; justify-content: flex-end; min-width: 260px; }}
  .stage-controls input {{
    flex: 1; max-width: 360px; padding: 7px 12px; border-radius: 10px;
    background: rgba(0,0,0,0.34); border: 1px solid rgba(255,255,255,0.14);
    color: #fff; font-size: 12px; outline: none;
  }}
  .stage-controls button {{
    padding: 7px 12px; border-radius: 10px; border: 1px solid rgba(255,255,255,0.15);
    background: rgba(255,255,255,0.08); color: #fff; font-size: 12px; cursor: pointer;
  }}
  .scrape-banner {{ width: 100%; max-width: 414px; margin-bottom: 12px; display: none; }}
  .scrape-hit {{
    display: flex; align-items: center; gap: 12px; padding: 10px 14px; border-radius: 14px;
    background: rgba(34,197,94,0.14); border: 1px solid rgba(134,239,172,0.4); cursor: pointer;
  }}
  .scrape-hit img {{ width: 38px; height: 50px; border-radius: 6px; object-fit: cover; }}

  /* iPhone Frame */
  .phone {{
    position: relative; width: 414px; max-width: 100%; height: 856px;
    border-radius: 52px; background: var(--phone-bg); color: var(--phone-text);
    box-shadow: 0 36px 90px rgba(0,0,0,0.68), 0 0 0 10px #1e2027, 0 0 0 12px rgba(255,255,255,0.13);
    overflow: hidden; display: flex; flex-direction: column;
  }}
  .dynamic-island {{
    position: absolute; top: 12px; left: 50%; transform: translateX(-50%); z-index: 40;
    width: 122px; height: 34px; border-radius: 999px; background: #000; pointer-events: none;
  }}
  .status-bar {{
    position: absolute; top: 0; left: 0; right: 0; height: 52px; z-index: 35;
    display: flex; align-items: center; justify-content: space-between;
    padding: 0 28px; font-size: 14px; font-weight: 600; color: #fff;
    pointer-events: none;
  }}
  body.light .status-bar {{ color: #fff; text-shadow: 0 1px 6px rgba(0,0,0,0.45); }}

  .scroll-view {{
    flex: 1; overflow-y: auto; overflow-x: hidden; scrollbar-width: none; padding-bottom: 98px;
  }}
  .scroll-view::-webkit-scrollbar {{ display: none; }}

  /* ORIGINAL TOP STAGE: Ambient Mood Glow + Peek 3D-Depth Swipeable Book Wall */
  .top-stage {{
    position: relative;
    padding: 58px 0 18px;
    transition: background 0.45s ease;
    overflow: hidden;
  }}
  .top-header {{
    display: flex; align-items: center; justify-content: space-between;
    padding: 0 20px 14px; color: #fff;
  }}
  .top-brand {{
    font-family: var(--serif); font-size: 22px; font-weight: 700; letter-spacing: 1px;
    display: flex; align-items: center; gap: 8px;
  }}
  .top-brand small {{ font-family: var(--sans); font-size: 11px; font-weight: 500; opacity: 0.65; letter-spacing: 0; }}
  .top-btns {{ display: flex; gap: 8px; }}
  .icon-pill {{
    width: 32px; height: 32px; border-radius: 999px;
    border: 1px solid rgba(255,255,255,0.2); background: rgba(0,0,0,0.22);
    backdrop-filter: blur(14px); color: #fff; font-size: 13px; cursor: pointer;
    display: flex; align-items: center; justify-content: center;
  }}

  /* Peek Carousel: Center Card Prominent + Left/Right Neighbors Visible */
  .peek-wrap {{ position: relative; }}
  .peek-track {{
    display: flex; gap: 16px; overflow-x: auto;
    padding: 6px 89px 14px;
    scroll-snap-type: x mandatory; scroll-behavior: smooth; scrollbar-width: none;
  }}
  .peek-track::-webkit-scrollbar {{ display: none; }}
  .peek-item {{
    flex: 0 0 236px; scroll-snap-align: center; cursor: pointer;
    transition: transform 0.32s cubic-bezier(.22,.61,.36,1), opacity 0.32s ease;
    transform: scale(0.89); opacity: 0.56;
  }}
  .peek-item.active {{ transform: scale(1); opacity: 1; }}
  .peek-cover {{
    position: relative; width: 236px; height: 314px; border-radius: 18px; overflow: hidden;
    box-shadow: 0 22px 46px rgba(0,0,0,0.52), 0 0 0 1px rgba(255,255,255,0.18);
  }}
  .peek-cover img {{ width: 100%; height: 100%; object-fit: cover; display: block; }}
  .peek-badge {{
    position: absolute; top: 10px; right: 10px;
    font-size: 10px; font-weight: 700; padding: 3px 8px; border-radius: 999px;
    background: rgba(0,0,0,0.56); backdrop-filter: blur(10px);
    border: 1px solid rgba(255,255,255,0.2); color: #fff;
  }}
  .peek-nav {{
    position: absolute; top: 146px; z-index: 8;
    width: 28px; height: 28px; border-radius: 999px;
    background: rgba(0,0,0,0.32); backdrop-filter: blur(10px);
    border: 1px solid rgba(255,255,255,0.16); color: #fff;
    cursor: pointer; display: flex; align-items: center; justify-content: center;
  }}
  .peek-nav.prev {{ left: 10px; }}
  .peek-nav.next {{ right: 10px; }}

  /* Literary Quote Caption Below Center Poster */
  .spotlight-caption {{
    padding: 4px 26px 0; text-align: center; color: #fff; min-height: 92px;
  }}
  .spot-quote {{
    font-family: var(--serif); font-size: 15px; line-height: 1.5;
    color: rgba(255,255,255,0.95); margin: 0 0 8px;
  }}
  .spot-meta {{
    font-size: 12px; color: rgba(255,255,255,0.72);
    display: flex; align-items: center; justify-content: center; gap: 8px; flex-wrap: wrap;
  }}
  .spot-dots {{
    display: flex; justify-content: center; gap: 6px; margin-top: 12px;
  }}
  .spot-dot {{
    width: 6px; height: 6px; border-radius: 999px; border: none; padding: 0;
    background: rgba(255,255,255,0.30); cursor: pointer; transition: all .22s ease;
  }}
  .spot-dot.active {{ width: 20px; background: #fff; }}

  /* Signature Novel Feature: Compact "Continue Reading" Bookmark Pill */
  .bookmark-strip {{
    margin: 2px 16px 8px; padding: 11px 13px; border-radius: 16px;
    background: var(--phone-card); border: 1px solid var(--phone-border);
    display: flex; align-items: center; gap: 12px; cursor: pointer;
  }}
  .bookmark-strip img {{
    width: 36px; height: 48px; border-radius: 6px; object-fit: cover; flex-shrink: 0;
    box-shadow: 0 4px 10px rgba(0,0,0,0.3);
  }}
  .bm-info {{ flex: 1; min-width: 0; }}
  .bm-top {{ font-size: 13px; font-weight: 700; display: flex; align-items: center; gap: 6px; }}
  .bm-top span {{ font-size: 10px; font-weight: 600; opacity: 0.65; }}
  .bm-chap {{ font-size: 11.5px; color: var(--phone-muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin: 2px 0 6px; }}
  .bm-bar {{ height: 3px; border-radius: 999px; background: var(--phone-border); overflow: hidden; }}
  .bm-bar > div {{ height: 100%; width: 34%; border-radius: 999px; background: #d4af6a; }}
  .bm-btn {{
    padding: 6px 12px; border-radius: 999px; font-size: 12px; font-weight: 700;
    background: rgba(212,175,106,0.2); color: #e8c78e; border: 1px solid rgba(212,175,106,0.35);
    flex-shrink: 0;
  }}
  body.light .bm-btn {{ background: #1c1917; color: #f6f4ef; border-color: #1c1917; }}

  /* Editorial Sections */
  .sections-wrap {{ padding: 4px 0 12px; }}
  .section {{ margin-top: 22px; }}
  .sec-head {{
    display: flex; align-items: baseline; justify-content: space-between;
    padding: 0 18px 10px;
  }}
  .sec-title {{ font-size: 17px; font-weight: 700; display: flex; align-items: baseline; gap: 8px; }}
  .sec-title small {{ font-size: 11.5px; font-weight: 400; color: var(--phone-muted); }}
  .sec-more {{ font-size: 12px; color: var(--phone-muted); }}

  .h-scroll {{
    display: flex; gap: 13px; overflow-x: auto; padding: 0 18px 6px;
    scrollbar-width: none; scroll-snap-type: x proximity;
  }}
  .h-scroll::-webkit-scrollbar {{ display: none; }}

  /* Ranked & Poster Cards */
  .v-card {{ width: 110px; flex-shrink: 0; cursor: pointer; scroll-snap-align: start; position: relative; }}
  .v-poster {{
    position: relative; width: 110px; height: 147px; border-radius: 11px; overflow: hidden;
    box-shadow: 0 8px 18px rgba(0,0,0,0.26); border: 1px solid var(--phone-border);
  }}
  .v-poster img {{ width: 100%; height: 100%; object-fit: cover; display: block; }}
  .serif-rank {{
    position: absolute; left: 6px; top: 4px;
    font-family: var(--serif); font-size: 18px; font-weight: 700; line-height: 1;
    color: #f6d38b; text-shadow: 0 2px 8px rgba(0,0,0,0.85);
  }}
  .pd-pill {{
    position: absolute; right: 5px; bottom: 5px; font-size: 9px; font-weight: 700;
    padding: 2px 5px; border-radius: 5px; background: rgba(34,197,94,0.92); color: #052e16;
  }}
  .v-title {{ font-size: 13px; font-weight: 600; margin: 7px 0 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
  .v-sub {{ font-size: 11px; color: var(--phone-muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}

  /* Series Universe Cards */
  .series-card {{
    width: 266px; flex-shrink: 0; border-radius: 16px; padding: 14px;
    border: 1px solid var(--phone-border); cursor: pointer; scroll-snap-align: start;
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    color: #fff;
  }}
  .series-info {{ min-width: 0; }}
  .series-name {{ font-family: var(--serif); font-size: 16px; font-weight: 700; margin-bottom: 4px; }}
  .series-desc {{ font-size: 11px; color: rgba(255,255,255,0.75); line-height: 1.45; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }}
  .series-stack {{ display: flex; flex-shrink: 0; }}
  .series-stack img {{
    width: 52px; height: 70px; border-radius: 7px; object-fit: cover;
    box-shadow: 0 6px 14px rgba(0,0,0,0.45); border: 1px solid rgba(255,255,255,0.22);
    margin-left: -18px;
  }}
  .series-stack img:first-child {{ margin-left: 0; z-index: 3; }}
  .series-stack img:nth-child(2) {{ z-index: 2; transform: translateY(3px); }}
  .series-stack img:nth-child(3) {{ z-index: 1; transform: translateY(6px); }}

  /* Floating Bottom Bar */
  .tabbar {{
    position: absolute; left: 18px; right: 18px; bottom: 16px; z-index: 30;
    height: 56px; border-radius: 28px;
    background: var(--tab-bg); backdrop-filter: blur(24px);
    border: 1px solid var(--phone-border);
    box-shadow: 0 10px 28px rgba(0,0,0,0.26);
    display: flex; align-items: center; justify-content: space-around;
    font-size: 11px; font-weight: 600;
  }}
  .tab-item {{ display: flex; flex-direction: column; align-items: center; gap: 2px; color: var(--phone-muted); cursor: pointer; }}
  .tab-item.active {{ color: var(--phone-text); }}

  /* Book Editorial Detail Sheet */
  .detail-sheet {{
    position: absolute; inset: 0; z-index: 45; display: none;
    overflow-y: auto; scrollbar-width: none; color: #fff;
  }}
  .detail-sheet::-webkit-scrollbar {{ display: none; }}
  .detail-bar {{
    position: sticky; top: 0; z-index: 6;
    display: flex; justify-content: space-between; padding: 54px 16px 10px;
  }}
  .detail-hero {{ display: flex; gap: 16px; padding: 4px 20px 18px; align-items: flex-end; }}
  .detail-cover {{
    width: 124px; height: 166px; border-radius: 13px; object-fit: cover; flex-shrink: 0;
    box-shadow: 0 16px 34px rgba(0,0,0,0.5); border: 1px solid rgba(255,255,255,0.2);
  }}
  .detail-title {{ font-family: var(--serif); font-size: 24px; font-weight: 700; margin: 0 0 6px; }}
  .detail-meta {{ font-size: 12px; color: rgba(255,255,255,0.78); line-height: 1.6; }}
  .detail-quote-card {{
    margin: 0 20px 16px; padding: 12px 14px; border-radius: 14px;
    background: rgba(255,255,255,0.08); border-left: 3px solid #e8c78e;
    font-family: var(--serif); font-size: 13.5px; line-height: 1.55; color: rgba(255,255,255,0.92);
  }}
  .source-match-box {{
    margin: 0 20px 16px; padding: 12px 14px; border-radius: 16px;
    background: rgba(0,0,0,0.3); border: 1px solid rgba(255,255,255,0.14);
  }}
  .source-row {{ display: flex; align-items: center; justify-content: space-between; gap: 10px; }}
  .read-cta {{
    padding: 10px 18px; border-radius: 12px; border: none; font-weight: 700; font-size: 13px;
    cursor: pointer; flex-shrink: 0;
  }}
  .detail-body {{ padding: 0 20px 36px; }}
  .tags {{ display: flex; flex-wrap: wrap; gap: 7px; margin: 12px 0; }}
  .tag {{ font-size: 11.5px; padding: 4px 10px; border-radius: 999px; background: rgba(255,255,255,0.10); }}
</style>
</head>
<body>
  <div class="stage-bar">
    <div class="stage-title">书境 · 原创小说海报墙原型 <span class="badge">顶部 Peek 横滑书墙 + 一秒续读条</span></div>
    <div class="stage-controls">
      <input id="scrapeInput" type="text" placeholder="测试刮削：[精校全本]诡秘之主-爱潜水的乌贼.txt" />
      <button onclick="toggleTheme()">切换纸感浅/暗黑</button>
    </div>
  </div>
  <div id="scrapeBanner" class="scrape-banner"></div>

  <div class="phone">
    <div class="dynamic-island"></div>
    <div class="status-bar"><span>13:28</span><span>5G 100%</span></div>

    <div class="scroll-view">
      <div class="top-stage" id="topStage">
        <div class="top-header">
          <div class="top-brand">书境 <small>发现好书</small></div>
          <div class="top-btns">
            <button class="icon-pill" title="切换纸感浅色/暗黑" onclick="toggleTheme()">◐</button>
            <button class="icon-pill" title="添加书库/书源" onclick="alert('内容源管理：Reader 服务端 / Kavita / OPDS / WebDAV / 本地文件')">+</button>
          </div>
        </div>

        <div class="peek-wrap">
          <button class="peek-nav prev" onclick="stepHero(-1)">‹</button>
          <button class="peek-nav next" onclick="stepHero(1)">›</button>
          <div class="peek-track" id="peekTrack"></div>
        </div>

        <div class="spotlight-caption" id="spotCaption"></div>
        <div class="spot-dots" id="spotDots"></div>
      </div>

      <!-- Novel-specific: 1-tap Continue Reading Bookmark Pill -->
      <div class="bookmark-strip" onclick="openBook('cn_guimi_zhizhu')">
        <img id="bmCover" src="./covers/cn_guimi_zhizhu.webp" alt="继续阅读" />
        <div class="bm-info">
          <div class="bm-top">诡秘之主 <span>Reader 服务端 · 同步于刚刚</span></div>
          <div class="bm-chap">第 213 章 · 灰雾之上的塔罗会 · 已读 34%</div>
          <div class="bm-bar"><div></div></div>
        </div>
        <div class="bm-btn">续读</div>
      </div>

      <div class="sections-wrap" id="sectionsWrap"></div>
    </div>

    <div class="tabbar">
      <div class="tab-item active"><span>✦</span>发现</div>
      <div class="tab-item" onclick="alert('书架：分组书架 + 连载追更提醒')"><span style="font-size:15px">▤</span>书架</div>
      <div class="tab-item" onclick="alert('书库：连接 Reader 服务端 / Kavita / WebDAV / 本地')"><span style="font-size:15px">☁</span>书库</div>
      <div class="tab-item" onclick="alert('阅读统计：阅读时长、热力图、完结书单')"><span style="font-size:15px">◔</span>阅历</div>
    </div>

    <div class="detail-sheet" id="detailSheet"></div>
  </div>

<script>
const DATA = {embedded};
const booksById = DATA.books;
const heroItems = DATA.home.hero;
let currentHero = 0;

function normalizeTitle(str) {{
  return str.trim().toLowerCase()
    .replace(/\\.(txt|epub|azw3|mobi|pdf|cbz)$/i, '')
    .replace(/[\\[\\(（【].*?[\\]\\)）】]/g, ' ')
    .replace(/[《》]/g, ' ')
    .replace(/(精校版?|全本|完结|未删减|无错|校对版?|典藏版?|珍藏版?|完整版?|番外|合集)/g, '')
    .replace(/[\\s\\-_·•:：,，.。!！?？~～'"`]+/g, '');
}}

function coverPath(url) {{
  return url.startsWith('http') ? url : url.replace(/^\\.\\//, '');
}}

function statusLabel(st) {{
  return ({{ completed: '已完结', ongoing: '连载中', hiatus: '暂缓' }})[st] || '';
}}

function updateHeroActive(idx) {{
  currentHero = idx;
  const h = heroItems[idx];
  const stage = document.getElementById('topStage');
  stage.style.background = `radial-gradient(circle at 50% 24%, ${{h.dominantColor}} 0%, #141720 68%, var(--phone-bg) 100%)`;

  document.querySelectorAll('.peek-item').forEach((el, i) => el.classList.toggle('active', i === idx));
  document.querySelectorAll('.spot-dot').forEach((el, i) => el.classList.toggle('active', i === idx));

  const wc = Math.round((h.wordCount || 0) / 10000);
  document.getElementById('spotCaption').innerHTML = `
    <p class="spot-quote">“${{h.tagline}}”</p>
    <div class="spot-meta">
      <strong style="color:#fff">${{h.title}}</strong>
      <span>${{h.author}}</span>
      <span>·</span>
      <span>${{wc}}万字</span>
      <span>·</span>
      <span style="color:${{h.accentColor}}">★ ${{h.rating}}</span>
    </div>
  `;
}}

function renderHero() {{
  const track = document.getElementById('peekTrack');
  const dots = document.getElementById('spotDots');

  track.innerHTML = heroItems.map((h, i) => `
    <div class="peek-item ${{i === 0 ? 'active' : ''}}" onclick="handlePeekClick(${{i}}, '${{h.bookId}}')">
      <div class="peek-cover">
        <img src="${{coverPath(h.coverUrl)}}" alt="${{h.title}}" />
        <div class="peek-badge" style="color:${{h.accentColor}}">${{h.badge}}</div>
      </div>
    </div>
  `).join('');

  dots.innerHTML = heroItems.map((_, i) =>
    `<button class="spot-dot ${{i === 0 ? 'active' : ''}}" onclick="goHero(${{i}})"></button>`
  ).join('');

  track.addEventListener('scroll', () => {{
    const stride = 236 + 16;
    const idx = Math.max(0, Math.min(heroItems.length - 1, Math.round(track.scrollLeft / stride)));
    if (idx !== currentHero) updateHeroActive(idx);
  }}, {{ passive: true }});

  updateHeroActive(0);
}}

function handlePeekClick(idx, bookId) {{
  if (idx !== currentHero) {{
    goHero(idx);
  }} else {{
    openBook(bookId);
  }}
}}

function goHero(idx) {{
  const track = document.getElementById('peekTrack');
  const target = (idx + heroItems.length) % heroItems.length;
  track.scrollTo({{ left: target * (236 + 16), behavior: 'smooth' }});
  updateHeroActive(target);
}}

function stepHero(delta) {{ goHero(currentHero + delta); }}

function renderSections() {{
  const wrap = document.getElementById('sectionsWrap');
  wrap.innerHTML = DATA.home.sections.map((sec) => {{
    if (sec.layout === 'collection_row') {{
      return `
        <div class="section">
          <div class="sec-head">
            <div class="sec-title">${{sec.title}} <small>${{sec.subtitle || ''}}</small></div>
            <div class="sec-more">全部 ›</div>
          </div>
          <div class="h-scroll">
            ${{sec.items.map((s) => {{
              const first = booksById[s.bookIds[0]];
              return `
                <div class="series-card" style="background: linear-gradient(135deg, ${{first.dominantColor}}, #13161f);" onclick="openBook('${{s.bookIds[0]}}')">
                  <div class="series-info">
                    <div class="series-name">${{s.name}}</div>
                    <div class="series-desc">${{s.description}}</div>
                  </div>
                  <div class="series-stack">
                    ${{s.bookIds.slice(0,3).map(bid => `<img src="${{coverPath(booksById[bid].coverUrl)}}" />`).join('')}}
                  </div>
                </div>`;
            }}).join('')}}
          </div>
        </div>`;
    }}
    return `
      <div class="section">
        <div class="sec-head">
          <div class="sec-title">${{sec.title}} <small>${{sec.subtitle || ''}}</small></div>
          <div class="sec-more">全部 ›</div>
        </div>
        <div class="h-scroll">
          ${{sec.items.map((item, i) => `
            <div class="v-card" onclick="openBook('${{item.id}}')">
              <div class="v-poster">
                <img src="${{coverPath(item.coverUrl)}}" alt="${{item.title}}" />
                ${{sec.layout === 'ranked_row' ? `<div class="serif-rank">${{String(i + 1).padStart(2, '0')}}</div>` : ''}}
                ${{item.licenseType === 'public_domain' ? `<div class="pd-pill">公版直读</div>` : ''}}
              </div>
              <div class="v-title">${{item.title}}</div>
              <div class="v-sub">${{item.author}} · ★${{item.rating}}</div>
            </div>
          `).join('')}}
        </div>
      </div>`;
  }}).join('');
}}

function openBook(id) {{
  const b = booksById[id];
  if (!b) return;
  const sheet = document.getElementById('detailSheet');
  const wc = Math.round((b.wordCount || 0) / 10000);
  const isPD = b.licenseType === 'public_domain';
  sheet.style.background = `linear-gradient(175deg, ${{b.dominantColor}} 0%, #0e1017 65%)`;
  sheet.innerHTML = `
    <div class="detail-bar">
      <button class="icon-pill" onclick="closeDetail()">‹</button>
      <button class="icon-pill" onclick="alert('已收藏到书架')">♡</button>
    </div>
    <div class="detail-hero">
      <img class="detail-cover" src="${{coverPath(b.coverUrl)}}" alt="${{b.title}}" />
      <div>
        <h2 class="detail-title">${{b.title}}</h2>
        <div class="detail-meta">
          ${{b.author}} 著<br/>
          ${{b.categories.join(' · ')}} · ${{statusLabel(b.status)}}<br/>
          ${{wc}}万字 · ★ ${{b.rating}}
        </div>
      </div>
    </div>
    ${{b.tagline ? `<div class="detail-quote-card" style="border-left-color:${{b.accentColor}}">“${{b.tagline}}”</div>` : ''}}
    <div class="source-match-box">
      <div class="source-row">
        <div>
          <div style="font-size:11px;color:${{b.accentColor}};font-weight:700;margin-bottom:2px;">
            ${{isPD ? '● 已就绪 · 内置公版书库' : '○ 内容源聚合匹配'}}
          </div>
          <div style="font-size:12.5px;opacity:0.85;">
            ${{isPD ? '无需配置书源，点击即可体验排版阅读' : '将按书名与作者检索 Reader / Kavita / WebDAV'}}
          </div>
        </div>
        <button class="read-cta" style="background:${{b.accentColor}};color:#111;" onclick="alert('匹配内容源：书名=《${{b.title}}》 作者=${{b.author}}')">
          ${{isPD ? '开始阅读' : '匹配开读'}}
        </button>
      </div>
    </div>
    <div class="detail-body">
      <div style="font-size:14px;font-weight:700;margin-bottom:6px;">内容简介</div>
      <p style="font-size:13.5px;line-height:1.72;color:rgba(255,255,255,0.84);margin:0;">${{b.summary}}</p>
      <div class="tags">${{(b.tags || []).map(t => `<span class="tag"># ${{t}}</span>`).join('')}}</div>
      <div style="font-size:11.5px;opacity:0.55;margin-top:14px;">
        元数据主色：${{b.dominantColor}} · 点缀色：${{b.accentColor}} · 别名：${{(b.aliases || []).join(' / ') || '无'}}
      </div>
    </div>
  `;
  sheet.style.display = 'block';
  sheet.scrollTop = 0;
}}

function closeDetail() {{ document.getElementById('detailSheet').style.display = 'none'; }}
function toggleTheme() {{ document.body.classList.toggle('light'); }}

document.getElementById('scrapeInput').addEventListener('input', (e) => {{
  const norm = normalizeTitle(e.target.value);
  const banner = document.getElementById('scrapeBanner');
  if (!norm) {{ banner.style.display = 'none'; return; }}
  const hit = DATA.catalog.find(item => item.searchKeys.some(k => norm.includes(k) || k.includes(norm)));
  banner.style.display = 'block';
  if (hit) {{
    banner.innerHTML = `
      <div class="scrape-hit" onclick="openBook('${{hit.id}}')">
        <img src="${{coverPath(hit.coverUrl)}}" />
        <div>
          <div style="font-size:11px;color:#86efac;">本地刮削命中（清洗后：${{norm}}）</div>
          <div style="font-weight:700;font-size:14px;">《${{hit.title}}》 · ${{hit.author}}</div>
        </div>
      </div>`;
  }} else {{
    banner.innerHTML = `<div class="scrape-hit" style="background:rgba(255,255,255,0.08);border-color:rgba(255,255,255,0.18);cursor:default;"><div style="font-size:12px;opacity:.8;">索引未命中（${{norm}}）→ 自动生成精装排版封面</div></div>`;
  }}
}});

renderHero();
renderSections();
</script>
</body>
</html>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Novel Metadata CDN artifacts.")
    parser.add_argument(
        "--cdn-base",
        default=".",
        help="Public CDN base URL prefix (e.g. https://cdn.example.com). Default '.' for relative paths.",
    )
    args = parser.parse_args()
    cdn_base = args.cdn_base.rstrip("/")

    books = json.loads((DATA_DIR / "books.json").read_text(encoding="utf-8"))
    synced_path = DATA_DIR / "synced_books.json"
    if synced_path.exists():
        synced_books = json.loads(synced_path.read_text(encoding="utf-8"))
        existing_ids = {b["id"] for b in books}
        for sb in synced_books:
            if sb.get("id") and sb["id"] not in existing_ids:
                books.append(sb)
                existing_ids.add(sb["id"])
    series_list = json.loads((DATA_DIR / "series.json").read_text(encoding="utf-8"))
    sections_cfg = json.loads((DATA_DIR / "sections.json").read_text(encoding="utf-8"))
    cover_urls_path = DATA_DIR / "cover_urls.json"
    remote_cover_map: Dict[str, Any] = {}
    if cover_urls_path.exists():
        try:
            remote_cover_map = json.loads(cover_urls_path.read_text(encoding="utf-8"))
        except Exception:
            remote_cover_map = {}

    live_charts_path = DATA_DIR / "live_charts.json"
    live_boards: Dict[str, List[Dict[str, Any]]] = {}
    if live_charts_path.exists():
        try:
            live_boards = json.loads(live_charts_path.read_text(encoding="utf-8")).get("boards") or {}
        except Exception:
            live_boards = {}

    validate_data(books, series_list, sections_cfg)

    COVERS_OUT_DIR.mkdir(parents=True, exist_ok=True)
    BOOKS_OUT_DIR.mkdir(parents=True, exist_ok=True)

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Build enriched book records + covers (incremental cover cache + multi-core parallel render)
    cover_cache_file = DIST_DIR / ".cover_cache.json"
    prev_cover_cache: Dict[str, Any] = {}
    if cover_cache_file.exists():
        try:
            prev_cover_cache = json.loads(cover_cache_file.read_text(encoding="utf-8"))
        except Exception:
            prev_cover_cache = {}

    def cover_signature(b: Dict[str, Any]) -> str:
        raw_path = find_raw_cover(b["id"])
        raw_sig = f"raw:{raw_path.name}:{int(raw_path.stat().st_mtime)}:{raw_path.stat().st_size}" if raw_path else "gen"
        style = b.get("coverStyle") or {}
        payload = f"{b['id']}|{b['title']}|{b['author']}|{style.get('palette')}|{style.get('motif')}|{raw_sig}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    to_render: List[Dict[str, Any]] = []
    cached_results: Dict[str, Tuple[Path, Dict[str, Any], str]] = {}
    sigs: Dict[str, str] = {}

    for b in books:
        bid = b["id"]
        sig = cover_signature(b)
        sigs[bid] = sig
        out_path = COVERS_OUT_DIR / f"{bid}.webp"
        hit = prev_cover_cache.get(bid)
        if hit and hit.get("sig") == sig and out_path.exists():
            cached_results[bid] = (out_path, hit["colors"], hit["src_kind"])
        else:
            to_render.append(b)

    rendered_map: Dict[str, Tuple[Path, Dict[str, Any], str]] = {}
    if to_render:
        with ProcessPoolExecutor() as pool:
            rendered_list = list(pool.map(process_cover, to_render))
        for b, res in zip(to_render, rendered_list):
            rendered_map[b["id"]] = res

    new_cover_cache: Dict[str, Any] = {}
    enriched_books: Dict[str, Dict[str, Any]] = {}
    raw_count = 0
    remote_url_count = 0
    gen_count = 0

    for b in books:
        bid = b["id"]
        cover_file, colors, src_kind = cached_results.get(bid) or rendered_map[bid]
        new_cover_cache[bid] = {"sig": sigs[bid], "colors": colors, "src_kind": src_kind}

        rel_cover = f"covers/{cover_file.name}"
        remote_rec = remote_cover_map.get(bid)
        remote_url = remote_rec.get("url", "").strip() if isinstance(remote_rec, dict) else ""

        if src_kind == "raw":
            raw_count += 1
            cover_url = f"{cdn_base}/{rel_cover}" if cdn_base != "." else f"./{rel_cover}"
            effective_cover_source = "raw"
        elif remote_url.startswith(("http://", "https://")):
            remote_url_count += 1
            cover_url = remote_url
            effective_cover_source = f"remote:{remote_rec.get('source', 'web')}"
        else:
            gen_count += 1
            cover_url = f"{cdn_base}/{rel_cover}" if cdn_base != "." else f"./{rel_cover}"
            effective_cover_source = src_kind

        record = {
            "id": b["id"],
            "title": b["title"],
            "aliases": b.get("aliases", []),
            "author": b["author"],
            "language": b.get("language", "zh-Hans"),
            "licenseType": b["licenseType"],
            "status": b["status"],
            "wordCount": b.get("wordCount", 0),
            "year": b.get("year"),
            "categories": b["categories"],
            "tags": b.get("tags", []),
            "rating": b.get("rating"),
            "popularity": b.get("popularity", 0),
            "chartSignals": b.get("chartSignals", {}),
            "tagline": b.get("tagline", ""),
            "summary": b["summary"],
            "seriesId": b.get("seriesId"),
            "seriesOrder": b.get("seriesOrder"),
            "publicDomainUrl": b.get("publicDomainUrl"),
            "externalIds": b.get("externalIds", {}),
            "coverUrl": cover_url,
            "dominantColor": colors["dominantColor"],
            "accentColor": colors["accentColor"],
            "isDarkCover": colors["isDark"],
            "coverSource": effective_cover_source,
        }
        enriched_books[b["id"]] = record

    # Resolve series members in order
    series_by_id: Dict[str, Dict[str, Any]] = {}
    for s in series_list:
        members = sorted(
            [b for b in enriched_books.values() if b["seriesId"] == s["id"]],
            key=lambda x: (x["seriesOrder"] or 999, x["year"] or 9999),
        )
        series_by_id[s["id"]] = {
            "id": s["id"],
            "name": s["name"],
            "description": s["description"],
            "author": s.get("author", ""),
            "bookIds": [m["id"] for m in members],
        }

    # Build home.json (DYNAMIC DAILY ROTATION + LIVE WEREAD CHARTS + DOMESTIC/OVERSEAS/NOBEL)
    def card_summary(b: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": b["id"],
            "title": b["title"],
            "author": b["author"],
            "categories": b["categories"],
            "status": b["status"],
            "rating": b["rating"],
            "licenseType": b["licenseType"],
            "coverUrl": b["coverUrl"],
            "dominantColor": b["dominantColor"],
            "accentColor": b["accentColor"],
        }

    # Canonical Genre Definitions (14 Full Categories — every category gets standalone Top-25 Heat + Top-25 Rating!)
    CATEGORY_META = [
        ("cn_publish", "国内出版", "华语文学巅峰、茅盾文学奖与非虚构精选", "book.fill", "#E6C17A", {"国内出版"}),
        ("intl_publish", "海外出版", "哈利·波特、冰与火之歌与全球畅销名著", "globe.americas.fill", "#60A5FA", {"海外出版", "海外文学"}),
        ("nobel", "诺贝尔文学奖", "马尔克斯、莫言、石黑一雄、韩江等诺奖殿堂", "laurel.leading", "#F6C860", {"诺贝尔文学奖"}),
        ("xuanhuan", "玄幻", "异界大陆、热血升级与史诗洪荒", "flame.fill", "#F59E0B", {"玄幻", "东方玄幻"}),
        ("xianxia", "仙侠", "修真问道、凡人流与古典剑意", "sparkles", "#34D399", {"仙侠", "修真"}),
        ("qihuan", "奇幻", "蒸汽朋克、西方魔幻与异世群像", "moon.stars.fill", "#A78BFA", {"奇幻", "西方奇幻"}),
        ("dushi", "都市", "现代异能、现实职场与都市百态", "building.2.fill", "#38BDF8", {"都市", "都市异能", "轻喜剧"}),
        ("lishi", "历史", "架空权谋、江湖庙堂与大历史通识", "scroll.fill", "#EAB308", {"历史", "权谋", "武侠", "军事"}),
        ("kehuan", "科幻", "硬核星际、赛博未来与高维脑洞", "atom", "#2DD4BF", {"科幻"}),
        ("xuanyi", "悬疑", "本格推理、无限流与高能智斗", "eye.fill", "#F87171", {"悬疑", "脑洞", "志怪"}),
        ("youxi", "游戏", "电竞群像、虚拟实境与数据流", "gamecontroller.fill", "#818CF8", {"游戏", "电竞"}),
        ("qingxiaoshuo", "轻小说", "异世界转生、成长羁绊与二次元", "wand.and.stars", "#F472B6", {"轻小说"}),
        ("yanqing", "言情", "古言宅斗、甜宠奇谭与细腻世情", "heart.fill", "#FB7185", {"言情", "古言", "现言"}),
        ("public_domain", "公版名著", "零版权壁垒，开箱即读经典名著", "book.closed.fill", "#4ADE80", {"公版名著", "古典文学"}),
    ]

    all_books_list = list(enriched_books.values())
    books_by_category: Dict[str, List[Dict[str, Any]]] = {}
    for slug, _, _, _, _, match_set in CATEGORY_META:
        books_by_category[slug] = [
            b for b in all_books_list
            if (set(b["categories"]) & match_set) or (slug == "public_domain" and b["licenseType"] == "public_domain")
        ]

    # Deterministic daily rotation based on Beijing Date (UTC+8) so Home refreshes EVERY DAY!
    cst_today = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y%m%d")
    day_int = int(cst_today)

    def daily_pick(pool: List[Dict[str, Any]], count: int, salt: int, pinned: int = 2, prefer_rating: bool = False) -> List[Dict[str, Any]]:
        if not pool:
            return []
        if prefer_rating:
            ordered = sorted(pool, key=lambda b: (-(b.get("rating") or 0), -(b.get("popularity") or 0), b["id"]))
        else:
            ordered = sorted(pool, key=lambda b: (-(b.get("popularity") or 0), -(b.get("rating") or 0), b["id"]))
        if len(ordered) <= count:
            return ordered
        head = ordered[:pinned]
        rest = ordered[pinned:]
        rng = random.Random(day_int * 31 + salt)
        # Rotate & lightly shuffle the top 36 candidates so high-quality titles rotate daily
        window = rest[: max(count * 3, 30)]
        rng.shuffle(window)
        return (head + window)[:count]

    def resolve_live_board_books(slugs: List[str], limit: int = 12) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen_ids = set()
        lists = [live_boards.get(s) or [] for s in slugs]
        max_len = max((len(x) for x in lists), default=0)
        for i in range(max_len):
            for lst in lists:
                if i < len(lst):
                    bid = lst[i].get("bookId")
                    if bid and bid in enriched_books and bid not in seen_ids:
                        seen_ids.add(bid)
                        out.append(enriched_books[bid])
                        if len(out) >= limit:
                            return out
        return out

    def make_hero_entry(b: Dict[str, Any], badge: str) -> Dict[str, Any]:
        return {
            "bookId": b["id"],
            "badge": badge,
            "title": b["title"],
            "tagline": b["tagline"] or (b["summary"][:34] + "…"),
            "summary": b["summary"],
            "author": b["author"],
            "categories": b["categories"],
            "status": b["status"],
            "year": b["year"],
            "wordCount": b["wordCount"],
            "rating": b["rating"],
            "coverUrl": b["coverUrl"],
            "dominantColor": b["dominantColor"],
            "accentColor": b["accentColor"],
        }

    # Build 8-Book Daily Dynamic Hero Carousel (Live WeRead Rising + Acclaim + Overseas + Domestic + Nobel + WebNovels)
    hero_items: List[Dict[str, Any]] = []
    hero_used_ids = set()

    def add_hero_from(candidates: List[Dict[str, Any]], badge: str, max_add: int = 1) -> None:
        added = 0
        for b in candidates:
            if b["id"] not in hero_used_ids and b["coverUrl"].startswith("http"):
                hero_used_ids.add(b["id"])
                hero_items.append(make_hero_entry(b, badge))
                added += 1
                if added >= max_add:
                    return

    add_hero_from(resolve_live_board_books(["rising", "hot_search"], limit=10), "微信读书飙升", 1)
    add_hero_from(daily_pick(books_by_category["intl_publish"], 10, salt=101, pinned=0), "海外出版巨著", 1)
    add_hero_from(resolve_live_board_books(["newrating_publish", "newrating_potential_publish"], limit=10), "神作口碑榜", 1)
    add_hero_from(daily_pick(books_by_category["cn_publish"], 10, salt=102, pinned=0), "国内出版巅峰", 1)
    add_hero_from(daily_pick(books_by_category["nobel"], 10, salt=103, pinned=0), "诺贝尔文学奖", 1)
    add_hero_from(resolve_live_board_books(["general_novel_rising"], limit=10), "热读小说榜", 1)
    webnovel_hero_pool = [enriched_books[h["bookId"]] for h in sections_cfg.get("hero", []) if h["bookId"] in enriched_books]
    add_hero_from(daily_pick(webnovel_hero_pool, 6, salt=104, pinned=0), "殿堂精选", 2)

    # Fallback if fewer than 6
    for h in sections_cfg.get("hero", []):
        if len(hero_items) >= 8:
            break
        b = enriched_books[h["bookId"]]
        if b["id"] not in hero_used_ids:
            hero_used_ids.add(b["id"])
            hero_items.append(make_hero_entry(b, h["badge"]))

    # Build 12 Rich Editorial Home Sections (WeRead Homepage Breadth: 120+ curated & live books!)
    weread_rising_books = resolve_live_board_books(["rising", "hot_search"], limit=12)
    weread_acclaim_books = resolve_live_board_books(["newrating_publish", "newrating_potential_publish"], limit=12)
    weread_novel_books = resolve_live_board_books(["general_novel_rising", "all"], limit=12)
    if len(weread_novel_books) < 12:
        for b in daily_pick(books_by_category["xuanhuan"] + books_by_category["qihuan"], 12, salt=201, pinned=2):
            if b["id"] not in {x["id"] for x in weread_novel_books}:
                weread_novel_books.append(b)
                if len(weread_novel_books) >= 12:
                    break

    home_sections: List[Dict[str, Any]] = []

    if weread_rising_books:
        home_sections.append(
            {
                "id": "weread_rising",
                "title": "微信读书 · 飙升热榜",
                "subtitle": "每日同步全网飙升与热搜风向",
                "layout": "ranked_row",
                "items": [card_summary(b) for b in weread_rising_books],
            }
        )

    if weread_acclaim_books:
        home_sections.append(
            {
                "id": "weread_acclaim",
                "title": "微信读书 · 神作口碑榜",
                "subtitle": "高好评率神作与潜力口碑佳作",
                "layout": "ranked_row",
                "items": [card_summary(b) for b in weread_acclaim_books],
            }
        )

    home_sections.extend(
        [
            {
                "id": "cn_publish_hall",
                "title": "国内出版 · 华语文学巅峰",
                "subtitle": "余华、路遥、史铁生、马伯庸、李娟等高分口碑经典",
                "layout": "poster_row",
                "items": [card_summary(b) for b in daily_pick(books_by_category["cn_publish"], 14, salt=301, pinned=4, prefer_rating=True)],
            },
            {
                "id": "intl_publish_hall",
                "title": "海外出版 · 全球畅销巨著",
                "subtitle": "哈利·波特、冰与火之歌、血与火、魔戒、沙丘与世界名著",
                "layout": "poster_row",
                "items": [
                    card_summary(b)
                    for b in (
                        [enriched_books[k] for k in ("intl_harry_potter_full", "intl_asoiaf", "intl_fire_and_blood", "intl_lotr") if k in enriched_books]
                        + [
                            x for x in daily_pick(books_by_category["intl_publish"], 16, salt=302, pinned=0, prefer_rating=True)
                            if x["id"] not in {"intl_harry_potter_full", "intl_asoiaf", "intl_fire_and_blood", "intl_lotr"}
                        ]
                    )[:14]
                ],
            },
            {
                "id": "nobel_hall",
                "title": "诺贝尔文学奖殿堂",
                "subtitle": "马尔克斯、莫言、海明威、石黑一雄、加缪与韩江代表作",
                "layout": "poster_row",
                "items": [card_summary(b) for b in daily_pick(books_by_category["nobel"], 14, salt=303, pinned=3, prefer_rating=True)],
            },
            {
                "id": "series_collections",
                "title": "系列宇宙与多部曲合集",
                "subtitle": "像追剧一样按顺序重温宏大世界观",
                "layout": "collection_row",
                "items": list(series_by_id.values()),
            },
            {
                "id": "hot_webnovels",
                "title": "中文热门网文 · 追更精选",
                "subtitle": "高人气连载与完结口碑网文",
                "layout": "ranked_row",
                "items": [card_summary(b) for b in weread_novel_books[:12]],
            },
            {
                "id": "fantasy_xianxia",
                "title": "玄幻与仙侠殿堂",
                "subtitle": "证道长生、凡人修仙与快意恩仇",
                "layout": "poster_row",
                "items": [
                    card_summary(b)
                    for b in daily_pick(
                        list({x["id"]: x for x in (books_by_category["xuanhuan"] + books_by_category["xianxia"])}.values()),
                        12,
                        salt=304,
                        pinned=2,
                    )
                ],
            },
            {
                "id": "mystery_scifi",
                "title": "悬疑推理与硬核科幻",
                "subtitle": "东野圭吾、无限流、克苏鲁与星辰大海",
                "layout": "poster_row",
                "items": [
                    card_summary(b)
                    for b in daily_pick(
                        list({x["id"]: x for x in (books_by_category["xuanyi"] + books_by_category["kehuan"])}.values()),
                        12,
                        salt=305,
                        pinned=2,
                    )
                ],
            },
            {
                "id": "history_urban",
                "title": "历史权谋与现实都市",
                "subtitle": "大历史切片、朝堂风云与人间烟火",
                "layout": "poster_row",
                "items": [
                    card_summary(b)
                    for b in daily_pick(
                        list({x["id"]: x for x in (books_by_category["lishi"] + books_by_category["dushi"])}.values()),
                        12,
                        salt=306,
                        pinned=2,
                    )
                ],
            },
            {
                "id": "acg_romance",
                "title": "轻小说、游戏与言情佳作",
                "subtitle": "电竞群像、异世界与细腻世情",
                "layout": "poster_row",
                "items": [
                    card_summary(b)
                    for b in daily_pick(
                        list({x["id"]: x for x in (books_by_category["qingxiaoshuo"] + books_by_category["youxi"] + books_by_category["yanqing"])}.values()),
                        12,
                        salt=307,
                        pinned=2,
                    )
                ],
            },
            {
                "id": "public_domain_direct",
                "title": "公版经典 · 开箱直读",
                "subtitle": "零版权壁垒，内置合法公版立即体验阅读排版",
                "layout": "poster_row",
                "items": [
                    card_summary(b)
                    for b in sorted(
                        [x for x in all_books_list if x["licenseType"] == "public_domain" or "公版名著" in x["categories"] or "古典文学" in x["categories"]],
                        key=lambda x: (0 if x["licenseType"] == "public_domain" else 1, -(x.get("popularity") or 0)),
                    )[:10]
                ],
            },
        ]
    )

    home_payload = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": now_iso,
        "cdnBaseUrl": cdn_base,
        "hero": hero_items,
        "sections": home_sections,
        "series": list(series_by_id.values()),
    }
    write_json(DIST_DIR / "home.json", home_payload)

    # Build per-book detail JSONs (with related recommendations)
    for b in all_books_list:
        b_tags = set(b["categories"]) | set(b["tags"])
        scored = []
        for other in all_books_list:
            if other["id"] == b["id"]:
                continue
            overlap = len(b_tags & (set(other["categories"]) | set(other["tags"])))
            if other["author"] == b["author"]:
                overlap += 2
            if overlap > 0:
                scored.append((overlap, other["popularity"], other))
        scored.sort(key=lambda x: (-x[0], -x[1]))
        detail = dict(b)
        detail["series"] = series_by_id.get(b["seriesId"]) if b["seriesId"] else None
        detail["related"] = [card_summary(x[2]) for x in scored[:6]]
        write_json(BOOKS_OUT_DIR / f"{b['id']}.json", detail)

    # Build lightweight catalog.json + catalog.json.gz for offline iOS scraping & search
    catalog_items = []
    for b in sorted(all_books_list, key=lambda x: -x["popularity"]):
        raw_keys = [b["title"]] + b["aliases"]
        norm_keys = []
        for k in raw_keys:
            nk = normalize_title(k)
            if nk and nk not in norm_keys:
                norm_keys.append(nk)
        catalog_items.append(
            {
                "id": b["id"],
                "title": b["title"],
                "author": b["author"],
                "searchKeys": norm_keys,
                "categories": b["categories"],
                "status": b["status"],
                "wordCount": b["wordCount"],
                "year": b["year"],
                "rating": b["rating"],
                "licenseType": b["licenseType"],
                "tagline": b["tagline"],
                "coverUrl": b["coverUrl"],
                "dominantColor": b["dominantColor"],
                "accentColor": b["accentColor"],
                "summary": b["summary"],
            }
        )

    catalog_path = DIST_DIR / "catalog.json"
    write_json(catalog_path, {"schemaVersion": SCHEMA_VERSION, "generatedAt": now_iso, "books": catalog_items}, minify=True)

    catalog_gz_path = DIST_DIR / "catalog.json.gz"
    with catalog_path.open("rb") as f_in, gzip.open(catalog_gz_path, "wb", compresslevel=9) as f_out:
        f_out.write(f_in.read())

    # Build Dual-Metric (Heat + Rating) x (Daily / Weekly / Monthly) Charts powered by LIVE WeRead Public Boards!
    def score_book_for_chart(b: Dict[str, Any], metric: str, period_key: str) -> Tuple[int, int, str, str]:
        sig = b.get("chartSignals") or {}
        pop = int(b.get("popularity") or 800)
        rating_val = float(b.get("rating") or 8.0)
        rating_int = int(round(rating_val * 100))
        ongoing_bonus = 26 if b["status"] == "ongoing" else 0
        recent_bonus = 20 if (b.get("year") or 0) >= 2020 else (10 if (b.get("year") or 0) >= 2015 else 0)
        classic_bonus = 22 if (b.get("wordCount") or 0) >= 4000000 or b["licenseType"] == "public_domain" else 0

        delta = sig.get("delta")
        if delta is None:
            if period_key == "daily":
                delta = 2 if b["status"] == "ongoing" else (1 if (b.get("year") or 0) >= 2021 else 0)
            elif period_key == "weekly":
                delta = 1 if rating_val >= 9.2 else 0
            else:
                delta = 0

        source_tag = sig.get("sourceTag") or ("公版书库" if b["licenseType"] == "public_domain" else "全网综合")

        if metric == "rating":
            # Rating / Acclaim Chart (口碑评分榜)
            if period_key == "daily":
                # Recent & ongoing high-acclaim surge (so daily rating highlights fresh modern gems)
                fresh_boost = 650 if (b.get("year") or 0) >= 2018 else (380 if (b.get("year") or 0) >= 2010 else 0)
                live_boost = 260 if b["status"] == "ongoing" else 0
                score = rating_int * 10 + fresh_boost + live_boost + (pop // 4)
            elif period_key == "weekly":
                # Balanced modern acclaim + classic quality
                modern_boost = 260 if (b.get("year") or 0) >= 2005 else 0
                score = rating_int * 10 + modern_boost + (pop // 3)
            else:
                # Monthly Hall-of-Fame pure rating primary, popularity tie-breaker
                score = rating_int * 12 + (pop // 6)
            praise_pct = min(99, max(82, int(round(rating_val * 10.1))))
            label = f"口碑 ★{rating_val:.1f} · {praise_pct}%好评"
            return score, int(delta), label, source_tag
        else:
            # Heat Chart (热度榜)
            rating_bonus = int(round((rating_val - 8.0) * 26))
            if period_key == "daily":
                score = int(sig.get("daily") or (pop + ongoing_bonus + recent_bonus))
            elif period_key == "weekly":
                score = int(sig.get("weekly") or (pop + rating_bonus // 2 + ongoing_bonus // 2 + recent_bonus // 2))
            else:
                score = int(sig.get("monthly") or (pop + rating_bonus + classic_bonus))
            heat_label = sig.get("heatLabel") or (
                f"{max(12, int(score * 0.082))}.{score % 9}万热度"
                if b["licenseType"] != "public_domain"
                else "公版热读"
            )
            return score, int(delta), heat_label, source_tag

    def rank_pool(pool_books: List[Dict[str, Any]], metric: str, period_key: str, limit: int = 25) -> List[Tuple[int, Dict[str, Any], int, str, str]]:
        scored = []
        for b in pool_books:
            score, delta, label, source_tag = score_book_for_chart(b, metric, period_key)
            scored.append((score, b, delta, label, source_tag))
        if metric == "rating":
            scored.sort(key=lambda x: (-x[0], -(x[1].get("rating") or 0), -(x[1].get("popularity") or 0), x[1]["id"]))
        else:
            scored.sort(key=lambda x: (-x[0], -(x[1].get("popularity") or 0), -(x[1].get("rating") or 0), x[1]["id"]))
        return scored[:limit]

    # Load real rank history snapshot (if generated by sync_charts.py) for authentic rank deltas
    rank_history_path = DATA_DIR / "rank_history.json"
    prev_rank_maps: Dict[str, Dict[str, int]] = {"daily": {}, "weekly": {}, "monthly": {}}
    if rank_history_path.exists():
        try:
            rh = json.loads(rank_history_path.read_text(encoding="utf-8"))
            prev_rank_maps = rh.get("previousRanks") or prev_rank_maps
        except Exception:
            pass

    # Map (metric, period) -> live WeRead board slugs for authentic daily/weekly/monthly charts!
    LIVE_BOARD_SOURCES = {
        ("heat", "daily"): ["rising", "general_novel_rising", "hot_search"],
        ("heat", "weekly"): ["hot_search", "newbook", "general_novel_rising"],
        ("heat", "monthly"): ["all", "100000", "rising"],
        ("rating", "daily"): ["newrating_potential_publish", "newrating_publish"],
        ("rating", "weekly"): ["newrating_publish", "newrating_potential_publish"],
        ("rating", "monthly"): ["newrating_publish", "all", "300000"],
    }

    def build_chart_board(metric: str, period_key: str, title: str, subtitle: str) -> Dict[str, Any]:
        prev_period_ranks = prev_rank_maps.get(period_key) or {}
        items: List[Dict[str, Any]] = []
        used_ids = set()

        # 1. Seed overall Top 25 directly from LIVE WeRead public boards first!
        source_slugs = LIVE_BOARD_SOURCES.get((metric, period_key), [])
        live_lists = [live_boards.get(s) or [] for s in source_slugs]
        max_len = max((len(x) for x in live_lists), default=0)
        for i in range(max_len):
            for lst in live_lists:
                if i < len(lst) and len(items) < 25:
                    ref = lst[i]
                    bid = ref.get("bookId")
                    if not bid or bid not in enriched_books or bid in used_ids:
                        continue
                    # For monthly acclaim, keep only >= 8.8 rated gems from live lists
                    b = enriched_books[bid]
                    if metric == "rating" and (b.get("rating") or 0) < 8.6:
                        continue
                    used_ids.add(bid)
                    rank_idx = len(items) + 1
                    resolved_delta = (prev_period_ranks[bid] - rank_idx) if bid in prev_period_ranks else (1 if rank_idx <= 10 else 0)
                    items.append(
                        {
                            "rank": rank_idx,
                            "rankDelta": resolved_delta,
                            "heatScore": max(100, 1200 - rank_idx * 18),
                            "heatLabel": ref.get("heatLabel") or (f"★{b.get('rating') or 8.8:.1f}" if metric == "rating" else f"微信读书 #{rank_idx}"),
                            "sourceTag": ref.get("sourceTag") or "微信读书",
                            "id": b["id"],
                            "title": b["title"],
                            "author": b["author"],
                            "categories": b["categories"],
                            "status": b["status"],
                            "wordCount": b["wordCount"],
                            "rating": b["rating"],
                            "licenseType": b["licenseType"],
                            "tagline": b["tagline"],
                            "coverUrl": b["coverUrl"],
                            "dominantColor": b["dominantColor"],
                            "accentColor": b["accentColor"],
                        }
                    )

        # 2. Pad to 25 using scored pool if any live endpoint was temporarily unavailable
        if len(items) < 25:
            top_all = rank_pool(all_books_list, metric, period_key, limit=40)
            for score, b, delta, label, source_tag in top_all:
                if b["id"] in used_ids:
                    continue
                used_ids.add(b["id"])
                rank_idx = len(items) + 1
                resolved_delta = (prev_period_ranks[b["id"]] - rank_idx) if b["id"] in prev_period_ranks else delta
                items.append(
                    {
                        "rank": rank_idx,
                        "rankDelta": resolved_delta,
                        "heatScore": score,
                        "heatLabel": label,
                        "sourceTag": source_tag,
                        "id": b["id"],
                        "title": b["title"],
                        "author": b["author"],
                        "categories": b["categories"],
                        "status": b["status"],
                        "wordCount": b["wordCount"],
                        "rating": b["rating"],
                        "licenseType": b["licenseType"],
                        "tagline": b["tagline"],
                        "coverUrl": b["coverUrl"],
                        "dominantColor": b["dominantColor"],
                        "accentColor": b["accentColor"],
                    }
                )
                if len(items) >= 25:
                    break

        category_rankings: Dict[str, List[Dict[str, Any]]] = {}
        for slug, _, _, _, _, _ in CATEGORY_META:
            cat_top = rank_pool(books_by_category[slug], metric, period_key, limit=25)
            category_rankings[slug] = [
                {
                    "rank": r_idx,
                    "rankDelta": delta,
                    "heatScore": score,
                    "heatLabel": label,
                    "sourceTag": source_tag,
                    "bookId": b["id"],
                }
                for r_idx, (score, b, delta, label, source_tag) in enumerate(cat_top, start=1)
            ]

        return {
            "metric": metric,
            "period": period_key,
            "title": title,
            "subtitle": subtitle,
            "updatedAt": now_iso,
            "items": items,
            "categoryRankings": category_rankings,
        }

    all_boards = [
        build_chart_board("heat", "daily", "微信读书 · 日度飙升榜", "实时同步微信读书飙升榜、小说飙升与热搜榜"),
        build_chart_board("heat", "weekly", "微信读书 · 周度热搜新书榜", "本周热搜飙升、新书首发与高热小说风向"),
        build_chart_board("heat", "monthly", "微信读书 · 月度畅销总榜", "全站长期霸榜总榜与精品畅销长青巨著"),
        build_chart_board("rating", "daily", "微信读书 · 神作潜力口碑榜", "近期热度飙升且好评率领先的新锐高赞佳作"),
        build_chart_board("rating", "weekly", "微信读书 · 神作口碑榜", "微信读书出版神作榜与高好评率必读经典"),
        build_chart_board("rating", "monthly", "殿堂神作 · 诺奖与高分总榜", "微信读书神作总榜、诺贝尔文学奖与国内外评分天花板"),
    ]

    charts_dir = DIST_DIR / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)
    for bd in all_boards:
        write_json(charts_dir / f"{bd['metric']}_{bd['period']}.json", bd, minify=True)

    charts_bundle = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": now_iso,
        "boards": all_boards,
    }
    write_json(DIST_DIR / "charts.json", charts_bundle, minify=True)

    # Build Genre Categories Index (dist/categories.json)
    category_groups = []
    for slug, name, subtitle, icon, accent, _ in CATEGORY_META:
        matched_books = sorted(
            books_by_category[slug],
            key=lambda x: (-x["popularity"], -(x.get("rating") or 0)),
        )
        if matched_books:
            category_groups.append(
                {
                    "id": slug,
                    "name": name,
                    "subtitle": subtitle,
                    "systemImage": icon,
                    "accentColor": accent,
                    "bookCount": len(matched_books),
                    "bookIds": [m["id"] for m in matched_books],
                }
            )
    categories_bundle = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": now_iso,
        "categories": category_groups,
    }
    write_json(DIST_DIR / "categories.json", categories_bundle, minify=True)

    # Write preview.html
    preview_html = build_preview_html(home_payload, catalog_items, enriched_books)
    (DIST_DIR / "preview.html").write_text(preview_html, encoding="utf-8")

    # Build manifest.json for incremental iOS sync
    tracked_files = ["home.json", "catalog.json", "catalog.json.gz", "charts.json", "categories.json"]
    files_meta = {}
    for rel in tracked_files:
        p = DIST_DIR / rel
        files_meta[rel] = {
            "bytes": p.stat().st_size,
            "sha256": sha256_file(p),
        }

    manifest = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": now_iso,
        "bookCount": len(all_books_list),
        "seriesCount": len(series_by_id),
        "covers": {"raw": raw_count, "remote": remote_url_count, "generated": gen_count},
        "files": files_meta,
    }
    write_json(cover_cache_file, new_cover_cache, minify=True)
    write_json(DIST_DIR / "manifest.json", manifest)

    print(
        f"Build OK -> {DIST_DIR}\n"
        f"  Books: {len(all_books_list)} (raw covers: {raw_count}, verified remote HD covers: {remote_url_count}, generated hardcovers: {gen_count}, newly rendered: {len(to_render)})\n"
        f"  Series: {len(series_by_id)}\n"
        f"  home.json: {files_meta['home.json']['bytes']:,} B\n"
        f"  catalog.json.gz: {files_meta['catalog.json.gz']['bytes']:,} B\n"
        f"  Preview: {DIST_DIR / 'preview.html'}"
    )


if __name__ == "__main__":
    main()
