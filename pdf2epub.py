#!/usr/bin/env python3
"""Convert academic PDFs or Markdown documents into mobile-friendly / bilingual EPUBs.

Features (aligned with mobile-epub-maker skill):
- Supports both PDF (single/two-column auto-detection) and Markdown/Obsidian sources
- Auto-cropped title cover from PDF Page 1, or clean minimal text cover for Markdown
- Obsidian syntax cleanup ([[WikiLink]], ![[embed]]) and XHTML void-tag fixing (<br /> / <hr />)
- Pandoc fenced-div output for Google Play Books XML compliance
- Post-processes EPUB/content.opf to add <meta name="cover" content="..." /> for Google Play Books
- Validates all XML/XHTML/OPF/NCX entries (0 errors) and checks chapter size <= 300 KB
- Export/import JSON hooks for automated bilingual translation workflows
"""

from __future__ import annotations

import argparse
import html
import io
import json
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pymupdf

MAX_CHAPTER_BYTES = 300 * 1024  # ~300 KB Google Play Books chapter limit

HYPHEN_KEEP_PREFIXES = (
    "self-", "genai-", "ai-", "task-", "user-", "decision-", "non-", "multi-",
    "well-", "long-", "short-", "high-", "low-", "open-", "follow-", "first-",
    "real-", "co-", "sub-", "pre-", "post-", "anti-", "inter-", "cross-",
    "mixed-", "one-", "two-", "three-", "four-", "five-", "free-", "fine-",
    "semi-", "mid-", "re-", "over-", "under-", "full-", "part-", "time-",
    "domain-", "knowledge-", "problem-", "fact-", "human-", "end-", "up-",
)


def join_lines_clean(lines_text: list[str]) -> str:
    """Join lines within a block, repairing soft hyphenation while keeping compound words."""
    if not lines_text:
        return ""
    res = lines_text[0].strip()
    for nxt in lines_text[1:]:
        nxt = nxt.strip()
        if not nxt:
            continue
        if res.endswith("-") and len(res) > 1 and nxt[0].islower():
            last_word = res.split()[-1].lower()
            if any(last_word.startswith(p) for p in HYPHEN_KEEP_PREFIXES):
                res = res + nxt
            else:
                res = res[:-1] + nxt
        else:
            res = res + " " + nxt
    return res


