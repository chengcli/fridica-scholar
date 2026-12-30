"""Offline tools for a staged Scholar job. No network or Scholar installation needed."""

import hashlib
import json
import math
import re
import sys
from collections import Counter
from pathlib import Path

import pymupdf
from PIL import Image, ImageDraw

PDF = Path("input.pdf")
SCRATCH = Path("scratch")
OUTPUT = Path("out")
MANIFEST = OUTPUT / "document.json"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def save(path, data):
    path.write_text(
        json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
        encoding="utf-8",
    )


def check(ok, message):
    if not ok:
        raise ValueError(message)


def render(page, scale):
    rect = page.rect
    check(
        0 < scale and math.ceil(rect.width * scale) * math.ceil(rect.height * scale) <= 32000000,
        "Oversize render. Choose a lower resolution.",
    )
    pix = page.get_pixmap(
        matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB, alpha=False, annots=False
    )
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def native(page, number):
    """Seed text only. Other ink and reading order require inspection."""
    flags = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES
    blocks = []
    for raw in page.get_text("dict", flags=flags, sort=True)["blocks"]:
        lines = raw.get("lines", [])
        spans = [s for line in lines for s in line["spans"] if s["text"].strip()]
        box = (pymupdf.Rect(raw["bbox"]) * page.rotation_matrix) & page.rect
        if not spans or box.is_empty:
            continue
        text = "\n".join("".join(s["text"] for s in line["spans"]) for line in lines).strip()
        style = {}
        if len({(s["font"], s["size"], s["flags"]) for s in spans}) == 1:
            span = spans[0]
            if span["font"].strip():
                style["font"] = span["font"]
            if span["size"] > 0:
                style["size_pt"] = span["size"]
            style.update(bold=bool(span["flags"] & 16), italic=bool(span["flags"] & 2))
        blocks.append(
            {
                "id": f"p{number}b{len(blocks) + 1}",
                "bbox_pt": list(box),
                "method": "native",
                "style": style,
                "content": {"kind": "text", "role": "paragraph", "text": text},
                "issues": [],
            }
        )
    return blocks


