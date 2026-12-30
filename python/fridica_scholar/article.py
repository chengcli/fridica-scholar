"""Produce and validate local Scholar article bundles. No database access."""

import hashlib
import io
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from importlib.resources import as_file, files
from pathlib import Path
from threading import Event

_PARSE_TIMEOUT = 1800
_MAX_FILE = 16 * 1024 * 1024
_MAX_BYTES = 512 * 1024 * 1024
_MAX_PAGES = 1000
_MAX_BLOCKS = 50_000
_INPUTS = ("document.schema.json", "receipt.schema.json", "parse-pdf.md", "scholar_pdf.py")


class ArticleError(ValueError):
    """The producer or bundle failed admission."""


class ProviderFailure(ArticleError):
    """The agent CLI gave up on one request without saying why."""


class ProviderUnavailable(ArticleError):
    """The agent CLI refuses all work for now, such as a usage limit or a lost sign-in."""


class MissingPDFSupport(ArticleError):
    """The local runtime cannot validate article bundles."""


def _require(test, message):
    if not test:
        raise ArticleError(message)


def _resource(name):
    return files("fridica_scholar").joinpath("p4").joinpath(name).read_bytes()


def _read(path, limit):
    # Open only regular, unaliased files. Never block on a producer-created FIFO.
    info = path.lstat()
    _require(
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Expected a regular file without links"
    )
    _require(0 < info.st_size <= limit, "Empty file or article byte limit exceeded")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        _require(
            os.path.samestat(info, os.fstat(stream.fileno())), "File changed during validation"
        )
        data = stream.read(info.st_size + 1)
    _require(len(data) == info.st_size, "File changed during validation")
    return data


def _directory(path, allowed):
    _require(stat.S_ISDIR(path.lstat().st_mode), "Expected a directory without links")
    for entry in path.iterdir():
        # Finder can add metadata while browsing a bundle. Never open or copy it.
        if entry.name == ".DS_Store":
            info = entry.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                continue
        _require(
            entry.name in allowed and not entry.is_symlink(), "Unexpected file or link in bundle"
        )


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _number(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite number")
    return number


def _document(data, name):
    from jsonschema import Draft202012Validator

    try:
        obj = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_object,
            parse_constant=_number,
            parse_float=_number,
        )
        # Reject escaped lone surrogates and NUL before persistence in PostgreSQL.
        _require(
            b"\\u0000" not in json.dumps(obj, ensure_ascii=False).encode(), "Invalid JSON text"
        )
        validator = Draft202012Validator(json.loads(_resource(name + ".schema.json")))
        error = next(validator.iter_errors(obj), None)
    except (ValueError, RecursionError, OverflowError):
        raise ArticleError(f"Invalid {name} JSON") from None
    if error:
        raise ArticleError(f"Invalid {name} schema at {error.json_path}")
    return obj


def _pdf(data):
    import pymupdf

    try:
        with pymupdf.open(stream=data, filetype="pdf") as pdf:
            _require(pdf.is_pdf and not pdf.needs_pass, "Invalid or encrypted source PDF")
            _require(0 < pdf.page_count <= _MAX_PAGES, "Source PDF page count outside limits")
            return [(page.rect.width, page.rect.height) for page in pdf]
    except ArticleError:
        raise
    except (RuntimeError, ValueError, OSError, OverflowError):
        raise ArticleError("Could not inspect source PDF") from None


def _image(data, page):
    from PIL import Image

    raster = page["raster"]
    w, h = raster["width_px"], raster["height_px"]
    _require(w * h <= 32_000_000, "Page exceeds pixel limit")
    width, height = page["width_pt"], page["height_pt"]
    _require(abs(w * height - h * width) <= max(width, height), "Wrong page aspect ratio")
    _require(hashlib.sha256(data).hexdigest() == raster["sha256"], "Page PNG digest mismatch")
    try:
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            _require(image.size == (w, h), "Page PNG size mismatch")
            _require(
                image.mode == "RGB" and "transparency" not in image.info and not image.is_animated,
                "Expected an opaque RGB page PNG",
            )
            image.verify()
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            image.load()
    except ArticleError:
        raise
    except (Image.DecompressionBombError, OSError, ValueError, SyntaxError, EOFError):
        raise ArticleError("Invalid page PNG") from None


