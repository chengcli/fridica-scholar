"""Check Scholar versions, select a release tag or prepare a disposable build checkout."""

import argparse
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

CRATES = {
    "fridica-scholar": Path("Cargo.toml"),
    "fridica-scholar-python": Path("crates/python/Cargo.toml"),
}
LOCK = Path("Cargo.lock")
PLUGIN = Path("plugins/zotero/manifest.json")
NUMBER = r"(?:0|[1-9][0-9]*)"
VERSION = re.compile(rf"{NUMBER}\.{NUMBER}\.{NUMBER}")


def parts(version):
    if not VERSION.fullmatch(version):
        raise ValueError(f"invalid release version {version!r}")
    return tuple(map(int, version.split(".")))


def check(files):
    version = json.loads(files[PLUGIN])["version"]
    parts(version)
    packages = tomllib.loads(files[LOCK])["package"]
    for name, path in CRATES.items():
        crate = tomllib.loads(files[path])["package"]
        if crate["name"] != name or crate["version"] != version:
            raise ValueError(f"{path} must declare {name} at {version}")
        locked = [pkg["version"] for pkg in packages if pkg["name"] == name]
        if locked != [version]:
            raise ValueError(f"{LOCK} must contain exactly one {name} at {version}")
    return version


def next_tag(current, labels, tags):
    bumps = {"release:major", "release:minor", "release:patch"}
    selected = bumps.intersection(label["name"] for label in labels)
    if len(selected) > 1:
        raise ValueError("multiple release labels found")
    versions = [parts(t[1:]) for t in tags if t.startswith("v") and VERSION.fullmatch(t[1:])]
    if not versions:
        return "v" + current
    major, minor, patch = max(versions)
    if "release:major" in selected:
        bump = (major + 1, 0, 0)
    elif "release:minor" in selected:
        bump = (major, minor + 1, 0)
    else:
        bump = (major, minor, patch + 1)
    return "v" + ".".join(map(str, max(parts(current), bump)))


def prepare(files, current, tag):
    if not tag.startswith("v") or parts(tag[1:]) < parts(current):
        raise ValueError(f"expected a release tag at or above v{current}")
    version = tag[1:]
    if version == current:
        return current

    # Replace only the literal inside the package's version field. Verify
    # every edit before writing so unexpected layouts fail without partial changes.
    updated = files.copy()
    for name, path in CRATES.items():
        for target in (path, LOCK):
            header = r"\[\[package\]\]" if target == LOCK else r"\[package\]"
            pattern = (
                rf'(?m)(^{header}\s+name\s*=\s*"{name}"\s+version\s*=\s*")'
                rf'{re.escape(current)}"'
            )
            updated[target], count = re.subn(pattern, rf'\g<1>{version}"', updated[target])
            if count != 1:
                raise ValueError(f"cannot locate the {name} version in {target}")
    updated[PLUGIN], count = re.subn(
        rf'("version"\s*:\s*"){re.escape(current)}"', rf'\g<1>{version}"', files[PLUGIN]
    )
    if count != 1 or check(updated) != version:
        raise ValueError("could not prepare consistent release versions")
    for path, text in updated.items():
        path.write_bytes(text.encode())
    return version


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    commands.add_parser("next")
    commands.add_parser("prepare").add_argument("tag")
    args = parser.parse_args()

    files = {path: path.read_bytes().decode() for path in (*CRATES.values(), LOCK, PLUGIN)}
    current = check(files)
    if args.command == "next":
        tags = subprocess.check_output(["git", "tag", "--list", "v*"], text=True)
        print(next_tag(current, json.loads(os.environ.get("LABELS_JSON", "[]")), tags.splitlines()))
    elif args.command == "prepare":
        print(prepare(files, current, args.tag))
    else:
        print(current)


if __name__ == "__main__":
    try:
        main()
    except (KeyError, ValueError) as error:
        raise SystemExit(str(error)) from None
