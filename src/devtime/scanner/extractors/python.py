"""Python signal extractor (Builder Edition, Chapter 8)."""

from __future__ import annotations

import re

from devtime.scanner.extractors.base import (
    Signal,
    balanced_end,
    classify_jwt_purpose,
    code_only,
    line_locator,
    path_segments,
    read_text,
    signal,
    split_top_level,
)
from devtime.scanner.file_walker import WalkedFile

_IMPORT_RE = re.compile(r"""^\s*(?:from\s+(\w[\w.]*)\s+import|import\s+(\w[\w.]*))""", re.M)

# --- v0.8.0: routes as the application serves them ---------------------------
# Route decorators on ANY receiver (api_router, admin_router, bp, ...); v0.7.0
# only recognized variables named exactly `app` or `router`. Matched on
# code_only() text so a commented-out decorator is not a route.
_ROUTE_RE = re.compile(
    r"^[ \t]*@([A-Za-z_]\w*)\.(get|post|put|patch|delete)[ \t]*\(", re.M
)
_ROUTER_DEF_RE = re.compile(
    r"^[ \t]*([A-Za-z_]\w*)[ \t]*(?::[ \t]*[\w.\[\]]+[ \t]*)?=[ \t]*"
    r"(?:[A-Za-z_]\w*\.)?(APIRouter|FastAPI)[ \t]*\(",
    re.M,
)
_INCLUDE_RE = re.compile(r"\b([A-Za-z_]\w*)\.include_router\s*\(")
_DEPENDS_RE = re.compile(r"\b(Depends|Security)\s*\(")
# `CurrentUser = Annotated[User, Depends(get_current_user)]`, the FastAPI way to
# reuse a dependency. Module level only.
_ALIAS_RE = re.compile(
    r"^([A-Za-z_]\w*)[ \t]*(?::[ \t]*TypeAlias[ \t]*)?=[ \t]*Annotated[ \t]*\[", re.M
)
_DECORATOR_RE = re.compile(r"@[A-Za-z_][\w.]*")
# A stacked decorator that registers another route is not a guard.
_ROUTE_DECORATOR_RE = re.compile(
    r"@\w+\.(?:route|get|post|put|patch|delete|api_route|websocket)\b"
)
_DEF_RE = re.compile(r"(?:async[ \t]+)?def[ \t]+\w+[ \t]*\(")
_FROM_IMPORT_RE = re.compile(
    r"^[ \t]*from[ \t]+(\.*)([\w.]*)[ \t]+import[ \t]+(\([^)]*\)|[^\n]+)", re.M
)
_PLAIN_IMPORT_RE = re.compile(
    r"^[ \t]*import[ \t]+([\w.]+)(?:[ \t]+as[ \t]+(\w+))?[ \t]*$", re.M
)
_NAME_RE = re.compile(r"[A-Za-z_][\w.]*")
_KEYWORD_ARG_RE = re.compile(r"^[A-Za-z_]\w*\s*=")


def _string_literal_at(text: str, i: int) -> tuple[str, bool] | None:
    """The string literal starting at ``text[i]`` (after whitespace), if any.

    Returns (value, is_fstring).
    """
    n = len(text)
    while i < n and text[i] in " \t\r\n":
        i += 1
    is_f = False
    if i + 1 < n and text[i] in "fF" and text[i + 1] in "'\"":
        is_f = True
        i += 1
    if i >= n or text[i] not in "'\"":
        return None
    quote = text[i]
    end = text.find(quote, i + 1)
    if end == -1:
        return None
    return text[i + 1 : end], is_f


def _depends(raw: str, code: str, where: str) -> list[dict]:
    """Every Depends(...)/Security(...) call in a fragment."""
    out: list[dict] = []
    for m in _DEPENDS_RE.finditer(code):
        open_idx = m.end() - 1
        close = balanced_end(code, open_idx, limit=600)
        if close == -1:
            continue
        inner_raw = " ".join(raw[open_idx + 1 : close].split())
        out.append(
            {
                "text": f"{m.group(1)}({inner_raw[:80]})",
                "code": code[open_idx + 1 : close].strip().lower()[:200],
                "where": where,
            }
        )
    return out


def _keyword_path(raw: str, code: str, keyword: str) -> tuple[list | None, str | None]:
    """The value of `keyword=` in a call's arguments, as path segments."""
    for s, e in split_top_level(code, raw):
        # Matched on the original text: in code_only() output a string value is
        # blank, and `\s*` would swallow it.
        m = re.match(rf"{keyword}\s*=\s*", raw[s:e])
        if not m:
            continue
        value = raw[s + m.end() : e].strip()
        literal = _string_literal_at(value, 0)
        if literal is not None:
            text, is_f = literal
            return path_segments(text, template=is_f), text
        name = " ".join(value.split())
        return [["expr", name]], "{" + name + "}"
    return None, None


