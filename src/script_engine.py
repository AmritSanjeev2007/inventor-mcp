"""Runs one agent-written script against Inventor as a single transaction.

The script sees `cad` (src/script_api.py), `inv`, `app`, `tg` and `math`. Only what
it prints, or assigns to `result`, goes back to the caller.

The checks here stop accidents (closing documents, touching files, endless
loops). They are NOT a security boundary: the script runs inside the server
process and holds live COM objects, so do not run scripts you do not trust.
"""

import ast
import builtins
import contextlib
import json
import math
import sys
import time
import traceback

SCRIPT_NAME = "<script>"
DEFAULT_TIMEOUT_S = 60
MAX_TIMEOUT_S = 600
DEFAULT_OUTPUT_CHARS = 6000
MAX_OUTPUT_CHARS = 40000

ALLOWED_IMPORTS = {
    "bisect", "collections", "dataclasses", "datetime", "enum", "fractions",
    "functools", "heapq", "itertools", "json", "math", "operator", "random",
    "re", "statistics", "string", "textwrap", "typing",
}
_BLOCKED_BUILTINS = {
    "open", "eval", "exec", "compile", "input", "breakpoint", "exit", "quit",
    "globals", "locals", "vars", "help", "__import__",
}
# Closing a document inside the transaction makes rollback impossible.
_BLOCKED_ATTRS = {
    "Close": "use cad.close(), which closes after the script has succeeded",
    "CloseAll": "it would close documents the script did not create",
    "Quit": "it would shut Inventor down",
}


class ScriptRejected(Exception):
    def __init__(self, message: str, line: int | None = None):
        super().__init__(message)
        self.line = line


class ScriptTimeout(BaseException):
    """BaseException, so a script's own `except Exception` does not swallow it."""


def check_script(code: str):
    """Parse and vet a script. Raises ScriptRejected; returns the code object."""
    try:
        tree = ast.parse(code, SCRIPT_NAME)
    except SyntaxError as e:
        raise ScriptRejected(f"SyntaxError: {e.msg}", e.lineno) from None
    except ValueError as e:
        raise ScriptRejected(str(e)) from None

    for node in ast.walk(tree):
        line = getattr(node, "lineno", None)
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or "."]
        else:
            names = []
        for name in names:
            if name.split(".")[0] not in ALLOWED_IMPORTS:
                raise ScriptRejected(
                    f"import of '{name}' is not allowed. Allowed: "
                    + ", ".join(sorted(ALLOWED_IMPORTS)), line)

        if isinstance(node, ast.Attribute):
            if node.attr.startswith("__") and node.attr.endswith("__"):
                raise ScriptRejected(f"access to '{node.attr}' is not allowed", line)
            if node.attr in _BLOCKED_ATTRS:
                raise ScriptRejected(
                    f".{node.attr} is not allowed: {_BLOCKED_ATTRS[node.attr]}", line)
        elif isinstance(node, ast.Name) and node.id in _BLOCKED_BUILTINS:
            raise ScriptRejected(f"'{node.id}' is not available in scripts", line)
        elif isinstance(node, ast.ExceptHandler):
            caught = node.type.elts if isinstance(node.type, ast.Tuple) else [node.type]
            if any(c is None or (isinstance(c, ast.Name) and c.id == "BaseException")
                   for c in caught):
                raise ScriptRejected(
                    "catch Exception (or something narrower), not everything: "
                    "a bare except would also swallow the time limit", line)
    return compile(tree, SCRIPT_NAME, "exec")


def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level or name.split(".")[0] not in ALLOWED_IMPORTS:
        raise ImportError(f"import of '{name}' is not allowed in scripts")
    return builtins.__import__(name, globals, locals, fromlist, level)


class _CappedOutput:
    """Keeps the first `limit` characters and counts the rest."""

    def __init__(self, limit: int):
        self.limit, self.size, self.dropped, self._parts = limit, 0, 0, []

    def write(self, text: str) -> int:
        keep = text[: max(0, self.limit - self.size)]
        if keep:
            self._parts.append(keep)
        self.size += len(keep)
        self.dropped += len(text) - len(keep)
        return len(text)

    def flush(self):
        pass

    def text(self) -> str:
        return "".join(self._parts).rstrip()