def generate_pdf_title_cover(doc: pymupdf.Document, out_png: Path) -> Path:
    """Crop Page 1 title/author header and place it on a clean 1200x1600 e-book cover."""
    page = doc[0]
    rect = page.rect
    max_y = rect.height * 0.45

    blocks = page.get_text("blocks")
    for b in blocks:
        txt = b[4].strip()
        if b[1] > rect.height * 0.12 and re.match(r"^(Abstract|1\s+Introduction)\b", txt, re.I):
            max_y = min(max_y, b[1] - 8)

    header_blocks = [b for b in blocks if b[6] == 0 and rect.height * 0.06 < b[1] < max_y and b[4].strip()]
    if header_blocks:
        x0 = max(0, min(b[0] for b in header_blocks) - 18)
        y0 = max(0, min(b[1] for b in header_blocks) - 18)
        x1 = min(rect.width, max(b[2] for b in header_blocks) + 18)
        y1 = min(rect.height, max(b[3] for b in header_blocks) + 18)
        clip = pymupdf.Rect(x0, y0, x1, y1)
    else:
        clip = pymupdf.Rect(0, 0, rect.width, rect.height * 0.4)

    crop_pix = page.get_pixmap(clip=clip, dpi=250)
    canvas_w, canvas_h = 1200, 1600
    scale = min(1040 / crop_pix.width, 1200 / crop_pix.height)
    target_w = max(1, int(crop_pix.width * scale))
    target_h = max(1, int(crop_pix.height * scale))
    scaled = pymupdf.Pixmap(crop_pix, target_w, target_h)

    dest_x = (canvas_w - target_w) // 2
    dest_y = max(120, (canvas_h - target_h) // 3)

    tmp_doc = pymupdf.open()
    tmp_page = tmp_doc.new_page(width=canvas_w, height=canvas_h)
    tmp_page.insert_image(
        pymupdf.Rect(dest_x, dest_y, dest_x + target_w, dest_y + target_h),
        stream=scaled.tobytes("png"),
    )
    tmp_page.get_pixmap(dpi=72).save(str(out_png))
    tmp_doc.close()
    return out_png


def generate_markdown_cover(title: str, author: str, subtitle: str, out_png: Path) -> Path:
    """Generate a clean 1200x1600 minimal text cover PNG for Markdown sources."""
    canvas_w, canvas_h = 1200, 1600
    tmp_doc = pymupdf.open()
    page = tmp_doc.new_page(width=canvas_w, height=canvas_h)

    # Subtle top accent bar and clean white background
    page.draw_rect(pymupdf.Rect(110, 220, 230, 232), color=(0.2, 0.25, 0.35), fill=(0.2, 0.25, 0.35))

    title_rect = pymupdf.Rect(110, 280, 1090, 960)
    page.insert_textbox(
        title_rect,
        title,
        fontsize=64,
        fontname="helv",
        color=(0.1, 0.12, 0.16),
        align=pymupdf.TEXT_ALIGN_LEFT,
    )

    if subtitle:
        sub_rect = pymupdf.Rect(110, 980, 1090, 1220)
        page.insert_textbox(
            sub_rect,
            subtitle,
            fontsize=34,
            fontname="helv",
            color=(0.35, 0.38, 0.45),
            align=pymupdf.TEXT_ALIGN_LEFT,
        )

    if author:
        auth_rect = pymupdf.Rect(110, 1340, 1090, 1460)
        page.insert_textbox(
            auth_rect,
            author,
            fontsize=32,
            fontname="helv",
            color=(0.25, 0.28, 0.32),
            align=pymupdf.TEXT_ALIGN_LEFT,
        )

    page.get_pixmap(dpi=72).save(str(out_png))
    tmp_doc.close()
    return out_png


def detect_two_column(doc: pymupdf.Document) -> bool:
    """Heuristically detect whether the PDF uses a two-column layout."""
    left_cnt = 0
    right_cnt = 0
    for i in range(min(len(doc), 5)):
        page = doc[i]
        mid_x = page.rect.width / 2
        for b in page.get_text("blocks"):
            if b[6] != 0 or len(b[4].strip()) < 30:
                continue
            x0, _, x1, _ = b[:4]
            if x1 <= mid_x + 15:
                left_cnt += 1
            elif x0 >= mid_x - 15:
                right_cnt += 1
    return left_cnt >= 4 and right_cnt >= 4


def build_toc_lookup(doc: pymupdf.Document) -> dict[str, int]:
    """Build normalized heading -> level map from PDF bookmarks."""
    lookup: dict[str, int] = {}
    for lvl, title, _ in doc.get_toc():
        norm = re.sub(r"\s+", " ", title).strip()
        if norm:
            lookup[norm.lower()] = min(lvl, 3)
    return lookup


def extract_pdf_items(doc: pymupdf.Document, two_col: bool, img_dir: Path) -> list[dict]:
    """Extract ordered headings, paragraphs, and embedded images from a PDF."""
    toc_lookup = build_toc_lookup(doc)
    raw_items: list[dict] = []
    img_counter = 0

    font_sizes: dict[float, int] = {}
    for pno in range(min(len(doc), 5)):
        for b in doc[pno].get_text("dict")["blocks"]:
            if b["type"] != 0:
                continue
            for l in b["lines"]:
                for s in l["spans"]:
                    t = s["text"].strip()
                    if t:
                        sz = round(s["size"], 1)
                        font_sizes[sz] = font_sizes.get(sz, 0) + len(t)
    body_size = max(font_sizes, key=font_sizes.get) if font_sizes else 10.0

    for pno, page in enumerate(doc, start=1):
        rect = page.rect
        mid_x = rect.width / 2
        top_margin = rect.height * 0.085
        bottom_margin = rect.height * 0.92

        page_images: list[tuple[float, str]] = []
        for img_info in page.get_images(full=True):
            xref = img_info[0]
            try:
                pix = pymupdf.Pixmap(doc, xref)
                if pix.width < 60 or pix.height < 60:
                    continue
                if pix.n - pix.alpha > 3:
                    pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
                img_counter += 1
                fname = f"img_{pno}_{img_counter}.png"
                pix.save(str(img_dir / fname))
                img_rects = page.get_image_rects(xref)
                y_pos = img_rects[0].y0 if img_rects else top_margin
                page_images.append((y_pos, fname))
            except Exception:
                continue

        d = page.get_text("dict")
        page_blocks = []
        for b in d["blocks"]:
            if b["type"] != 0:
                continue
            x0, y0, x1, y1 = b["bbox"]
            if y0 < top_margin or y0 > bottom_margin:
                continue

            line_strs = []
            max_sz = 0.0
            is_bold = False
            for l in b["lines"]:
                l_txt = "".join(s["text"] for s in l["spans"]).strip()
                if not l_txt:
                    continue
                line_strs.append(l_txt)
                for s in l["spans"]:
                    if not s["text"].strip():
                        continue
                    max_sz = max(max_sz, round(s["size"], 1))
                    if s["flags"] & 16 or "Bold" in s["font"] or "TB" in s["font"]:
                        is_bold = True

            if not line_strs:
                continue
            text = join_lines_clean(line_strs)
            if pno == 1 and y0 < rect.height * 0.38 and len(text) < 200:
                continue

            page_blocks.append({
                "bbox": (x0, y0, x1, y1),
                "text": text,
                "max_sz": max_sz,
                "is_bold": is_bold,
            })

        if two_col:
            spanning = sorted(
                [b for b in page_blocks if b["bbox"][0] < mid_x - 40 and b["bbox"][2] > mid_x + 40],
                key=lambda x: x["bbox"][1],
            )
            left_col = sorted(
                [b for b in page_blocks if b not in spanning and b["bbox"][0] < mid_x],
                key=lambda x: x["bbox"][1],
            )
            right_col = sorted(
                [b for b in page_blocks if b not in spanning and b["bbox"][0] >= mid_x],
                key=lambda x: x["bbox"][1],
            )
            ordered = spanning + left_col + right_col
        else:
            ordered = sorted(page_blocks, key=lambda x: x["bbox"][1])

        for _, fname in sorted(page_images, key=lambda x: x[0]):
            raw_items.append({"kind": "image", "fname": fname})

        for b in ordered:
            txt = re.sub(r"\s+", " ", b["text"]).strip()
            low = txt.lower()
            if low in toc_lookup:
                raw_items.append({"kind": f"h{toc_lookup[low]}", "text": txt})
            elif b["is_bold"] and b["max_sz"] >= body_size + 1.0 and len(txt) < 150:
                lvl = 1 if b["max_sz"] >= body_size + 2.0 else 2
                raw_items.append({"kind": f"h{lvl}", "text": txt})
            else:
                raw_items.append({"kind": "para", "text": txt})

    merged: list[dict] = []
    for it in raw_items:
        if it["kind"] == "para" and merged and merged[-1]["kind"] == "para":
            prev = merged[-1]["text"]
            curr = it["text"]
            is_list_or_ref = bool(re.match(r"^(\[\d+\]|\d+\.|•|-)\s", curr))
            if not is_list_or_ref and prev and prev[-1] not in ".!?:”\")" and (curr[0].islower() or curr[0] in "([“\""):
                merged[-1]["text"] = (prev[:-1] + curr) if prev.endswith("-") else (prev + " " + curr)
                continue
        merged.append(it)

    in_refs = False
    for idx, it in enumerate(merged):
        it["id"] = idx
        if it["kind"] == "h1" and it["text"].lower().startswith("references"):
            in_refs = True
        elif it["kind"] == "h1" and in_refs:
            in_refs = False
        it["translate"] = (it["kind"] in ("h1", "h2", "h3", "para")) and not in_refs

    return merged


def clean_markdown_source(raw_md: str, source_dir: Path) -> tuple[str, dict[str, str]]:
    """Clean Obsidian syntax, extract simple YAML metadata, and fix XHTML void tags."""
    meta: dict[str, str] = {}
    body = raw_md

    # Parse leading YAML frontmatter if present
    fm_match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", raw_md, re.S)
    if fm_match:
        fm_block = fm_match.group(1)
        body = raw_md[fm_match.end():]
        for key in ("title", "author", "subtitle", "description"):
            m = re.search(rf"^{key}:\s*['\"]?(.*?)['\"]?\s*$", fm_block, re.M)
            if m and m.group(1):
                meta[key] = m.group(1).strip()

    # Convert Obsidian image embeds ![[path|alt]] or ![[path]] -> standard markdown
    def _repl_embed(m: re.Match) -> str:
        inner = m.group(1).split("|")[0].strip()
        cand = source_dir / inner
        path_str = cand.as_posix() if cand.exists() else inner
        return f"![]({path_str})"

    body = re.sub(r"!\[\[([^\]]+)\]\]", _repl_embed, body)

    # Convert Obsidian [[WikiLink|Alias]] -> Alias, [[WikiLink]] -> WikiLink
    body = re.sub(r"\[\[([^\]|]+)\|([^\]]+)\]\]", r"\2", body)
    body = re.sub(r"\[\[([^\]]+)\]\]", r"\1", body)

    # Fix unclosed HTML void tags (<br>, <hr>) for XHTML compliance
    body = re.sub(r"<br\s*>", "<br />", body, flags=re.I)
    body = re.sub(r"<hr\s*>", "<hr />", body, flags=re.I)

    # Convert embedded <video> tags and .mp4 embeds into clickable links (avoids invalid XHTML & bloat)
    body = re.sub(
        r'<video[^>]*src="([^"]+)"[^>]*>\s*</video>',
        lambda m: f"> **示範影片**：[觀看原文示範影片]({m.group(1)})",
        body,
        flags=re.I,
    )
    body = re.sub(
        r"!\[([^\]]*)\]\((https?://[^\s)]+\.mp4)\)",
        lambda m: f"> **示範影片**：[{m.group(1) or '觀看原文影片'}]({m.group(2)})",
        body,
        flags=re.I,
    )

    # Strip stray bare '---' lines in body so Pandoc never parses paragraphs as simple/multiline tables
    body = "\n".join(ln for ln in body.splitlines() if ln.strip() != "---")

    return body, meta


def extract_markdown_items(cleaned_md: str) -> list[dict]:
    """Split cleaned Markdown into structured blocks for optional bilingual export/assembly."""
    items: list[dict] = []
    blocks = re.split(r"\r?\n\s*\r?\n", cleaned_md.strip())
    in_refs = False

    for idx, blk in enumerate(blocks):
        s = blk.strip()
        if not s:
            continue
        m_h = re.match(r"^(#{1,3})\s+(.*)$", s)
        if m_h:
            lvl = len(m_h.group(1))
            htxt = m_h.group(2).strip()
            if lvl == 1 and htxt.lower().startswith("references"):
                in_refs = True
            elif lvl == 1 and in_refs:
                in_refs = False
            items.append({"id": idx, "kind": f"h{lvl}", "text": htxt, "translate": not in_refs})
        elif s.startswith(("![", "<figure", "|", "```", ">")):
            # Preserve tables, code blocks, images, and blockquotes intact
            items.append({"id": idx, "kind": "raw", "text": s, "translate": False})
        else:
            items.append({"id": idx, "kind": "para", "text": s, "translate": not in_refs})

    return items


def build_markdown(
    items: list[dict],
    title: str,
    author: str,
    img_dir: Path,
    zh_map: dict[int, str] | None,
) -> str:
    """Assemble Pandoc-safe Markdown (using fenced divs for bilingual mode)."""
    lang = "zh-TW" if zh_map else "en"
    parts = [
        f"---\ntitle: \"{title.replace('\"', '')}\"\nauthor: \"{author.replace('\"', '')}\"\nlang: {lang}\n---\n"
    ]

    for it in items:
        kind = it["kind"]
        iid = it["id"]
        zh = zh_map.get(iid) if zh_map else None

        if kind in ("h1", "h2", "h3"):
            lvl = int(kind[1])
            en = it["text"]
            heading = f"{en}｜{zh}" if (zh and zh.strip() != en.strip()) else en
            parts.append(f"\n{'#' * lvl} {heading}\n")
        elif kind == "image":
            img_path = (img_dir / it["fname"]).as_posix()
            parts.append(f"\n<figure>\n<img src=\"{img_path}\" alt=\"Figure\" />\n</figure>\n")
        elif kind == "raw":
            parts.append(f"\n{it['text']}\n")
        elif kind == "para":
            en = it["text"]
            if zh_map and it.get("translate") and zh:
                en_safe = html.escape(en)
                zh_safe = html.escape(zh)
                parts.append(f"\n::: {{.en-p}}\n{en_safe}\n:::\n\n::: {{.zh-p}}\n{zh_safe}\n:::\n")
            else:
                parts.append(f"\n{en}\n")

    return "\n".join(parts)


def _convert_webp_bytes(data: bytes) -> tuple[bytes, str, str]:
    """Convert WebP bytes to an EPUB Core Media Type (PNG or JPEG)."""
    from PIL import Image

    img = Image.open(io.BytesIO(data))
    has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)

    if img.width > 1600:
        ratio = 1600 / img.width
        img = img.resize((1600, max(1, int(img.height * ratio))), Image.Resampling.LANCZOS)

    if has_alpha:
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        return buf.getvalue(), ".png", "image/png"

    buf_png = io.BytesIO()
    img.convert("RGB").save(buf_png, format="PNG", optimize=True)
    png_bytes = buf_png.getvalue()
    if len(png_bytes) <= 450_000:
        return png_bytes, ".png", "image/png"

    buf_jpg = io.BytesIO()
    img.convert("RGB").save(buf_jpg, format="JPEG", quality=88, optimize=True)
    return buf_jpg.getvalue(), ".jpg", "image/jpeg"


