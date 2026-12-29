"""Read-only OpenCode tools bound to one staged PDF page by Scholar."""

import math
import shutil
import subprocess
import sys

import pymupdf
from mcp.server.fastmcp import FastMCP, Image

server = FastMCP("scholar", log_level="ERROR")


@server.tool()
def native_text() -> str:
    """Extract displayed lines via PyMuPDF as [bbox_pt, font, size_pt, text, bold, italic]. Empty on scans."""
    import json

    lines = []
    flags = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES
    for block in page.get_text("dict", flags=flags)["blocks"]:
        for line in block.get("lines", []):
            box = pymupdf.Rect(line["bbox"]) * page.rotation_matrix & page.rect
            spans = line["spans"]
            if box.is_empty or not spans:
                continue
            main = max(spans, key=lambda s: len(s["text"]))
            lines.append(
                [
                    [round(v, 2) for v in box],
                    main["font"],
                    round(main["size"], 2),
                    "".join(s["text"] for s in spans),
                    bool(main["flags"] & pymupdf.TEXT_FONT_BOLD),
                    bool(main["flags"] & pymupdf.TEXT_FONT_ITALIC),
                ]
            )
    data = json.dumps(lines, ensure_ascii=False, separators=(",", ":"))
    if len(data) > 60000:
        raise ValueError("Too many lines. Inspect the page image instead.")
    return data


def _region(left, top, right, bottom):
    box = pymupdf.Rect(left, top, right, bottom)
    if not all(math.isfinite(v) for v in box) or box.is_empty or not page.rect.contains(box):
        raise ValueError("Use an in-page rectangle in displayed points")
    scale = min(6, 2400 / max(box.width, box.height))
    return page.get_pixmap(
        matrix=pymupdf.Matrix(scale, scale), clip=box, alpha=False, annots=False
    ).tobytes("png")


@server.tool()
def crop(left: float, top: float, right: float, bottom: float) -> Image:
    """Inspect a magnified PDF region at up to 432 DPI. Use displayed points from top left."""
    return Image(data=_region(left, top, right, bottom), format="png")


if shutil.which("tesseract"):

    @server.tool()
    def ocr(left: float, top: float, right: float, bottom: float) -> str:
        """Run Tesseract OCR on a page region. Use displayed points from top left."""
        result = subprocess.run(
            ["tesseract", "stdin", "stdout"],
            input=_region(left, top, right, bottom),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=30,
        )
        return result.stdout.decode("utf-8")


if __name__ == "__main__":
    with pymupdf.open(sys.argv[1]) as pdf:
        page = pdf[int(sys.argv[2]) - 1]
        server.run()