def _table(content, issues):
    rows, columns = content["rows"], content["columns"]
    _require(rows * columns <= 1_000_000, "Table exceeds grid limit")
    occupied = bytearray(int(rows * columns))
    for cell in content["cells"]:
        r, c = int(cell["row"]) - 1, int(cell["column"]) - 1
        end = r + int(cell.get("row_span", 1))
        span = int(cell.get("column_span", 1))
        _require(end <= rows and c + span <= columns, "Cell outside table grid")
        _require(
            cell["text"] is not None or {"unreadable", "table"}.intersection(issues),
            "Unreadable table cell without issue",
        )
        for row in range(r, end):
            start = row * int(columns) + c
            _require(1 not in occupied[start : start + span], "Overlapping table cells")
            occupied[start : start + span] = b"\x01" * span
    _require(0 not in occupied, "Incomplete table grid")


def _blocks(page, previous):
    for ordinal, block in enumerate(page["blocks"], 1):
        ident = block["id"]
        _require(ident == f"p{page['number']}b{ordinal}", "Invalid block order")
        left, top, right, bottom = block["bbox_pt"]
        _require(
            left < right <= page["width_pt"] and top < bottom <= page["height_pt"],
            f"Invalid bounding box for {ident}",
        )
        issues = block["issues"]
        _require(set(issues).issubset(page["issues"]), "Missing page issue")
        content = block["content"]
        kind = content["kind"]
        if "continues" in block:
            _require(previous.pop(block["continues"], None) == kind, "Invalid block continuation")
        previous[ident] = kind
        if kind == "table":
            _table(content, issues)
        elif kind == "equation":
            _require(
                "math" in issues
                or all((content[k] or "").strip() for k in ("text", "latex"))
                or (block.get("attributes") and content["text"] is None and content["latex"] is None),
                "Missing equation transcription without math issue",
            )
        elif kind == "text" and "[unreadable]" in content["text"]:
            _require("unreadable" in issues, "Unreadable text without issue")


def _attributes(doc, data):
    # Share source-ID, provenance and equation quarantine rules with PostgreSQL
    # admission. Ordinary bundles need no second copy of the manifest.
    if any("attributes" in b for page in doc["pages"] for b in page["blocks"]):
        from . import _native

        _require(_native.validate_attributes(data), "Invalid attribute evidence")


def _validate(root, source, destination=None):
    _directory(root, {"out", "receipt.json", "input.pdf", "scratch", *_INPUTS})
    receipt_data = _read(root / "receipt.json", 64 * 1024)
    receipt = _document(receipt_data, "receipt")
    _require(receipt["status"] != "failed", "PDF producer reported failure")
    out = root / "out"
    _directory(out, {"document.json", "pages"})
    data = _read(out / "document.json", _MAX_FILE)
    _require(
        hashlib.sha256(data).hexdigest() == receipt["manifest_sha256"], "Manifest digest mismatch"
    )
    doc = _document(data, "document")
    pages = doc["pages"]
    _require(
        len(pages) == receipt["page_count"] == doc["page_count"] <= _MAX_PAGES,
        "Invalid article page count",
    )
    _require(0 < sum(len(p["blocks"]) for p in pages) <= _MAX_BLOCKS, "Invalid article block count")
    _attributes(doc, data)
    partial = any(p["state"] in ("partial", "failed") for p in pages)
    _require(
        receipt["status"] == ("partial" if partial else "complete")
        and ("page" in receipt["errors"] if partial else not receipt["errors"]),
        "Receipt disagrees with page states",
    )
    if source is not None:
        pdf = _read(source, _MAX_BYTES)
        _require(
            hashlib.sha256(pdf).hexdigest() == doc["source_sha256"], "Source PDF digest mismatch"
        )
        sizes = _pdf(pdf)
        _require(len(sizes) == len(pages), "Source PDF page count mismatch")
    names = {f"{i:04d}.png" for i, p in enumerate(pages, 1) if p["raster"]}
    _directory(out / "pages", names)
    if destination:
        (destination / "out/pages").mkdir(parents=True)
        (destination / "receipt.json").write_bytes(receipt_data)
        (destination / "out/document.json").write_bytes(data)
    remaining = _MAX_BYTES - len(data) - len(receipt_data)
    previous = {}
    for i, page in enumerate(pages, 1):
        _require(page["number"] == i, "Invalid page order")
        if source is not None:
            for key, expected in zip(("width_pt", "height_pt"), sizes[i - 1]):
                _require(
                    page[key] is None or math.isclose(page[key], expected, abs_tol=0.01),
                    "Source PDF page dimensions mismatch",
                )
        if page["state"] == "failed":
            continue
        _blocks(page, previous)
        path = f"pages/{i:04d}.png"
        _require(page["raster"]["path"] == path, "Unexpected page PNG path")
        image = _read(out / path, min(_MAX_FILE, remaining))
        _image(image, page)
        remaining -= len(image)
        if destination:
            (destination / "out" / path).write_bytes(image)
    return doc, partial