def sanitize_epub_for_compatibility(epub_path: Path, patch_cover: bool = True) -> dict[str, int]:
    """Post-process EPUB for Google Play Books / EPUB 3 compatibility:
    - Convert image/webp assets to PNG/JPEG (EPUB Core Media Types)
    - Normalize non-ASCII XHTML id attributes to pure ASCII (sec-001...)
    - Strip empty <style> tags
    - Ensure <meta name='cover' content='<id>' /> exists in content.opf
    - Write uncompressed 'mimetype' as the first ZIP entry
    """
    stats = {"webp_converted": 0, "ids_normalized": 0, "cover_patched": 0}
    buf = io.BytesIO()

    with zipfile.ZipFile(epub_path, "r") as zin:
        order = [info.filename for info in zin.infolist()]
        files = {name: zin.read(name) for name in order}

    if "EPUB/content.opf" not in files:
        return stats

    # 1. Convert WebP images if any
    webp_map: dict[str, tuple[str, str]] = {}
    new_order: list[str] = []
    new_files: dict[str, bytes] = {}
    for name in order:
        if name.startswith("EPUB/media/") and name.lower().endswith(".webp"):
            try:
                out_bytes, ext, mime = _convert_webp_bytes(files[name])
                new_name = name[:-5] + ext
                webp_map[name[len("EPUB/"):]] = (new_name[len("EPUB/"):], mime)
                new_files[new_name] = out_bytes
                new_order.append(new_name)
                stats["webp_converted"] += 1
                continue
            except Exception as exc:
                print(f"[WARNING] Failed to convert {name} from WebP: {exc}")
        new_files[name] = files[name]
        new_order.append(name)

    # 2. Update OPF manifest for converted WebP & cover metadata
    opf_text = new_files["EPUB/content.opf"].decode("utf-8")
    for old_rel, (new_rel, new_mime) in webp_map.items():
        old_id = Path(old_rel).stem + "_webp"
        new_id = Path(new_rel).stem + "_" + Path(new_rel).suffix.lstrip(".")
        opf_text = opf_text.replace(f'href="{old_rel}"', f'href="{new_rel}"')
        opf_text = opf_text.replace(f'id="{old_id}"', f'id="{new_id}"')
        opf_text = opf_text.replace(f'href="{new_rel}" media-type="image/webp"', f'href="{new_rel}" media-type="{new_mime}"')
        opf_text = opf_text.replace(f'media-type="image/webp" href="{new_rel}"', f'media-type="{new_mime}" href="{new_rel}"')

    if patch_cover:
        cover_id = None
        m_prop = re.search(r'<item\b[^>]*\bproperties="[^"]*\bcover-image\b[^"]*"[^>]*\bid="([^"]+)"', opf_text)
        if not m_prop:
            m_prop = re.search(r'<item\b[^>]*\bid="([^"]+)"[^>]*\bproperties="[^"]*\bcover-image\b[^"]*"', opf_text)
        if m_prop:
            cover_id = m_prop.group(1)
        if cover_id and not re.search(r'<meta\b[^>]*\bname="cover"', opf_text):
            meta_tag = f'    <meta name="cover" content="{cover_id}" />\n  </metadata>'
            opf_text = opf_text.replace("  </metadata>", meta_tag, 1)
            stats["cover_patched"] = 1

    new_files["EPUB/content.opf"] = opf_text.encode("utf-8")

    # 3. Update image links, strip empty <style>, and map non-ASCII IDs in XHTML
    id_map: dict[tuple[str, str], str] = {}
    seq = 1
    for name in new_order:
        if name.endswith(".xhtml"):
            txt = new_files[name].decode("utf-8")
            for old_rel, (new_rel, _) in webp_map.items():
                txt = txt.replace(f"../{old_rel}", f"../{new_rel}")
                txt = txt.replace(old_rel, new_rel)
            txt = re.sub(r"\s*<style>\s*</style>", "", txt)
            for m in re.finditer(r'\bid="([^"]+)"', txt):
                old_id = m.group(1)
                if any(ord(c) > 127 for c in old_id):
                    key = (name, old_id)
                    if key not in id_map:
                        id_map[key] = f"sec-{seq:03d}"
                        seq += 1
            new_files[name] = txt.encode("utf-8")

    if id_map:
        for name in new_order:
            if name.endswith(".xhtml"):
                txt = new_files[name].decode("utf-8")
                for (owner_file, old_id), new_id in id_map.items():
                    if owner_file == name:
                        txt = txt.replace(f'id="{old_id}"', f'id="{new_id}"')
                        txt = txt.replace(f'href="#{old_id}"', f'href="#{new_id}"')
                    rel_owner = owner_file[len("EPUB/"):]
                    txt = txt.replace(f'href="{rel_owner}#{old_id}"', f'href="{rel_owner}#{new_id}"')
                    if owner_file.startswith("EPUB/text/") and name.startswith("EPUB/text/"):
                        short = owner_file[len("EPUB/text/"):]
                        txt = txt.replace(f'href="{short}#{old_id}"', f'href="{short}#{new_id}"')
                new_files[name] = txt.encode("utf-8")

        if "EPUB/toc.ncx" in new_files:
            ncx = new_files["EPUB/toc.ncx"].decode("utf-8")
            for (owner_file, old_id), new_id in id_map.items():
                rel_owner = owner_file[len("EPUB/"):]
                ncx = ncx.replace(f'src="{rel_owner}#{old_id}"', f'src="{rel_owner}#{new_id}"')
            new_files["EPUB/toc.ncx"] = ncx.encode("utf-8")
        stats["ids_normalized"] = len(id_map)

    if any(stats.values()):
        with zipfile.ZipFile(buf, "w") as zout:
            zout.writestr("mimetype", new_files["mimetype"], compress_type=zipfile.ZIP_STORED)
            for name in new_order:
                if name == "mimetype":
                    continue
                zout.writestr(name, new_files[name], compress_type=zipfile.ZIP_DEFLATED)
        epub_path.write_bytes(buf.getvalue())

    return stats


