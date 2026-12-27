"""Supplement section screenshots with source pixels and document context."""

import hashlib
import inspect
import json
import math
import re
import tempfile
from bisect import bisect_left
from collections import Counter, defaultdict
from pathlib import Path

_PIXELS = 12_000_000
_BUDGET = 64 * 1024 * 1024
_FIGURE = re.compile(r"\bfig(?:ure)?s?\.?\s*([a-z]?\d{1,5})[a-z]?\b", re.IGNORECASE)
_EQUATION = re.compile(r"(?:\beq(?:uation)?s?\.?\s*\(?|\()([a-z]?\d{1,5}[a-z]?)\b", re.IGNORECASE)
_SYMBOL = re.compile(r"\b[^\W\d_]\w{0,31}\b")
_TOPICS = {
    "definitions": re.compile(
        r"\b(?:where|denotes?|represents?|defined|is the|symbols?|variables?|units?)\b",
        re.IGNORECASE,
    ),
    "model": re.compile(
        r"\b(?:models?|simulation|numerical|solver|parameterization|discretization)\b",
        re.IGNORECASE,
    ),
    "coordinates": re.compile(
        r"\b(?:coordinates?|axes|axis|projection|altitude|latitude|longitude|grid|reference frame)\b",
        re.IGNORECASE,
    ),
}


def _contexts(doc, targets):
    # Index only the requested labels, keeping the index bounded even in papers
    # with long lists of numbers. Never index inferred attributes as sources.
    blocks = [(page["number"], b) for page in doc["pages"] for b in page["blocks"]]
    groups = defaultdict(list)
    positions = {}
    for i, (_, block) in enumerate(blocks):
        content = block["content"]
        kind = content["kind"]
        if kind in ("figure", "equation"):
            groups[kind].append(i)
        if block["id"] not in targets:
            continue
        if kind == "figure":
            match = _FIGURE.search(content["caption"] or "")
            labels = " ".join(s[:80] for s in content.get("labels", [])[:16])
        else:
            match = re.search(r"([a-z]?\d{1,5}[a-z]?)", content["label"] or "", re.IGNORECASE)
            labels = (content["text"] or "")[:256]
        key = (kind, match[1].lower()) if match else None
        if key:
            groups[key] = []
        symbols = tuple(dict.fromkeys(_SYMBOL.findall(labels)))[:12]
        for symbol in symbols:
            groups["definition", symbol] = []
        positions[block["id"]] = (i, key, symbols)

    def record(key, position):
        indices = groups.get(key)
        if indices is not None and (not indices or indices[-1] != position):
            indices.append(position)

    for i, (_, block) in enumerate(blocks):
        content = block["content"]
        if content["kind"] != "text" or content["role"] in {"header", "footer", "reference"}:
            continue
        text = content["text"]
        for topic, pattern in _TOPICS.items():
            if pattern.search(text):
                groups[topic].append(i)
                if topic == "definitions":
                    for match in _SYMBOL.finditer(text):
                        record(("definition", match[0]), i)
        for typ, pattern in (("figure", _FIGURE), ("equation", _EQUATION)):
            for match in pattern.finditer(text):
                record((typ, match[1].lower()), i)

    for ident, (pos, key, symbols) in positions.items():
        body = blocks[pos][1]["content"]
        kind = body["kind"]
        hits = defaultdict(list)
        if kind == "figure" and body["caption"]:
            hits[pos].append("caption")
        if key:
            mentions = groups[key]
            j = bisect_left(mentions, pos)
            for index in mentions[max(0, j - 4) : j + 4]:
                hits[index].append("mentioned")
        ordered = groups[kind]
        j = bisect_left(ordered, pos)
        if j:
            hits[ordered[j - 1]].append("previous_" + kind)
        if j + 1 < len(ordered):
            hits[ordered[j + 1]].append("next_" + kind)
        for index in range(max(0, pos - 3), min(len(blocks), pos + 4)):
            if index != pos:
                hits[index].append("surrounding")
        for topic in _TOPICS:
            indices = groups[topic]
            j = bisect_left(indices, pos)
            for index in indices[max(0, j - 2) : j + 2]:
                hits[index].append(topic)
        matches = Counter()
        for symbol in symbols:
            indices = groups["definition", symbol]
            j = bisect_left(indices, pos)
            matches.update(indices[max(0, j - 1) : j + 1])
        for index in sorted(matches, key=lambda i: (-matches[i], abs(pos - i)))[:4]:
            hits[index].append("symbol_definition")

        result = []
        for index, reasons in hits.items():
            page, block = blocks[index]
            content = block["content"]
            text = content.get("caption") or content.get("text") or ""
            result.append(
                {
                    "block_id": block["id"],
                    "page": page,
                    "role": content.get("role", content["kind"]),
                    "reasons": reasons,
                    "issues": block["issues"],
                    "excerpt": text[:384],
                    "truncated": len(text) > 384,
                }
            )
        yield ident, result


