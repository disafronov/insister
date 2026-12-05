"""JSON Pointer (RFC 6901) helpers used for policy paths."""

from __future__ import annotations

from collections.abc import Sequence


def parse_json_pointer(pointer: str) -> tuple[str, ...]:
    """Parse an RFC 6901 JSON Pointer into reference tokens.

    The empty string denotes the whole document. A non-empty pointer must start
    with ``/``. The tokens ``~1`` and ``~0`` are unescaped to ``/`` and ``~``.
    """
    if pointer == "":
        return ()
    if not pointer.startswith("/"):
        raise ValueError(f"Invalid JSON Pointer {pointer!r}: must be empty or start with '/'")

    raw_tokens = pointer.split("/")[1:]
    tokens: list[str] = []
    for token in raw_tokens:
        # RFC 6901: "~1" decodes to "/", "~0" decodes to "~".
        # "~" must not be followed by anything other than 0/1.
        i = 0
        decoded: list[str] = []
        while i < len(token):
            char = token[i]
            if char == "~":
                if i + 1 >= len(token) or token[i + 1] not in ("0", "1"):
                    raise ValueError(
                        f"Invalid JSON Pointer {pointer!r}: '~' must be escaped as '~0' or '~1'"
                    )
                decoded.append("~" if token[i + 1] == "0" else "/")
                i += 2
                continue
            decoded.append(char)
            i += 1
        tokens.append("".join(decoded))
    return tuple(tokens)


def pointer_tokens_to_string(tokens: Sequence[str]) -> str:
    """Encode tokens back to an RFC 6901 JSON Pointer string."""
    if not tokens:
        return ""
    return "".join("/" + token.replace("~", "~0").replace("/", "~1") for token in tokens)


def is_prefix(prefix: Sequence[str], path: Sequence[str]) -> bool:
    """Return True when ``prefix`` is a token-prefix of ``path``."""
    if len(prefix) > len(path):
        return False
    return list(prefix) == list(path[: len(prefix)])
