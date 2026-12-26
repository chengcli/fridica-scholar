"""Build the Zotero plugin from a fixed list of runtime files."""

from json import loads
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT.parents[1] / "target" / "fridica-scholar-zotero.xpi"
FILES = (
    "manifest.json",
    "bootstrap.js",
    "pdf-match.js",
    "scholar.js",
    "panel.xhtml",
    "locale/en-US/fridica-scholar.ftl",
)


def build():
    ElementTree.parse(ROOT / "panel.xhtml")
    application = loads((ROOT / "manifest.json").read_text())["applications"]["zotero"]
    updates = loads((ROOT / "updates.json").read_text())["addons"]
    if application["id"] not in updates or not application["update_url"].startswith(
        "https://"
    ):
        raise ValueError("Zotero requires a matching update manifest served over HTTPS")
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(OUTPUT, "w") as archive:
        for path in FILES:
            info = ZipInfo(path)
            info.create_system = 3  # Use Unix metadata on every build host.
            info.external_attr = 0o100644 << 16
            archive.writestr(info, (ROOT / path).read_bytes())
    print(OUTPUT)


if __name__ == "__main__":
    build()
