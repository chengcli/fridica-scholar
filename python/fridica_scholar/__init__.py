"""Discover literature and optionally connect to a shared Scholar library.

Use Library with SCHOLAR_URL and SCHOLAR_LIBRARY_TOKEN for private records.
Set ADS_TOKEN or ALPHAXIV_TOKEN for discovery. The discovery
functions release the GIL during requests and raise RuntimeError on failure.
"""

import json
import sys
from collections.abc import Sequence
from typing import Any

from . import _native
from .library import Library, LibraryError

__all__ = [
    "Library",
    "LibraryError",
    "call",
    "citations",
    "export",
    "main",
    "references",
    "resolve",
    "search",
]


def search(query: str, provider: str = "all", limit: int = 10) -> dict[str, Any]:
    """Return deduplicated papers and provider warnings in a dictionary.

    Choose "ads", "alphaxiv", or "all" for the configured providers.
    Set limit between 1 and 100.
    """
    return json.loads(_native.search(query, provider, limit))


def resolve(identifier: str) -> dict[str, Any]:
    """Look up a paper in ADS by bibcode, DOI, or arXiv ID."""
    return json.loads(_native.resolve(identifier))


def citations(identifier: str, limit: int = 20) -> dict[str, Any]:
    """Return ADS records for papers that cite the identified work."""
    return json.loads(_native.citations(identifier, limit))


def references(identifier: str, limit: int = 20) -> dict[str, Any]:
    """Return ADS records cited by the identified work."""
    return json.loads(_native.references(identifier, limit))


def export(bibcodes: Sequence[str], format: str = "bibtex") -> str:
    """Export a sequence of ADS bibcodes as a formatted bibliography."""
    return json.loads(_native.export(bibcodes, format))


def call(provider: str, name: str, arguments: dict[str, Any]) -> Any:
    """Invoke a provider tool with JSON arguments and return its native result.

    ADS library management tools can modify your online library.
    """
    if not isinstance(arguments, dict):
        raise TypeError("arguments must be a dictionary")
    return json.loads(_native.call(provider, name, json.dumps(arguments, allow_nan=False)))


def main() -> int:
    """Run the Scholar CLI with the current process arguments."""
    from . import semantic

    args = sys.argv[1:]
    for command in ("web", "query-encoder"):
        if args[:1] == [command] or args == ["help", command]:
            if command == "web":
                from .website import main as entry
            else:
                from .query_encoder import main as entry
            return entry(args[1:] if args[0] == command else ["--help"])
    if args[:1] == ["enrich"] or args == ["help", "enrich"]:
        from . import enrichment_cli

        return enrichment_cli.main(args[1:] if args[0] == "enrich" else ["--help"])
    if args[:1] == ["profile"] or args == ["help", "profile"]:
        from . import profile_cli

        return profile_cli.main(args[1:] if args[0] == "profile" else ["--help"])
    if args and args[0] in semantic.COMMANDS:
        return semantic.main(args)
    if len(args) == 2 and args[0] == "help" and args[1] in semantic.COMMANDS:
        return semantic.main([args[1], "--help"])
    result = _native.main(sys.argv)
    if args in (["--help"], ["-h"], ["help"]):
        print("\nLocal website\n  web               Search papers and manage processing")
        print("  query-encoder     Encode text queries over a private standard I/O stream")
        print("\nCurator commands\n  enrich            Review and apply DOI evidence")
        print("  profile           Build research profiles in resumable steps")
        print("\nArticle commands")
        for name, description in semantic.COMMANDS.items():
            print(f"  {name:17} {description}")
    return result