def _bindings(code: str, rel_path: str) -> dict[str, tuple[str, bool, str | None]]:
    """local name -> (module path, exact, imported name).

    Absolute imports become path suffixes (`app.api.routes` -> app/api/routes,
    which may live under backend/); relative imports become exact paths.
    """
    out: dict[str, tuple[str, bool, str | None]] = {}
    package = rel_path.split("/")[:-1]
    for m in _FROM_IMPORT_RE.finditer(code):
        dots, module, names = m.groups()
        if dots:
            up = len(dots) - 1
            if up > len(package):
                continue
            parts = package[: len(package) - up] + [p for p in module.split(".") if p]
            module_path, exact = "/".join(parts), True
        elif module:
            module_path, exact = module.replace(".", "/"), False
        else:
            continue
        for part in names.strip().strip("()").split(","):
            part = " ".join(part.split())
            if not part or part == "*":
                continue
            name, _, alias = part.partition(" as ")
            name, alias = name.strip(), (alias.strip() or name.strip())
            if re.fullmatch(r"\w+", name) and re.fullmatch(r"\w+", alias):
                out[alias] = (module_path, exact, name)
    for m in _PLAIN_IMPORT_RE.finditer(code):
        module, alias = m.groups()
        if alias:
            out[alias] = (module.replace(".", "/"), False, None)
    return out


def _targets(target: str, bindings: dict) -> list[dict]:
    """Where an include_router() target is defined: module path + variable."""
    parts = target.split(".")
    bound = bindings.get(parts[0])
    if len(parts) == 1:
        if bound and bound[2]:
            return [{"module_path": bound[0], "exact": bound[1], "var": bound[2]}]
        return [{"module_path": None, "exact": True, "var": parts[0]}]  # same file
    if not bound:
        return []
    base = bound[0] + ("/" + bound[2] if bound[2] else "")
    module_path = "/".join([base] + parts[1:-1])
    return [{"module_path": module_path, "exact": bound[1], "var": parts[-1]}]


def _route_context(text: str, code: str, after: int) -> tuple[list, list, list]:
    """Stacked decorators, parameter dependencies, and parameter annotations of
    the function a route decorator applies to.

    Only decorators BELOW the route decorator wrap the registered function. One
    above it (a classic Flask mistake) does not protect the route, so it is not
    collected.
    """
    n = len(code)
    pos = after
    decorators: list[dict] = []
    while True:
        while pos < n and code[pos] in " \t\r\n":
            pos += 1
        if pos >= n:
            return decorators, [], []
        if code[pos] == "@":
            m = _DECORATOR_RE.match(code, pos)
            if not m:
                return decorators, [], []
            end = m.end()
            k = end
            while k < n and code[k] in " \t":
                k += 1
            if k < n and code[k] == "(":
                close = balanced_end(code, k, limit=800)
                if close == -1:
                    return decorators, [], []
                end = close + 1
            if not _ROUTE_DECORATOR_RE.match(code, pos):
                decorators.append(
                    {
                        "text": " ".join(text[pos:end].split())[:100],
                        "code": code[pos:end].lower()[:200],
                        "where": "decorator",
                    }
                )
            pos = end
            continue
        m = _DEF_RE.match(code, pos)
        if not m:
            return decorators, [], []
        open_idx = m.end() - 1
        close = balanced_end(code, open_idx, limit=3000)
        if close == -1:
            return decorators, [], []
        params_raw = text[open_idx + 1 : close]
        params_code = code[open_idx + 1 : close]
        deps = _depends(params_raw, params_code, "parameter")
        annotations: list[str] = []
        for s, e in split_top_level(params_code, params_raw):
            piece = params_code[s:e]
            if ":" not in piece:
                continue
            annotation = piece.split(":", 1)[1].split("=", 1)[0].strip()
            name = _NAME_RE.match(annotation)
            if name:
                annotations.append(name.group(0).rsplit(".", 1)[-1])
        return decorators, deps, annotations