def validate_bundle(root, *, source=None, allow_partial=False, destination=None) -> dict:
    """Check a local bundle and optionally its original PDF. Return the manifest.

    Use a fresh private temporary directory for destination to retain the verified
    bytes for upload. Discard that directory on any error.
    """
    try:
        doc, partial = _validate(
            Path(root),
            Path(source) if source is not None else None,
            Path(destination) if destination is not None else None,
        )
    except ImportError:
        raise MissingPDFSupport("Install fridica-scholar[pdf] to validate articles") from None
    except OSError:
        raise ArticleError("Missing or unreadable bundle file or source PDF") from None
    _require(allow_partial or not partial, "Partial article requires review")
    if not partial:
        from . import layers

        # A saved bundle can predate the current recovery passes. Check nested
        # content before a complete receipt can replace a warning or be uploaded.
        _require(
            not any(
                layers._unresolved(block, allow_reference_damage=True)
                for page in doc["pages"]
                for block in page["blocks"]
            ),
            "Unresolved content in complete article",
        )
    return doc


def _verified_parse_files(bundle, pdf, status):
    """Identify generated files only when the stored, indexed article matches."""
    _require(status.get("embedding_ready") is True, "Embedding is not ready")
    _directory(bundle, {"out", "receipt.json"})
    # Upload validated PDF geometry on the parser thread. Recheck the exact
    # committed PDF and manifest here without opening PyMuPDF in a second thread.
    doc = validate_bundle(bundle)
    _require(
        hashlib.sha256(_read(pdf, _MAX_BYTES)).hexdigest() == doc["source_sha256"],
        "Source PDF digest mismatch",
    )
    out = bundle / "out"
    manifest = out / "document.json"
    _require(
        doc["source_sha256"] == status.get("source_sha256")
        and hashlib.sha256(_read(manifest, _MAX_FILE)).hexdigest() == status.get("manifest_sha256"),
        "Stored parse does not match the local bundle",
    )
    pages = [out / page["raster"]["path"] for page in doc["pages"]]
    return [*pages, manifest, bundle / "receipt.json"]


def _remaining_parse_files(bundle, status):
    """Resume a recorded cleanup. Pages are removed before the manifest, then the receipt."""
    _require(status.get("embedding_ready") is True, "Embedding is not ready")
    if not os.path.lexists(bundle):
        return []
    _directory(bundle, {"out", "receipt.json"})
    out, receipt = bundle / "out", bundle / "receipt.json"
    manifest, pages = out / "document.json", out / "pages"
    files = []
    if os.path.lexists(receipt):
        info = _document(_read(receipt, 64 * 1024), "receipt")
        _require(
            info["status"] == "complete"
            and not info["errors"]
            and info["manifest_sha256"] == status.get("manifest_sha256"),
            "Stored parse does not match the local receipt",
        )
        files.append(receipt)
    if not os.path.lexists(out):
        return files
    _directory(out, {"pages", "document.json"} if files else {"pages"})
    expected = {}
    if os.path.lexists(manifest):
        raw = _read(manifest, _MAX_FILE)
        _require(
            hashlib.sha256(raw).hexdigest() == status.get("manifest_sha256"),
            "Manifest digest mismatch",
        )
        doc = _document(raw, "document")
        _require(doc["source_sha256"] == status.get("source_sha256"), "Source PDF digest mismatch")
        for i, page in enumerate(doc["pages"], 1):
            name = f"{i:04d}.png"
            raster = page["raster"]
            _require(raster and raster["path"] == f"pages/{name}", "Unexpected page PNG path")
            expected[name] = raster["sha256"]
        files.insert(0, manifest)
    if not os.path.lexists(pages):
        return files
    _directory(pages, expected)
    remaining = []
    for name, digest in expected.items():
        path = pages / name
        if os.path.lexists(path):
            _require(
                hashlib.sha256(_read(path, _MAX_FILE)).hexdigest() == digest,
                "Page PNG digest mismatch",
            )
            remaining.append(path)
    return remaining + files