def patch_cover_metadata(epub_path: Path) -> bool:
    """Backward-compatible wrapper that also runs EPUB compatibility sanitization."""
    return bool(sanitize_epub_for_compatibility(epub_path, patch_cover=True)["cover_patched"])


def validate_epub(epub_path: Path, expect_cover: bool) -> tuple[list[str], list[str]]:
    """Validate XML well-formedness, mimetype, WebP absence, fenced-div leaks, cover meta, and chapter sizes."""
    errors: list[str] = []
    warnings: list[str] = []

    with zipfile.ZipFile(epub_path) as z:
        infos = z.infolist()
        if not infos or infos[0].filename != "mimetype" or infos[0].compress_type != zipfile.ZIP_STORED:
            errors.append("First ZIP entry must be uncompressed 'mimetype'")

        for info in infos:
            if info.filename.lower().endswith(".webp"):
                errors.append(f"Unsupported WebP image for EPUB 3 / Google Play Books: {info.filename}")

            if info.filename.endswith((".xhtml", ".opf", ".ncx", ".xml")):
                raw = z.read(info.filename)
                try:
                    ET.fromstring(raw)
                except ET.ParseError as exc:
                    errors.append(f"{info.filename}: {exc}")

            if info.filename.startswith("EPUB/text/") and info.filename.endswith(".xhtml"):
                if info.file_size > MAX_CHAPTER_BYTES:
                    warnings.append(
                        f"{info.filename} is {info.file_size:,} bytes (> 300 KB); consider --split-level 2"
                    )
                txt = z.read(info.filename).decode("utf-8", errors="ignore")
                if re.search(r":::\s*\{", txt):
                    errors.append(f"{info.filename}: leaked raw Pandoc fenced-div marker (::: {{...}})")
                if re.search(r"<td>\s*#{1,4}\s", txt):
                    errors.append(f"{info.filename}: raw Markdown heading swallowed inside <td> (fake table?)")

        if "EPUB/content.opf" in z.namelist():
            opf_txt = z.read("EPUB/content.opf").decode("utf-8")
            if "image/webp" in opf_txt.lower():
                errors.append("EPUB/content.opf declares unsupported media-type 'image/webp'")
            if expect_cover and 'name="cover"' not in opf_txt:
                errors.append("EPUB/content.opf missing <meta name='cover' ... />")

    return errors, warnings