def extract_python_signals(file: WalkedFile) -> list[Signal]:
    text = read_text(file)
    line_of = line_locator(text)
    code = code_only(text, "python")
    signals: list[Signal] = []

    for match in _IMPORT_RE.finditer(text):
        module = (match.group(1) or match.group(2) or "").split(".")[0]
        if module:
            signals.append(signal("dependency", name=module, file=file, confidence=0.6))

    for match in _ROUTE_RE.finditer(code):
        open_idx = match.end() - 1
        literal = _string_literal_at(text, open_idx + 1)
        if literal is None or literal[1]:
            continue  # the path is not a plain string literal
        path = literal[0]
        if path and not path.startswith("/"):
            # `@mock.patch("app.services.x")` is a test double, not a route.
            continue
        close = balanced_end(code, open_idx)
        if close == -1:
            continue
        method = match.group(2).upper()
        decorator_deps = _depends(
            text[open_idx : close + 1], code[open_idx : close + 1], "route"
        )
        decorators, param_deps, annotations = _route_context(text, code, close + 1)
        signals.append(
            signal(
                "route",
                name=f"{method} {path}",
                file=file,
                start_line=line_of(match.start(1)),
                confidence=0.8,
                metadata={
                    "method": method,
                    "path": path,
                    "framework": "fastapi",
                    "router": match.group(1),
                    "offset": match.start(),
                    "deps": decorator_deps + param_deps,
                    "decorators": decorators,
                    "annotations": annotations,
                },
            )
        )

    for match in _ROUTER_DEF_RE.finditer(code):
        open_idx = match.end() - 1
        close = balanced_end(code, open_idx)
        if close == -1:
            continue
        raw_args = text[open_idx + 1 : close]
        code_args = code[open_idx + 1 : close]
        kind = "app" if match.group(2) == "FastAPI" else "router"
        prefix, prefix_text = _keyword_path(raw_args, code_args, "prefix")
        signals.append(
            signal(
                "router_def",
                name=match.group(1),
                file=file,
                start_line=line_of(match.start(1)),
                confidence=0.7,
                metadata={
                    "framework": "fastapi",
                    "var": match.group(1),
                    "type": kind,
                    "prefix": prefix,
                    "prefix_text": prefix_text,
                    "deps": _depends(raw_args, code_args, kind),
                },
            )
        )

    includes = list(_INCLUDE_RE.finditer(code))
    if includes:
        bindings = _bindings(code, file.rel_path)
        for match in includes:
            open_idx = match.end() - 1
            close = balanced_end(code, open_idx)
            if close == -1:
                continue
            raw_args = text[open_idx + 1 : close]
            code_args = code[open_idx + 1 : close]
            target = None
            for s, e in split_top_level(code_args, raw_args):
                piece = code_args[s:e].strip()
                if piece.startswith("router") and "=" in piece:
                    piece = piece.split("=", 1)[1].strip()
                elif _KEYWORD_ARG_RE.match(piece):
                    continue
                if re.fullmatch(r"[A-Za-z_][\w.]*", piece):
                    target = piece
                break
            if not target:
                continue
            prefix, prefix_text = _keyword_path(raw_args, code_args, "prefix")
            signals.append(
                signal(
                    "route_use",
                    name=f"{match.group(1)}.include_router",
                    file=file,
                    start_line=line_of(match.start()),
                    confidence=0.7,
                    metadata={
                        "framework": "fastapi",
                        "receiver": match.group(1),
                        "target": target,
                        "targets": _targets(target, bindings),
                        "prefix": prefix,
                        "prefix_text": prefix_text,
                        "deps": _depends(raw_args, code_args, "mount"),
                        "offset": match.start(),
                    },
                )
            )

    for match in _ALIAS_RE.finditer(code):
        open_idx = match.end() - 1
        close = balanced_end(code, open_idx, limit=800)
        if close == -1:
            continue
        deps = _depends(text[open_idx : close + 1], code[open_idx : close + 1], "parameter")
        if deps:
            signals.append(
                signal(
                    "dependency_alias",
                    name=match.group(1),
                    file=file,
                    start_line=line_of(match.start()),
                    confidence=0.7,
                    metadata={"alias": match.group(1), "deps": deps},
                )
            )

    if "Depends(" in text and ("current_user" in text or "get_current_user" in text):
        signals.append(
            signal("auth_dependency", name="current_user", file=file, confidence=0.75)
        )

    if "@celery.task" in text or ".task(" in text or "@shared_task" in text:
        signals.append(
            signal("background_job", name=file.rel_path, file=file, confidence=0.75)
        )

    if re.search(r"\bjwt\.(encode|decode)\b|\bPyJWT\b", text):
        purpose = classify_jwt_purpose(text, file.rel_path)
        signals.append(
            signal(
                "token_usage",
                name="jwt",
                file=file,
                confidence=0.8,
                metadata={"purpose": purpose},
            )
        )

    # File uploads: FastAPI UploadFile / multipart / werkzeug request.files.
    if re.search(r"\bUploadFile\b|=\s*File\(|multipart/form-data|request\.files", text):
        signals.append(
            signal("upload_endpoint", name="upload", file=file, confidence=0.8)
        )

    # v0.7.0: a verification CALL in executable code. This very check once
    # matched its own search string: DevTime scanning its own repository found
    # "stripe.Webhook.construct_event" in this file and reported SUPPORTED.
    verify_call = re.search(r"\bWebhook\.construct_event\s*\(", code)
    if verify_call:
        signals.append(
            signal(
                "webhook_signature_verification",
                name="stripe",
                file=file,
                start_line=line_of(verify_call.start()),
                confidence=0.9,
            )
        )

    return signals