# Each agent CLI gets a fresh session, no user configuration, memory, subagents
# or web tools, and a sandbox that can write only inside its job directory.
_PROVIDERS = {"codex": "Codex", "claude": "Claude"}
_PROVIDER_ENV = "SCHOLAR_PDF_PROVIDER"
# Pin the defaults so a batch never depends on the account's interactive settings.
_CODEX_MODEL = "gpt-6.3-astra"
_CODEX_EFFORT = "medium"
_CLAUDE_MODEL = ("SCHOLAR_CLAUDE_MODEL", "claude-opus-5-6")
_CLAUDE_EFFORT = ("SCHOLAR_CLAUDE_EFFORT", "medium")
_CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_CLAUDE_TOOLS = "Bash,Read,Write,Edit,Glob,Grep"
_CLAUDE_SETTINGS = {
    "sandbox": {
        "enabled": True,
        "autoAllowBashIfSandboxed": True,
        "allowUnsandboxedCommands": False,
        "failIfUnavailable": True,
    },
    "permissions": {
        "blockReadsOutsideWorkingDirectories": True,
        "blockWritesOutsideWorkingDirectories": True,
    },
    "disableClaudeAiConnectors": True,
}
# Credentials stay in each CLI's own store. Claude needs USER to find its
# macOS Keychain entry. No API key or Scholar token reaches the agent's tools.
_ENVIRONMENT = {
    "codex": ("HOME", "PATH", "CODEX_HOME"),
    "claude": ("HOME", "PATH", "USER", "LOGNAME", "CLAUDE_CONFIG_DIR"),
}
_selected = None


def _provider():
    name = _selected or os.environ.get(_PROVIDER_ENV, "").strip().lower() or "codex"
    _require(name in _PROVIDERS, "Unknown PDF provider. Choose codex or claude")
    return name


def select_provider(name=None) -> str:
    """Choose the agent CLI that receives PDF content for this process.

    None restores the default: SCHOLAR_PDF_PROVIDER when set, otherwise codex.
    """
    global _selected
    _require(name is None or name in _PROVIDERS, "Unknown PDF provider. Choose codex or claude")
    _selected = name
    return _provider()


def provider_label() -> str:
    return _PROVIDERS[_provider()]


def _stopped(reason):
    return ArticleError(f"{provider_label()} PDF extraction {reason}")


# Account and service conditions that no paper can change. Each agent CLI words its own.
_OUTAGE = re.compile(
    r"usage limit|rate limit|limit reached|hit your [\w -]{0,40}limit|quota|credit balance"
    r"|not logged in|/login|authenticat|unauthori[sz]ed|api key|overloaded",
    re.IGNORECASE,
)


def _envelope(reply):
    reply.seek(0)
    data = reply.read(_MAX_FILE + 1)
    try:
        value = json.loads(data) if len(data) <= _MAX_FILE else None
    except (ValueError, RecursionError):
        value = None
    return value if isinstance(value, dict) else {}