def _orientation(page, clip):
    # PyMuPDF reports native glyph directions before the page's PDF rotation.
    angles = Counter()
    text = page.get_text("dict", flags=0, clip=clip * page.derotation_matrix)
    for block in text["blocks"]:
        for line in block.get("lines", []):
            x, y = line["dir"]
            angle = math.degrees(math.atan2(y, x)) + page.rotation
            nearest = round(angle / 90) * 90
            if abs(angle - nearest) < 10:
                angles[nearest % 360] += sum(len(s["text"].strip()) for s in line["spans"])
    if angles:
        degrees, count = angles.most_common(1)[0]
        if count and count * 3 >= 2 * sum(angles.values()):
            return degrees
    return None


def _safe_size(w, h):
    return 0 < w <= 8192 and 0 < h <= 8192 and w * h <= _PIXELS


def _native(page, clip):
    import pymupdf
    from PIL import Image

    # Xref lookup decodes all referenced images, including those outside the
    # clip. Check both displayed images and resource dimensions before lookup.
    shown = page.get_image_info()
    resources = page.get_images()
    sizes = [(r[2], r[3]) for r in resources] + [(r["width"], r["height"]) for r in shown]
    if len(sizes) > 80 or sum(w * h for w, h in sizes) > 4 * _PIXELS:
        return
    if not all(_safe_size(w, h) for w, h in sizes):
        return
    allowed = {
        r[0]
        for r in resources
        if not r[1] and r[5] in ("DeviceGray", "DeviceRGB", "ICCBased", "DeviceCMYK")
    }
    if not allowed:
        return
    for info in page.get_image_info(xrefs=True):
        xref = info["xref"]
        if xref not in allowed or info.get("has-mask"):
            continue
        if page.parent.xref_get_key(xref, "Mask")[0] != "null":
            continue
        matrix = pymupdf.Matrix(info["transform"]) * page.rotation_matrix
        # Native pixels remain unrotated. Map the requested region back into
        # the embedded image, excluding unrelated parts of full-page scans.
        rect = (clip * ~matrix) & pymupdf.Rect(0, 0, 1, 1)
        if rect.is_empty:
            continue
        pix = pymupdf.Pixmap(page.parent, xref)
        if not _safe_size(pix.width, pix.height) or pix.alpha or pix.n not in (1, 3, 4):
            continue
        if pix.n == 4:
            pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
        raw = Image.frombytes("RGB" if pix.n == 3 else "L", (pix.width, pix.height), pix.samples)
        patch = (rect * pymupdf.Matrix(pix.width, pix.height)).irect
        yield (
            raw.crop(tuple(patch)),
            {
                "xref": xref,
                "native_size_px": [pix.width, pix.height],
                "crop_px": list(patch),
                "unit_square_to_page": list(matrix),
            },
        )


def _render():
    import pymupdf
    from PIL import Image

    budget = _BUDGET

    def store(label, image, **metadata):
        nonlocal budget
        name = f"{section['block_id']}-{label}.png"
        path = Path(name)
        dpi = metadata.get("dpi")
        image.save(path, **({"dpi": (dpi, dpi)} if dpi else {}))
        size = path.stat().st_size
        if size > min(16 * 1024 * 1024, budget):
            path.unlink()
            return False
        budget -= size
        section["assets"].append(
            {
                "path": name,
                "width_px": image.width,
                "height_px": image.height,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                **metadata,
            }
        )
        return True

    requests = json.loads(Path("request.json").read_bytes())
    with pymupdf.open("../input.pdf") as pdf:
        for section in requests:
            section["assets"] = []
            page = pdf[section["page"] - 1]
            clip = pymupdf.Rect(section["bbox_pt"]) & page.rect
            if clip.is_empty or not budget:
                continue
            turn = _orientation(page, clip)
            section.update(pdf_rotation_cw=page.rotation, text_correction_ccw=turn)
            for dpi in (600, 450, 300):
                bounds = (clip * pymupdf.Matrix(dpi / 72, dpi / 72)).irect
                if not _safe_size(bounds.width, bounds.height):
                    continue
                pix = page.get_pixmap(dpi=dpi, clip=clip, alpha=False, annots=False)
                image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                if store("high", image, dpi=dpi):
                    if turn:
                        store("upright", image.rotate(turn, expand=True), dpi=dpi, rotate_ccw=turn)
                    break
            try:
                for index, (image, metadata) in enumerate(_native(page, clip), 1):
                    if not store(f"native-{index}", image, **metadata) or index >= 4:
                        break
            except (ValueError, OSError, RuntimeError, OverflowError):
                # Some PDFs have malformed image resources. The independent
                # page render is still usable and takes precedence.
                section["native_unavailable"] = True
    Path("result.json").write_text(json.dumps(requests, allow_nan=False))