def main() -> None:
    parser = argparse.ArgumentParser(description="Convert PDF or Markdown to mobile-friendly / bilingual EPUB")
    parser.add_argument("input_file", type=Path, help="Path to source .pdf or .md file")
    parser.add_argument("-o", "--output", type=Path, default=None, help="Output EPUB path")
    parser.add_argument("--layout", choices=["auto", "single", "two-col"], default="auto", help="PDF column layout")
    parser.add_argument("--split-level", type=int, choices=[1, 2], default=None, help="Pandoc chapter split level")
    parser.add_argument("--title", default=None, help="Override book title")
    parser.add_argument("--author", default=None, help="Override author name")
    parser.add_argument("--subtitle", default="", help="Optional subtitle for generated Markdown cover")
    parser.add_argument("--no-cover", action="store_true", help="Disable automatic cover generation")
    parser.add_argument("--export-chunks", type=Path, default=None, help="Export translatable blocks to JSON")
    parser.add_argument("--zh-json", type=Path, default=None, help="Path to translated JSON ([{'id': int, 'zh': str}])")
    args = parser.parse_args()

    if not args.input_file.exists():
        raise FileNotFoundError(f"Input file not found: {args.input_file}")
    if shutil.which("pandoc") is None:
        raise RuntimeError("Pandoc is required but was not found on PATH.")

    suffix = args.input_file.suffix.lower()
    if suffix not in (".pdf", ".md", ".markdown"):
        raise ValueError(f"Unsupported input format: {suffix} (expected .pdf or .md)")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        img_dir = tmp_dir / "images"
        img_dir.mkdir(parents=True, exist_ok=True)
        cover_png = tmp_dir / "cover.png"

        if suffix == ".pdf":
            doc = pymupdf.open(str(args.input_file))
            meta = doc.metadata or {}
            title = args.title or meta.get("title") or args.input_file.stem
            author = args.author or meta.get("author") or "Unknown Author"
            two_col = detect_two_column(doc) if args.layout == "auto" else (args.layout == "two-col")
            print(f"PDF mode: {'two-column' if two_col else 'single-column'} ({len(doc)} pages)")
            items = extract_pdf_items(doc, two_col=two_col, img_dir=img_dir)
            if not args.no_cover:
                generate_pdf_title_cover(doc, cover_png)
            split_level = args.split_level or 1
        else:
            raw_md = args.input_file.read_text(encoding="utf-8")
            cleaned_md, meta = clean_markdown_source(raw_md, args.input_file.parent)
            title = args.title or meta.get("title") or args.input_file.stem
            author = args.author or meta.get("author") or "Unknown Author"
            subtitle = args.subtitle or meta.get("subtitle") or ""
            print(f"Markdown mode: {args.input_file.name}")
            items = extract_markdown_items(cleaned_md)
            if not args.no_cover:
                generate_markdown_cover(title=title, author=author, subtitle=subtitle, out_png=cover_png)
            split_level = args.split_level or 2

        if args.export_chunks:
            translatable = [
                {"id": it["id"], "kind": it["kind"], "en": it["text"]}
                for it in items
                if it.get("translate")
            ]
            args.export_chunks.write_text(json.dumps(translatable, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"Exported {len(translatable)} translatable chunks to {args.export_chunks}")

        zh_map = None
        if args.zh_json:
            zh_list = json.loads(args.zh_json.read_text(encoding="utf-8"))
            zh_map = {obj["id"]: obj["zh"] for obj in zh_list}

        md_text = build_markdown(items, title=title, author=author, img_dir=img_dir, zh_map=zh_map)
        md_path = tmp_dir / "book.md"
        md_path.write_text(md_text, encoding="utf-8")

        css_path = Path(__file__).resolve().parent / "styles" / "mobile.css"
        out_epub = args.output or args.input_file.with_suffix(".epub")

        cmd = [
            "pandoc",
            str(md_path),
            "--from=markdown+fenced_divs-simple_tables-multiline_tables",
            "-o",
            str(out_epub),
            "--css",
            str(css_path),
            "--toc",
            "--toc-depth=2",
            f"--split-level={split_level}",
            "--embed-resources",
        ]
        if not args.no_cover:
            cmd.extend(["--epub-cover-image", str(cover_png)])
            print("Generated cover image.")

        subprocess.run(cmd, check=True)

        san = sanitize_epub_for_compatibility(out_epub, patch_cover=not args.no_cover)
        if san["webp_converted"] or san["ids_normalized"] or san["cover_patched"]:
            print(
                f"Sanitized EPUB: webp_converted={san['webp_converted']}, "
                f"ids_normalized={san['ids_normalized']}, cover_patched={san['cover_patched']}"
            )

    errors, warnings = validate_epub(out_epub, expect_cover=not args.no_cover)
    for w in warnings:
        print(f"[WARNING] {w}")
    if errors:
        raise RuntimeError("EPUB validation failed:\n" + "\n".join(errors))

    print(f"Success! Built & validated EPUB: {out_epub} ({out_epub.stat().st_size:,} bytes, 0 XML errors)")


if __name__ == "__main__":
    main()