def _failure(provider, reply):
    """Name an outage in the CLI's own words. Anything else it printed can echo the article."""
    label, text = _PROVIDERS[provider], None
    try:
        if provider == "claude":
            envelope = _envelope(reply)
            text = envelope.get("result") if envelope.get("is_error") is True else None
        else:
            # Codex ends its transcript with the error that stopped it.
            size = reply.seek(0, os.SEEK_END)
            reply.seek(max(0, size - 8192))
            lines = reply.read().decode("utf-8", "replace").strip().splitlines()
            text = lines[-1][6:] if lines and lines[-1].startswith("ERROR:") else None
    except (OSError, ValueError):
        pass
    if isinstance(text, str) and _OUTAGE.search(text):
        detail = "".join(c for c in " ".join(text.split()) if c.isprintable())[:200]
        return ProviderUnavailable(f"{label} is unavailable: {detail}")
    return ProviderFailure(f"{label} PDF extraction failed")


def _setting(variable, default):
    return os.environ.get(variable, "").strip() or default


def _command(provider, result):
    if provider == "codex":
        return [
            "codex",
            "exec",
            "--model",
            _CODEX_MODEL,
            "--effort",
            _CODEX_EFFORT,
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            "workspace-write",
            "--web-search",
            "disabled",
            "--no-read-memories",
            "--no-subagents",
            "--ignore-user-config",
            "--output-schema",
            f"{result}.schema.json",
            "--output-last-message",
            f"{result}.json",
            "-",
        ]
    model, effort = _setting(*_CLAUDE_MODEL), _setting(*_CLAUDE_EFFORT)
    _require(not model.startswith("-"), "Invalid SCHOLAR_CLAUDE_MODEL")
    _require(effort in _CLAUDE_EFFORTS, "Invalid SCHOLAR_CLAUDE_EFFORT")
    return [
        "claude",
        "--print",
        "--output-format",
        "json",
        "--json-schema",
        _resource(f"{result}.schema.json").decode(),
        "--no-session-persistence",
        "--restricted",
        "--safe-mode",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--permission-mode",
        "dontAsk",
        "--tools",
        _CLAUDE_TOOLS,
        "--allowedTools",
        _CLAUDE_TOOLS,
        "--settings",
        json.dumps(_CLAUDE_SETTINGS),
        "--model",
        model,
        "--effort",
        effort,
    ]


def _capture(job, reply, result):
    """Claude prints one envelope. Save only its schema-checked object, as Codex does."""
    state, path = job / ".claude", job / f"{result}.json"
    try:
        # The CLI can leave its own state folder in the job. It is not article data.
        if state.is_dir() and not state.is_symlink():
            shutil.rmtree(state)
        elif os.path.lexists(state):
            state.unlink()
        envelope = _envelope(reply)
        if envelope.get("is_error") is not False or not isinstance(
            envelope.get("structured_output"), dict
        ):
            raise _failure("claude", reply)
        # A sandboxed tool may have left a link here. Never write through it.
        if os.path.lexists(path):
            path.unlink()
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags, 0o600), "wb") as stream:
            stream.write(json.dumps(envelope["structured_output"]).encode())
    except ArticleError:
        raise
    except (OSError, ValueError, RecursionError):
        raise ProviderFailure("Claude PDF extraction failed") from None


def _usage(provider, stream, prompt_name):
    """Read only final CLI accounting. Never print tool output, paths or provider messages."""
    usage = {}
    outage = False
    if provider == "claude":
        usage = _envelope(stream).get("usage")
    else:
        # One Codex exec turn per pass. Tool events can contain an entire paper.
        size = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, size - 65536))
        for line in reversed(stream.read().splitlines()):
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "turn.completed":
                usage = event.get("usage")
                break
            if event.get("type") == "turn.failed":
                error = event.get("error")
                message = error.get("message") if isinstance(error, dict) else None
                outage = isinstance(message, str) and bool(_OUTAGE.search(message))
                break
    counts = {}
    if isinstance(usage, dict):
        for key in (
            "input_tokens", "cached_input_tokens", "output_tokens",
            "cache_read_input_tokens", "cache_creation_input_tokens",
        ):
            if type(usage.get(key)) is int and 0 <= usage[key] < 2**63:
                counts[key] = usage[key]
    if (
        provider == "codex"
        and "input_tokens" in counts
        and "cached_input_tokens" in counts
        and counts["cached_input_tokens"] <= counts["input_tokens"]
    ):
        counts["uncached_input_tokens"] = counts["input_tokens"] - counts["cached_input_tokens"]
    report = {"provider": provider, "pass": prompt_name, "usage": counts or None}
    with suppress(OSError, ValueError):
        sys.stderr.write("Scholar PDF usage " + json.dumps(report) + "\n")
    return outage


