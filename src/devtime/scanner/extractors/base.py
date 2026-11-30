"""Shared signal model for extractors (Builder Edition, Chapter 8).

A signal is a small extracted fact. It does not have to be perfect, but it must
be typed.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from typing import Any

from devtime.scanner.file_walker import WalkedFile


@dataclass
class Signal:
    kind: str
    name: str | None
    file_rel_path: str
    value: str | None = None
    start_line: int | None = None
    end_line: int | None = None
    confidence: float = 0.5
    metadata: dict[str, Any] = field(default_factory=dict)


def signal(
    kind: str,
    *,
    name: str | None = None,
    file: WalkedFile,
    value: str | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    confidence: float = 0.5,
    metadata: dict[str, Any] | None = None,
) -> Signal:
    return Signal(
        kind=kind,
        name=name,
        file_rel_path=file.rel_path,
        value=value,
        start_line=start_line,
        end_line=end_line,
        confidence=confidence,
        metadata=metadata or {},
    )


def read_text(file: WalkedFile) -> str:
    try:
        return file.path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _blank(segment: str) -> str:
    return "".join("\n" if c == "\n" else " " for c in segment)


def code_only(text: str, language: str) -> str:
    """Blank out comments and string literals, keeping executable code.

    Behavior evidence must come from code that runs. A call named in a comment,
    a docstring, an error message, or a detector's own search pattern is not a
    call (v0.7.0: DevTime scanning its own repository found the literal
    "stripe.Webhook.construct_event" inside its Python extractor and reported
    signature verification as SUPPORTED).

    Output has the same length and the same newlines as the input, so offsets
    and line numbers still map to the original file.

    This is a small lexer, not a parser. It errs toward hiding text: code inside
    template-literal interpolations is blanked too, which can hide evidence but
    never invents it.
    """
    python = language == "python"
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        two = text[i : i + 2]
        # Comments.
        if (python and ch == "#") or (not python and two == "//"):
            end = text.find("\n", i)
            end = n if end == -1 else end
            out.append(_blank(text[i:end]))
            i = end
            continue
        if not python and two == "/*":
            end = text.find("*/", i + 2)
            end = n if end == -1 else end + 2
            out.append(_blank(text[i:end]))
            i = end
            continue
        # Strings.
        if ch in "'\"" or (not python and ch == "`"):
            quote = ch
            if python and text[i : i + 3] in ('"""', "'''"):
                quote = text[i : i + 3]
            j = i + len(quote)
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text.startswith(quote, j):
                    j += len(quote)
                    break
                if len(quote) == 1 and quote != "`" and text[j] == "\n":
                    break  # unterminated single-line string
                j += 1
            j = min(j, n)
            out.append(_blank(text[i:j]))
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def line_locator(text: str):
    """A function mapping a character offset in ``text`` to its 1-based line.

    Built once per file. Counting newlines from the start for every signal is
    quadratic on a large file (a 400 KB bundle spent half its time there).
    """
    starts = [m.end() for m in re.finditer("\n", text)]
    return lambda offset: bisect.bisect_right(starts, offset) + 1


_CLOSERS = {"(": ")", "[": "]", "{": "}"}


def balanced_end(code: str, open_idx: int, limit: int = 4000) -> int:
    """Index of the bracket that closes the one at ``open_idx``, or -1.

    ``code`` must be ``code_only`` output, so brackets inside strings and
    comments cannot unbalance the walk. Gives up after ``limit`` characters.
    """
    opener = code[open_idx]
    closer = _CLOSERS[opener]
    depth = 0
    end = min(len(code), open_idx + limit)
    for i in range(open_idx, end):
        ch = code[i]
        if ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return i
    return -1


def split_top_level(code: str, raw: str | None = None) -> list[tuple[int, int]]:
    """Spans of the comma-separated items at nesting depth 0, trimmed.

    ``code`` must be ``code_only`` output. Because ``code_only`` preserves
    offsets, the same spans slice the original text. Pass that original as
    ``raw``: a string-literal argument is blank in ``code``, and trimming it
    there would drop it and shift every argument after it.
    """
    text = code if raw is None else raw
    spans: list[tuple[int, int]] = []
    depth = 0
    start = 0
    for i, ch in enumerate(code):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            spans.append((start, i))
            start = i + 1
    spans.append((start, len(code)))
    out: list[tuple[int, int]] = []
    for s, e in spans:
        while s < e and text[s].isspace():
            s += 1
        while e > s and text[e - 1].isspace():
            e -= 1
        if s < e:
            out.append((s, e))
    return out


_PLACEHOLDER_RE = re.compile(r"^\{([^{}]+)\}$")


def path_segments(path: str, *, template: bool = False) -> list[list[str]]:
    """Split a route path into typed segments (v0.8.0).

    Each segment is ``[type, text]`` (lists, so the result is JSON-friendly):
      lit    a literal segment, e.g. "admin"
      param  a path parameter: ":id", "{item_id}", "[slug]", "<int:id>"
      expr   a value computed at runtime, e.g. "settings.API_V1_STR"

    With ``template=True`` the path came from an f-string or template literal,
    so a ``{...}`` segment is an expression, not a path parameter.
    """
    out: list[list[str]] = []
    for seg in (path or "").replace("\\", "/").split("/"):
        seg = seg.strip()
        if not seg:
            continue
        holder = _PLACEHOLDER_RE.match(seg)
        if template and "{" in seg:
            out.append(["expr", holder.group(1).strip() if holder else seg])
        elif seg.startswith(":") or seg.startswith("[") or seg.startswith("<") or holder:
            out.append(["param", seg])
        else:
            out.append(["lit", seg])
    return out


def classify_jwt_purpose(text: str, rel_path: str) -> str:
    """Classify what a JWT is used for (Trust Repair v0.0.6).

    Returns "access", "invitation", or "unclear". Invitation/verification tokens
    are not access tokens and must not be claimed as such.
    """
    hay = (text + " " + rel_path).lower()
    access_signals = (
        "access token", "accesstoken", "access_token", "bearer", "authorization",
        "login", "signin", "sign-in", "refresh token", "refresh_token",
        "req.cookies", "set-cookie", "auth middleware", "current_user",
        "get_current_user",
    )
    invitation_signals = (
        "invite", "invitation", "verify email", "verify-email", "email_verification",
        "password reset", "password-reset", "reset_token", "magic link", "magic-link",
        "one-time", "onetime",
    )
    has_access = any(s in hay for s in access_signals)
    has_invite = any(s in hay for s in invitation_signals)
    if has_access and not has_invite:
        return "access"
    if has_invite and not has_access:
        return "invitation"
    if has_access and has_invite:
        return "access"  # an access path that also issues invites still does access auth
    return "unclear"
