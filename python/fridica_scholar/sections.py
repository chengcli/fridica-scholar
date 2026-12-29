"""Render temporary, source-aligned evidence for the section recovery pass."""

import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def _render():
    # This entry point runs in a separate interpreter. PyMuPDF cannot safely
    # share a process with other threads using it for publication or validation.
    import pymupdf

    sections = json.loads(Path("request.json").read_bytes())
    budget = 128 * 1024 * 1024
    with pymupdf.open("../input.pdf") as pdf:
        for section in sections:
            page = pdf[section["page"] - 1]
            bounds = page.rect
            if any(
                not math.isclose(actual, expected, abs_tol=0.01)
                for actual, expected in zip((bounds.width, bounds.height), section["page_size_pt"])
            ):
                raise ValueError("Section dimensions disagree with PDF")
            box = pymupdf.Rect(section["bbox_pt"])
            # Include ink outside tight text boxes and reserve room above and
            # below for captions, neighboring equations and table notes.
            zoom_detail = 600 / 72 if section.get("technical") else 5
            for label, pad, zoom in (("detail", 6, zoom_detail), ("context", 108, 2)):
                clip = (box + (-pad, -pad, pad, pad)) & bounds
                scale = min(zoom, 3600 / max(clip.width, clip.height))
                image = page.get_pixmap(
                    matrix=pymupdf.Matrix(scale, scale), clip=clip, alpha=False, annots=False
                )
                data = image.tobytes("png")
                budget -= len(data)
                if len(data) > 16 * 1024 * 1024 or budget < 0:
                    raise ValueError("Section image limit exceeded")
                name = section["block_id"] + "-" + label + ".png"
                Path(name).write_bytes(data)
                section[label] = {
                    "path": name,
                    "bbox_pt": list(clip),
                    "width_px": image.width,
                    "height_px": image.height,
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
    Path("result.json").write_text(json.dumps(sections))


def _run(script, work, cancel):
    from .article import _require

    with subprocess.Popen(
        [sys.executable, "-I", str(script)],
        cwd=work,
        env={"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as child:
        deadline = time.monotonic() + 120
        try:
            while child.poll() is None:
                _require(time.monotonic() < deadline, "Section rendering timed out")
                if cancel is None:
                    time.sleep(0.1)
                else:
                    _require(not cancel.wait(0.1), "Section rendering cancelled")
            _require(child.returncode == 0, "Section rendering failed")
        finally:
            if child.poll() is None:
                child.kill()


def capture(root, doc, targets, stage, *, cancel=None, technical=()):
    """Stage detail and context PNGs with their locations on displayed PDF pages."""
    from .article import _MAX_FILE, _read, _require

    wanted = set(targets)
    _require(0 < len(wanted) == len(targets) <= 64, "Invalid section count")
    sections = []
    for page_num, page in enumerate(doc["pages"], 1):
        for ordinal, block in enumerate(page["blocks"], 1):
            if block["id"] not in wanted:
                continue
            ident = f"p{page_num}b{ordinal}"
            _require(block["id"] == ident and page["number"] == page_num, "Invalid section ID")
            sections.append(
                {
                    "block_id": ident,
                    "page": page_num,
                    "page_size_pt": [page["width_pt"], page["height_pt"]],
                    "bbox_pt": block["bbox_pt"],
                    "kind": block["content"]["kind"],
                    "technical": (
                        ident in technical or "math" in block.get("issues", ())
                        or block["content"]["kind"] in ("equation", "table")
                    ),
                    "role": block["content"].get("role"),
                }
            )
    _require(len(sections) == len(wanted), "Unknown section ID")
    _require(cancel is None or not cancel.is_set(), "Section rendering cancelled")
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        work = Path(tmp)
        (work / "request.json").write_text(json.dumps(sections))
        _run(Path(__file__).resolve(), work, cancel)

        images = json.loads(_read(work / "result.json", _MAX_FILE))
        for section, rendered in zip(sections, images, strict=True):
            for label in ("detail", "context"):
                name = section["block_id"] + "-" + label + ".png"
                data = _read(work / name, _MAX_FILE)
                image = rendered[label]
                _require(
                    image["path"] == name and image["sha256"] == hashlib.sha256(data).hexdigest(),
                    "Unexpected section evidence",
                )
                stage(name, data)
                section[label] = image
        manifest = {
            "source_sha256": doc["source_sha256"],
            "coordinate_frame": "Displayed PDF points after rotation, top-left origin, x right, y down",
            "sections": sections,
        }
        stage("sections.json", json.dumps(manifest).encode())


if __name__ == "__main__":
    _render()
