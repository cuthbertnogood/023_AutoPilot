"""JSON/text that stays valid UTF-8 when APFS names contain lone surrogates."""

from __future__ import annotations

import json
from typing import Any


def utf8_text(s: str) -> str:
    """Keep valid Unicode; lone surrogates become ``\\udxxx`` so files stay UTF-8."""
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-8", "backslashreplace").decode("utf-8")


def utf8_bytes(s: str) -> bytes:
    return s.encode("utf-8", "surrogatepass")


def dumps(
    obj: Any,
    *,
    ensure_ascii: bool = False,
    indent: int | None = None,
    sort_keys: bool = False,
    separators: tuple[str, str] | None = None,
) -> str:
    """``json.dumps`` as UTF-8 text. Surrogate paths fall back to ASCII ``\\udxxx``."""
    kwargs: dict[str, Any] = {"ensure_ascii": ensure_ascii, "sort_keys": sort_keys}
    if indent is not None:
        kwargs["indent"] = indent
    if separators is not None:
        kwargs["separators"] = separators
    try:
        text = json.dumps(obj, **kwargs)
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        kwargs["ensure_ascii"] = True
        return json.dumps(obj, **kwargs)
