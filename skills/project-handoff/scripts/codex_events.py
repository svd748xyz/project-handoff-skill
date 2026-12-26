"""Recognize a small literal subset of Codex tool envelopes without evaluating source."""

from __future__ import annotations

import json
import re
from typing import Any

# Accept a single direct result or a single named result emitted unchanged.
_WRAPPER = re.compile(
    r"\s*(?://\s*@exec:[^\r\n]*\r?\n\s*)?"
    r"(?:text\(\s*|(?:const|let|var)\s+(?P<var>[a-zA-Z_$][\w$]*)\s*=\s*)"
    r"await\s+tools\.(?P<name>exec_command|write_stdin)\(\s*(?P<args>\{.*\})\s*\)"
    r"(?(var)\s*;\s*text\(\s*(?P=var)\s*\)|\s*\))\s*;?\s*", re.DOTALL
)
_KEY = re.compile(r'\s*(?:"([a-zA-Z_]\w*)"|([a-zA-Z_]\w*))\s*:\s*')
_DECODER = json.JSONDecoder()
_CELL = re.compile(r"^Script running with cell ID ([\w:.-]+)")
_HEADER = re.compile(r"^Script completed\s+Wall time: [^\r\n]+\r?\nOutput:\s*")
_SESSION = re.compile(r"(?im)^Process running with session ID (\d+)\b")


def literal_call(source: Any) -> tuple[str, dict[str, Any]] | None:
    if not isinstance(source, str):
        return None
    match = _WRAPPER.fullmatch(source)
    if not match:
        return None
    raw = match["args"][1:-1].strip()
    args: dict[str, Any] = {}
    while raw:
        key_match = _KEY.match(raw)
        if not key_match:
            return None
        key = key_match[1] or key_match[2]
        if key in args:
            return None
        raw = raw[key_match.end():]
        if raw.startswith(("'", "`")):
            # Bare single-quoted or template literals only. Never resolve interpolation.
            end = raw.find(raw[0], 1)
            if end < 0 or "\\" in raw[1:end] or "${" in raw[1:end]:
                return None
            value: Any = raw[1:end]
            offset = end + 1
        else:
            try:
                value, offset = _DECODER.raw_decode(raw)
            except (ValueError, RecursionError):
                return None
            if not isinstance(value, (str, int, bool)) and value is not None:
                return None
        args[key] = value
        raw = raw[offset:].strip()
        if raw and not raw.startswith(","):
            return None
        raw = raw[1:].strip()
    name = match["name"]
    if name == "exec_command" and not isinstance(args.get("cmd"), str):
        return None
    return name, args


def _payload(output: Any) -> Any:
    if isinstance(output, list):
        if not all(isinstance(item, dict) and isinstance(item.get("text"), str) for item in output):
            return None
        output = "\n".join(item["text"] for item in output)
    if isinstance(output, str):
        if _CELL.match(output):
            return output
        output = _HEADER.sub("", output, count=1).strip()
        try:
            return json.loads(output)
        except (ValueError, RecursionError):
            return output
    return output


def result(output: Any, *, wrapped: bool) -> tuple[str, str | None, int | None]:
    """Return text, pending handle and exit status for one unambiguous result."""
    data = _payload(output)
    if isinstance(data, dict):
        body = data.get("output", "")
        text = body if isinstance(body, str) else ""
        if type(data.get("session_id")) is int and data.get("exit_code") is None:
            return text, "session:" + str(data["session_id"]), None
        if type(data.get("exit_code")) is int and data.get("session_id") is None:
            return text, None, data["exit_code"]
        return text, None, None
    if isinstance(data, str):
        cell = _CELL.match(data)
        if cell and wrapped:
            return "", "cell:" + cell[1], None
        if not wrapped:
            session = _SESSION.search(data)
            if session:
                return data, "session:" + session[1], None
            match = re.search(
                r"(?im)^(?:(?:Process|Command) exited with code |Exit code:\s*)(-?\d+)\b",
                data.split("\nOutput:", 1)[0],
            )
            return data, None, int(match[1]) if match else None
    return "", None, None