def _execute(job, timeout, *, cancel=None, prompt_name="parse-pdf.md", result="receipt"):
    provider = _provider()
    # Claude answers on stdout. Codex writes its result file and reports errors on stderr.
    with ExitStack() as stack:
        reply = stack.enter_context(tempfile.TemporaryFile())
        claude = provider == "claude"
        measure = os.environ.get("SCHOLAR_PDF_USAGE") == "1"
        command = _command(provider, result)
        stdout = reply if claude else subprocess.DEVNULL
        if measure and not claude:
            command.insert(2, "--json")
            stdout = stack.enter_context(tempfile.TemporaryFile())
        options = {
            "cwd": job,
            "env": {k: os.environ[k] for k in _ENVIRONMENT[provider] if k in os.environ},
            "stdout": stdout,
            "stderr": subprocess.DEVNULL if claude else reply,
        }
        if prompt_name == "parse-pdf.md":
            options["env"]["PYTHONDONTWRITEBYTECODE"] = "1"
        ok = _launch(command, job, timeout, cancel, prompt_name, options)
        if measure:
            outage = False
            with suppress(OSError, ValueError):
                outage = _usage(provider, stdout, prompt_name)
            if not ok and outage:
                raise ProviderUnavailable("Codex is unavailable (provider limit or sign-in)")
        if not ok:
            raise _failure(provider, reply)
        if claude:
            _capture(job, reply, result)


def _launch(command, job, timeout, cancel, prompt_name, options):
    """Return whether the CLI exited cleanly. The caller reads why it did not."""
    try:
        if cancel is None:
            subprocess.run(
                command,
                input=_read(job / prompt_name, 64 * 1024),
                timeout=timeout,
                check=True,
                **options,
            )
            return True

        # A batch interrupt reaches the coordinator, not the worker threads.
        # Read the staged prompt directly so a blocked stdin write cannot delay cancellation.
        if cancel.is_set():
            raise _stopped("cancelled")
        stdin = (job / prompt_name).open("rb") if prompt_name else nullcontext(subprocess.DEVNULL)
        with (
            stdin as prompt,
            subprocess.Popen(
                command, stdin=prompt, start_new_session=os.name == "posix", **options
            ) as process,
        ):
            deadline = time.monotonic() + timeout
            try:
                while process.poll() is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise _stopped("timed out")
                    if cancel.wait(min(remaining, 0.2)):
                        raise _stopped("cancelled")
                return process.returncode == 0
            finally:
                # Stop tool descendants before the coordinator releases the staging directory.
                if os.name == "posix":
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                elif process.returncode is None:
                    process.kill()
    except subprocess.TimeoutExpired:
        raise _stopped("timed out") from None
    except subprocess.CalledProcessError:
        return False
    except OSError:
        if prompt_name is None:
            return False  # Optional local preprocessing failed to start.
        raise ArticleError(f"Could not start the {provider_label()} CLI") from None


