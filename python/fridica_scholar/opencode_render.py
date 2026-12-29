"""Prepare bounded page evidence in a separate interpreter, like sections.py."""

import hashlib
import json
from pathlib import Path

import pymupdf


def render():
    request = json.loads(Path("request.json").read_bytes())
    budget = request["budget"]
    pages = []
    with pymupdf.open("../input.pdf") as pdf:
        for number in request["pages"] or range(1, len(pdf) + 1):
            page = pdf[number - 1]
            bounds = page.rect
            zoom = min(2, 3600 / max(bounds.width, bounds.height))
            image = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False, annots=False)
            data = image.tobytes("png")
            budget -= len(data)
            if budget < 0 or len(data) > request["limit"]:
                raise ValueError("Page evidence exceeds limit")
            name = f"{number:04d}.png"
            Path(name).write_bytes(data)
            pages.append(
                {
                    "number": number,
                    "width_pt": bounds.width,
                    "height_pt": bounds.height,
                    "raster": {
                        "path": "pages/" + name,
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "width_px": image.width,
                        "height_px": image.height,
                    },
                }
            )
        result = {"version": pymupdf.VersionBind, "count": len(pdf), "pages": pages}
        Path("result.json").write_text(json.dumps(result))


if __name__ == "__main__":
    render()