def overview(sheet, image, number):
    """Six numbered thumbnails for navigation. Detail checking uses the underlying pixels."""
    position = (number - 1) % 6
    if sheet is None or not position:
        sheet = Image.new("RGB", (1260, 1140), "#dde3e6")
    x, y = (position % 3) * 420, (position // 3) * 570
    thumb = image.copy()
    thumb.thumbnail((412, 542))
    sheet.paste(thumb, (x + 4, y + 22))
    ImageDraw.Draw(sheet).text((x + 5, y + 3), f"Page {number}", fill="black")
    if position == 5:
        sheet.save(SCRATCH / f"overview-{(number + 5) // 6:03}.png")
        return None
    return sheet


def prepare(pdf):
    check(
        not any(OUTPUT.iterdir()) and not (SCRATCH / "draft.json").exists(), "Output already exists"
    )
    (OUTPUT / "pages").mkdir()
    pages = []
    sheet = None
    budget = 512 * 1024 * 1024
    for n, page in enumerate(pdf, 1):
        image = render(page, 2)
        name = f"pages/{n:04}.png"
        path = OUTPUT / name
        image.save(path, compress_level=3)
        length = path.stat().st_size
        budget -= length
        check(length <= 16 * 1024 * 1024 and budget > 0, "PNG budget exceeded")
        raster = {
            "path": name,
            "sha256": digest(path.read_bytes()),
            "width_px": image.width,
            "height_px": image.height,
        }
        blocks = native(page, n)
        # Intentionally incomplete until the extractor has checked all content.
        pages.append(
            {
                "number": n,
                "width_pt": page.rect.width,
                "height_pt": page.rect.height,
                "raster": raster,
                "blocks": blocks,
                "state": "partial",
                "issues": ["tool"],
            }
        )
        sheet = overview(sheet, image, n)
        if n <= 40:
            print(
                f"p{n}: native={len(blocks)} images={len(page.get_image_info())} rotation={page.rotation}"
            )
    if sheet:
        sheet.save(SCRATCH / f"overview-{(len(pdf) + 5) // 6:03}.png")
    producer = {
        "name": "Scholar native draft",
        "version": "1",
        "tools": ["PyMuPDF " + pymupdf.VersionBind],
    }
    save(
        SCRATCH / "draft.json",
        {
            "format": "scholar.article/1",
            "producer": producer,
            "page_count": len(pdf),
            "source_sha256": digest(PDF.read_bytes()),
            "pages": pages,
        },
    )
    print(f"{len(pdf)} pages. Inspect scratch/overview-*.png. Draft only. Review every page.")


def grid(content):
    rows, cols = content["rows"], content["columns"]
    check(rows * cols <= 1000000, "Table too large")
    slots = bytearray(rows * cols)
    for c in content["cells"]:
        x, y = c["column"] - 1, c["row"] - 1
        w, h = c.get("column_span", 1), c.get("row_span", 1)
        check(x + w <= cols and y + h <= rows, "Cell outside table")
        for r in range(y, y + h):
            i = r * cols + x
            check(not any(slots[i : i + w]), "Overlapping cells")
            slots[i : i + w] = b"\1" * w
    check(all(slots), "Missing table cells")


def finish(pdf):
    from jsonschema import Draft202012Validator

    data = MANIFEST.read_bytes()
    check(len(data) <= 16 * 1024 * 1024, "Manifest too large")
    doc = json.loads(data)
    schema = json.loads(Path("document.schema.json").read_bytes())
    error = next(Draft202012Validator(schema).iter_errors(doc), None)
    if error:
        raise ValueError(f"Check {error.json_path} against schema ({error.validator})")
    check(doc["source_sha256"] == digest(PDF.read_bytes()), "Source changed")
    check(len(pdf) == len(doc["pages"]) == doc["page_count"], "Page count mismatch")
    previous = {}
    partial = False
    for n, p in enumerate(doc["pages"], 1):
        check(p["number"] == n, "Page order")
        partial |= p["state"] in ("partial", "failed")
        if p["state"] == "failed":
            continue
        rect = pdf[n - 1].rect
        check(
            abs(p["width_pt"] - rect.width) < 0.01 and abs(p["height_pt"] - rect.height) < 0.01,
            f"Page {n} dimensions",
        )
        raster = p["raster"]
        name = f"pages/{n:04}.png"
        path = OUTPUT / name
        check(
            raster["path"] == name and digest(path.read_bytes()) == raster["sha256"],
            f"Page {n} raster",
        )
        with Image.open(path, formats=["PNG"]) as image:
            check(
                image.mode == "RGB" and image.size == (raster["width_px"], raster["height_px"]),
                f"Page {n} PNG",
            )
            image.verify()
        for i, b in enumerate(p["blocks"], 1):
            key = f"p{n}b{i}"
            x, y, u, v = b["bbox_pt"]
            check(
                b["id"] == key and x < u <= p["width_pt"] and y < v <= p["height_pt"],
                key + " ID or box",
            )
            check(set(b["issues"]) <= set(p["issues"]), key + " page flags")
            c = b["content"]
            if "continues" in b:
                check(previous.pop(b["continues"], None) == c["kind"], key + " continuation")
            previous[key] = c["kind"]
            if c["kind"] == "table":
                grid(c)
                if any(cell["text"] is None for cell in c["cells"]):
                    check(set(b["issues"]) & {"table", "unreadable"}, key + " missing cell flag")
            elif c["kind"] == "equation" and not all(
                (c[field] or "").strip() for field in ("text", "latex")
            ):
                check("math" in b["issues"], key + " missing math flag")
            elif c["kind"] == "text" and "[unreadable]" in c["text"]:
                check("unreadable" in b["issues"], key + " missing unreadable flag")
    check(previous, "Missing content")
    print(
        json.dumps(
            {
                "status": "partial" if partial else "complete",
                "page_count": len(pdf),
                "manifest_sha256": digest(data),
                "errors": ["page"] if partial else [],
            }
        )
    )


def audit(pdf):
    """Re-render independently and compare transcriptions. Never generate a verdict."""
    data = Path("document.json").read_bytes()
    doc = json.loads(data)
    print("source_sha256", digest(PDF.read_bytes()))
    print("manifest_sha256", digest(data))
    check(len(pdf) == len(doc["pages"]) == doc["page_count"], "Page count mismatch")
    report = []
    sheet = None
    for n, page in enumerate(pdf, 1):
        p = doc["pages"][n - 1]
        check(p["number"] == n, "Page order")
        raster = p["raster"]
        if not raster:
            report.append({"page": n, "missing": True})
            sheet = overview(sheet, render(page, 400 / max(page.rect)), n)
            continue
        scale = min(raster["width_px"] / page.rect.width, raster["height_px"] / page.rect.height)
        if (math.ceil(page.rect.width * 2), math.ceil(page.rect.height * 2)) == (
            raster["width_px"],
            raster["height_px"],
        ):
            scale = 2
        image = render(page, scale)
        path = Path(f"pages/{n:04}.png")
        with Image.open(path, formats=["PNG"]) as supplied:
            same = (
                supplied.size == image.size
                and supplied.mode == "RGB"
                and supplied.tobytes() == image.tobytes()
            )
        blocks = p["blocks"]
        suspect = []
        counts = Counter()
        native_text = page.get_textpage()
        for b in blocks:
            c = b["content"]
            counts[c["kind"]] += 1
            if c["kind"] != "text" or b["issues"] or b.get("attributes"):
                suspect.append(b["id"])
                continue
            clip = pymupdf.Rect(b["bbox_pt"]) * page.derotation_matrix
            text = page.get_textbox(clip, textpage=native_text)
            if re.sub(r"\s+", "", text) != re.sub(r"\s+", "", c["text"]):
                suspect.append(b["id"])
        report.append(
            {
                "page": n,
                "pixels_equal": same,
                "counts": dict(counts),
                "inspect": suspect,
                "issues": p["issues"],
            }
        )
        sheet = overview(sheet, image, n)
    if sheet:
        sheet.save(SCRATCH / f"overview-{(len(pdf) + 5) // 6:03}.png")
    save(SCRATCH / "checks.json", report)
    for row in report[:40]:
        print(
            "p",
            row["page"],
            "pixels_equal",
            row.get("pixels_equal", False),
            "inspect",
            len(row.get("inspect", [])),
            "issues",
            row.get("issues", ["missing"]),
        )
    print("Review all pages. See scratch/checks.json and scratch/overview-*.png. No verdict.")


if __name__ == "__main__":
    with pymupdf.open(PDF) as source:
        {"prepare": prepare, "finish": finish, "audit": audit}[sys.argv[1]](source)