def _enhance():
    """This standalone helper is staged for optional use by the recovery agent."""
    import argparse
    import re
    import tempfile
    from pathlib import Path

    from PIL import Image, ImageChops, ImageEnhance, ImageFilter

    parser = argparse.ArgumentParser()
    parser.add_argument("block")
    parser.add_argument("--crop", type=int, nargs=4)
    parser.add_argument("--rotate", type=int, choices=(0, 90, 180, 270), default=0)
    parser.add_argument("--brightness", type=float, default=1)
    parser.add_argument("--contrast", type=float, default=1)
    parser.add_argument("--channel", choices=("R", "G", "B"))
    parser.add_argument("--threshold", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"p[1-9]\d*b[1-9]\d*", args.block) or Path("scratch").is_symlink():
        parser.error("Invalid block or scratch directory")
    if not all(0 < n <= 5 for n in [args.brightness, args.contrast]):
        parser.error("Invalid brightness or contrast")
    src = Path(args.block + "-high.png")
    if not src.exists():
        src = Path(args.block + "-detail.png")
    if src.is_symlink():
        parser.error("Invalid image")
    with Image.open(src, formats=["PNG"]) as image:
        if image.width * image.height > 14_000_000:
            parser.error("Image too large")
        if args.crop:
            x, y, right, bottom = args.crop
            if not (0 <= x < right <= image.width and 0 <= y < bottom <= image.height):
                parser.error("Crop outside image")
            image = image.crop(args.crop)
        if args.rotate:
            image = image.rotate(args.rotate, expand=True)
        if args.channel:
            image = image.getchannel(args.channel)
        image = ImageEnhance.Brightness(image).enhance(args.brightness)
        image = ImageEnhance.Contrast(image).enhance(args.contrast)
        if args.threshold:
            gray = image.convert("L")
            local = gray.filter(ImageFilter.BoxBlur(12))
            delta = ImageChops.subtract(gray, local, offset=128)
            image = delta.point(lambda n: 0 if n < 120 else 255)
        out = Path("scratch") / (args.block + "-enhanced.png")
        if out.is_symlink():
            parser.error("Invalid output")
        with tempfile.TemporaryDirectory(dir=out.parent) as work:
            result = Path(work) / "enhanced.png"
            image.save(result)
            result.replace(out)


def capture(root, doc, targets, stage, *, cancel=None):
    """Augment the staged screenshots without changing the article or its raster."""
    from . import sections
    from .article import _MAX_FILE, _read, _require

    wanted = set(targets)
    _require(0 < len(wanted) == len(targets) <= 64, "Invalid evidence targets")
    index = json.loads(_read(root / "sections.json", _MAX_FILE))
    _require(index["source_sha256"] == doc["source_sha256"], "Unrelated section evidence")
    by_id = {block["block_id"]: block for block in index["sections"]}
    _require(
        len(by_id) == len(index["sections"]) and wanted <= by_id.keys(), "Unknown evidence targets"
    )
    requests = []
    for page in doc["pages"]:
        for block in page["blocks"]:
            ident = block["id"]
            if ident not in wanted:
                continue
            wanted.remove(ident)
            _require(re.fullmatch(r"p[1-9][0-9]*b[1-9][0-9]*", ident), "Invalid evidence ID")
            row = by_id[ident]
            _require(
                row["page"] == page["number"]
                and row["bbox_pt"] == block["bbox_pt"]
                and row["kind"] == block["content"]["kind"],
                "Mismatched section evidence",
            )
            if row["kind"] in ("figure", "equation"):
                requests.append({k: row[k] for k in ("block_id", "page", "kind", "bbox_pt")})
    _require(not wanted, "Unknown document targets")
    if not requests:
        return
    _require(cancel is None or not cancel.is_set(), "Evidence rendering cancelled")
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        work = Path(tmp)
        (work / "request.json").write_text(json.dumps(requests))
        sections._run(Path(__file__).resolve(), work, cancel)
        result = json.loads(_read(work / "result.json", _MAX_FILE))
        context = dict(_contexts(doc, {row["block_id"] for row in requests}))
        budget = _BUDGET
        for expected, section in zip(requests, result, strict=True):
            _require(all(section[k] == v for k, v in expected.items()), "Evidence mismatch")
            ident = section["block_id"]
            section["context"] = context[ident]
            for asset in section["assets"]:
                name = asset["path"]
                _require(
                    re.fullmatch(ident + r"-(?:high|upright|native-[1-4])\.png", name),
                    "Unexpected evidence path",
                )
                data = _read(work / name, min(budget, _MAX_FILE))
                budget -= len(data)
                _require(hashlib.sha256(data).hexdigest() == asset["sha256"], "Evidence changed")
                stage(name, data)
        stage("enhance.py", (inspect.getsource(_enhance) + "\n_enhance()\n").encode())
        manifest = {"source_sha256": doc["source_sha256"], "sections": result}
        stage("evidence.json", json.dumps(manifest, ensure_ascii=False, allow_nan=False).encode())


if __name__ == "__main__":
    _render()