def _prepare_draft(job, timeout, cancel):
    """Run only the packaged helper, before the provider can write to the job."""
    if timeout <= 0:
        return
    with tempfile.TemporaryDirectory(dir=job) as tmp:
        work = Path(tmp)
        (work / "scratch").mkdir()
        (work / "out").mkdir()
        # Keep PyMuPDF off worker threads and don't pass credentials or load
        # Python modules from a job. A failed native render leaves no partial draft.
        options = {
            "cwd": work,
            "env": {k: os.environ[k] for k in ("SYSTEMROOT", "TMPDIR", "TEMP") if k in os.environ},
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        helper = files("fridica_scholar").joinpath("p4").joinpath("scholar_pdf.py")
        with as_file(helper) as script:
            command = [sys.executable, "-I", str(script.resolve()), "seed"]
            if not _launch(command, work, timeout, cancel or Event(), None, options):
                return
        for name in ("scratch", "out"):
            (job / name).rmdir()
            (work / name).rename(job / name)


def _run_provider(job, timeout, *, cancel=None, resume=False, sections_only=False):
    """Only subprocesses and byte-level checks run on parser threads."""
    from . import layers

    if not resume:
        _prepare_draft(job, timeout, cancel)
        _execute(job, timeout, cancel=cancel)
    return layers.process(job, timeout, cancel, resume=resume, sections_only=sections_only)


@dataclass(frozen=True)
class _StagedPDF:
    source: Path
    output: Path
    job: Path
    revision: os.stat_result
    digest: bytes

    def publish(self, revision=None):
        _require(
            hashlib.sha256(_read(self.job / "input.pdf", _MAX_BYTES)).digest() == self.digest,
            "Staged PDF changed during extraction",
        )
        with tempfile.TemporaryDirectory(dir=self.output.parent) as clean:
            # Publish only the bytes that passed validation, never the producer tree.
            doc, partial = _validate(self.job, self.source, Path(clean))
            if revision is not None and revision.apply(Path(clean)):
                doc, partial = _validate(Path(clean), self.source)
            current = self.source.lstat()
            _require(
                os.path.samestat(self.revision, current)
                and current.st_mtime_ns == self.revision.st_mtime_ns
                and doc["source_sha256"] == self.digest.hex(),
                "Source PDF changed during extraction",
            )
            _require(not os.path.lexists(self.output), "Choose a new bundle directory")
            Path(clean).rename(self.output)
        _require(not partial, "Partial article saved for review")
        return doc


@contextmanager
def _stage_pdf(source, output, *, allow_provider, expected_sha256):
    """Keep PDF inspection and publication on the caller's thread around extraction."""
    _require(
        allow_provider is True,
        f"Explicit permission is required to send PDF content to {provider_label()}",
    )
    source, output = Path(source), Path(output)
    _require(output.parent.is_dir(), "Bundle parent directory does not exist")
    _require(not os.path.lexists(output), "Choose a new bundle directory")
    try:
        import jsonschema  # noqa: F401  # Check before invoking the provider.
        from PIL import Image  # noqa: F401

        with tempfile.TemporaryDirectory(prefix="scholar-pdf-") as tmp:
            job = Path(tmp)
            (job / "out").mkdir()
            (job / "scratch").mkdir()
            revision = source.lstat()
            data = _read(source, _MAX_BYTES)
            _pdf(data)
            digest = hashlib.sha256(data).digest()
            staged = job / "input.pdf"
            staged.write_bytes(data)
            del data
            staged.chmod(0o400)
            for name in _INPUTS:
                (job / name).write_bytes(_resource(name))
                (job / name).chmod(0o400)
            if expected_sha256 is not None:
                _require(
                    hashlib.sha256(_read(staged, _MAX_BYTES)).hexdigest() == expected_sha256,
                    "Staged PDF does not match the approved batch",
                )
            yield _StagedPDF(source, output, job, revision, digest)
    except ImportError:
        raise ArticleError("Install fridica-scholar[pdf] to parse PDFs") from None
    except OSError:
        raise ArticleError("Could not read the PDF or prepare the bundle directory") from None


def parse_pdf(
    source, output, *, allow_provider=False, timeout=_PARSE_TIMEOUT, expected_sha256=None
) -> dict:
    """Run the selected agent CLI in a fresh, isolated job. Preserve partial results for review."""
    with _stage_pdf(
        source, output, allow_provider=allow_provider, expected_sha256=expected_sha256
    ) as staged:
        return staged.publish(_run_provider(staged.job, timeout))


def repair_pdf(
    source, bundle, output, *, allow_provider=False, timeout=_PARSE_TIMEOUT, sections_only=False
):
    """Revisit a validated partial parse in isolation. Never modify the saved job."""
    _require(
        not Path(output).resolve().is_relative_to(Path(bundle).resolve()),
        "Choose a new directory outside the original bundle",
    )
    with _stage_pdf(
        source, output, allow_provider=allow_provider, expected_sha256=None
    ) as staged:
        _, partial = _validate(Path(bundle), staged.job / "input.pdf", staged.job)
        _require(partial, "Expected a partial bundle for repair")
        return staged.publish(
            _run_provider(staged.job, timeout, resume=True, sections_only=sections_only)
        )