@contextlib.contextmanager
def _deadline(seconds: float):
    """Raise ScriptTimeout in script code once time is up.

    Checked between script lines, so it cannot interrupt a COM call in progress.
    """
    end = time.monotonic() + seconds

    def tracer(frame, event, arg):
        if frame.f_code.co_filename != SCRIPT_NAME:
            return None
        if time.monotonic() > end:
            raise ScriptTimeout(f"script exceeded its {seconds:g} s limit")
        return tracer

    previous = sys.gettrace()
    sys.settrace(tracer)
    try:
        yield
    finally:
        sys.settrace(previous)


def _jsonable(value):
    to_dict = getattr(type(value), "to_dict", None)
    if to_dict is not None:
        return to_dict(value)
    if isinstance(value, (set, frozenset)):
        return list(value)
    return str(value)


def _plain(value):
    """Convert keys json cannot handle; everything else goes through _jsonable."""
    if isinstance(value, dict):
        return {k if isinstance(k, (str, int, float, bool)) or k is None else str(k):
                _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, float):
        return round(value, 6) if math.isfinite(value) else str(value)
    return value


def _describe_error(exc: BaseException, code: str) -> dict:
    if isinstance(exc, ScriptRejected):
        info, line = {"type": "Rejected", "message": str(exc)}, exc.line
    else:
        frames = traceback.extract_tb(exc.__traceback__)
        info = {"type": type(exc).__name__, "message": str(exc)}
        # The deepest script frame is the line to fix, whichever function it is in.
        index = max((i for i, f in enumerate(frames) if f.filename == SCRIPT_NAME),
                    default=None)
        line = frames[index].lineno if index is not None else None
        if isinstance(exc, ScriptTimeout):
            info["type"] = "Timeout"
        elif index is not None and index + 1 < len(frames):
            info["raised_in"] = frames[index + 1].name
    if line:
        info["line"] = line
        lines = code.splitlines()
        if line <= len(lines):
            info["code"] = lines[line - 1].strip()[:200]
    return info


def run(inv, make_api, code: str, timeout_s: float = DEFAULT_TIMEOUT_S,
        max_output: int = DEFAULT_OUTPUT_CHARS) -> dict:
    """Run a script and return the reply as a dict.

    make_api(inv) builds the `cad` object. It must offer begin(), commit() and
    rollback(); see ScriptAPI.
    """
    timeout_s = min(max(float(timeout_s), 1), MAX_TIMEOUT_S)
    max_output = min(max(int(max_output), 200), MAX_OUTPUT_CHARS)
    try:
        compiled = check_script(code)
    except ScriptRejected as e:
        return {"ok": False, "error": _describe_error(e, code),
                "model": "not touched: the script was never started"}

    out = _CappedOutput(max_output)

    def script_print(*args, sep=" ", end="\n", file=None, flush=False):
        out.write((" " if sep is None else sep).join(str(a) for a in args)
                  + ("\n" if end is None else end))

    allowed = {k: v for k, v in vars(builtins).items() if k not in _BLOCKED_BUILTINS}
    allowed["__import__"] = _safe_import
    allowed["print"] = script_print

    reply: dict = {}
    with inv.quiet():
        cad = make_api(inv)
        namespace = {
            "__builtins__": allowed, "__name__": "__script__",
            "cad": cad, "inv": inv, "app": inv.app,
            "tg": inv.app.TransientGeometry, "math": math,
        }
        cad.begin()
        try:
            with contextlib.redirect_stdout(out), _deadline(timeout_s):
                exec(compiled, namespace)
            text = None
            if namespace.get("result") is not None:
                value = _plain(namespace["result"])
                text = json.dumps(value, default=_jsonable, ensure_ascii=False)
        except (Exception, ScriptTimeout, SystemExit, KeyboardInterrupt) as e:
            reply = {"ok": False, "error": _describe_error(e, code)}
            reply["model"] = cad.rollback()
        else:
            reply = {"ok": True}
            if text is not None:
                if len(text) <= max_output:
                    reply["result"] = json.loads(text)
                else:
                    reply["result"] = text[:max_output]
                    reply["result_truncated"] = (
                        f"first {max_output} of {len(text)} characters. "
                        "The model changes were kept; return less, or raise max_output.")
            notes = cad.commit()
            if notes:
                reply["notes"] = notes
        if out.text():
            reply["printed"] = out.text()
        if out.dropped:
            reply["printed_truncated"] = f"{out.dropped} more characters dropped"
        if cad.files_written:
            reply["files_written"] = cad.files_written
            if not reply["ok"]:
                reply["files_note"] = "files on disk are not rolled back"
    return reply
