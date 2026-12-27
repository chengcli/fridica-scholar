"""Turn a validated scholar.article/1 bundle into local search vectors."""

import hashlib
import io
import json
import math
from collections import defaultdict
from collections.abc import Callable, Iterator

from . import _native
from .models import load_encoder, load_reranker, normalized_mean

__all__ = [
    "block_text",
    "crop_block",
    "embed_article",
    "load_encoder",
    "load_reranker",
    "page_image",
    "style_text",
]


def block_text(block: dict) -> str:
    """Project source content, including cell locations, into searchable text."""
    content = block["content"]
    kind = content["kind"]
    if kind == "text":
        return content["text"]
    if kind == "equation":
        lines = ["Equation", content["label"], content["text"], content["latex"]]
    elif kind == "figure":
        lines = ["Figure", content["caption"], *content["labels"]]
        if content["description"]:
            lines.append("Generated description: " + content["description"])
        lines.extend(_figure_attributes(block))
    elif kind == "table":
        lines = [f"Table {content['rows']} rows, {content['columns']} columns", content["caption"]]
        for cell in content["cells"]:
            lines.append(
                f"r{cell['row']}c{cell['column']} {cell['role']} "
                f"span {cell.get('row_span', 1)}x{cell.get('column_span', 1)} "
                f"{cell['text'] or ''}"
            )
    else:
        raise ValueError(f"Unknown block kind: {kind}")
    return "\n".join(line for line in lines if line)


def _figure_attributes(block: dict) -> Iterator[str]:
    """Show provenance to the models without turning hypotheses into evidence."""
    for attr in block.get("attributes", ()):
        if attr["status"] in ("observed", "contextual"):
            sources = ", ".join(attr["sources"])
            yield f"{attr['status'].capitalize()} {attr['name']} ({sources}) — {attr['value']}"


def _with_context(text: str, context: dict | None) -> str:
    """Use the same neighboring excerpts for the worker and the reranker."""
    if not context:
        return text
    before = context.get("before", {}).get("excerpt")
    after = context.get("after", {}).get("excerpt")
    return " ".join(part for part in (before, text, after) if part)


def style_text(page: dict) -> str:
    lines = [f"Layout {page['width_pt']} x {page['height_pt']} pt"]
    for block in page["blocks"]:
        content = block["content"]
        style = " ".join(f"{k}={v}" for k, v in sorted(block["style"].items()))
        lines.append(f"{content.get('role', content['kind'])} {block['bbox_pt']} {style}")
    return "\n".join(lines)


def page_image(png: bytes, page: dict):
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError("Install fridica-scholar[pdf] for page images") from exc
    raster = page["raster"]
    if hashlib.sha256(png).hexdigest() != raster["sha256"]:
        raise ValueError("Page image digest mismatch")
    with Image.open(io.BytesIO(png), formats=["PNG"]) as image:
        if image.size != (raster["width_px"], raster["height_px"]):
            raise ValueError("Page image dimensions mismatch")
        return image.convert("RGB")


def _crop(image, page, block):
    sx = image.width / page["width_pt"]
    sy = image.height / page["height_pt"]
    x0, y0, x1, y1 = block["bbox_pt"]
    return image.crop(
        (math.floor(sx * x0), math.floor(sy * y0), math.ceil(sx * x1), math.ceil(sy * y1))
    )


def crop_block(png: bytes, page: dict, block: dict):
    """Use the same evidence rectangle for indexing and reranking."""
    return _crop(page_image(png, page), page, block)


def embed_article(
    manifest: dict, pages: Callable[[int], bytes], encoder
) -> Iterator[tuple[str, list[float]]]:
    """Yield block, style, page, and article vectors, holding one raster at a time."""
    context = json.loads(_native.paragraph_context(json.dumps(manifest, ensure_ascii=False)))
    article = []
    for page in manifest["pages"]:
        if page["state"] == "blank":
            continue
        if page["state"] != "ok" or not page["blocks"]:
            raise ValueError("Cannot embed an incomplete page")
        number = page["number"]
        image = page_image(pages(number), page) if encoder.profile["multimodal"] else None
        modalities = defaultdict(list)
        for block in page["blocks"]:
            kind = block["content"]["kind"]
            crop = _crop(image, page, block) if image is not None and kind != "text" else None
            text = _with_context(block_text(block), context.get(block["id"]))
            vector = encoder.document(text, crop)
            modalities[kind].append(vector)
            yield block["id"], vector

        # Style is retrieved separately and does not bias topical similarity.
        yield f"style:{number}", encoder.document(style_text(page), image)
        if image is not None:
            modalities["page"].append(encoder.document("Full page", image))
        page_vector = normalized_mean(normalized_mean(group) for group in modalities.values())
        article.append(page_vector)
        yield f"page:{number}", page_vector
    yield "article", normalized_mean(article)
