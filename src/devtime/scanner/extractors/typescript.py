"""TypeScript / JavaScript signal extractor (Builder Edition, Chapter 8)."""

from __future__ import annotations

import posixpath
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

_IMPORT_RE = re.compile(r"""import\s+.*?from\s+['"]([^'"]+)['"]""")
# Route calls: `<receiver>.<method>("<path>", ...)`. The receiver is checked
# separately (v0.8.0), so a router defined as `const api = express.Router()`
# counts while `axios.get("/users")` in client code does not.
_ROUTE_RE = re.compile(
    r"""\b([A-Za-z_$][\w$]*)\s*\.\s*(get|post|put|patch|delete)\s*(\()\s*['"]([^'"]+)['"]""",
    re.I,
)
# Receivers accepted without a definition in the same file: app and anything
# named like a router (authRouter, exportRouter, ...).
_ROUTERISH_RE = re.compile(r"(?i)^(?:app|\w*router)$")
_MIDDLEWARE_RE = re.compile(
    r"""\b(requireAuth|authMiddleware|isAuthenticated|ensureAuth|requireAdmin)\b"""
)

# --- v0.8.0: what a file says about routing ----------------------------------
# These run on code_only() text, so a commented-out mount or a router named in
# a string is not routing.
_ROUTER_DEF_RE = re.compile(
    r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::\s*[\w$.]+\s*)?=\s*"
    r"(express\s*\(\s*\)|(?:express\s*\.\s*)?Router\s*\(|new\s+Router\s*\("
    r"|require\s*\(\s*\)\s*\.\s*Router\s*\()"
)
_DEFAULT_EXPORT_RE = re.compile(
    r"\bexport\s+default\s+([A-Za-z_$][\w$]*)\s*;?[ \t]*$"
    r"|\bmodule\.exports\s*=\s*([A-Za-z_$][\w$]*)\s*;?[ \t]*$",
    re.M,
)
_EXPORT_DECL_RE = re.compile(r"\bexport\s+(?:const|let|var)\s+([A-Za-z_$][\w$]*)")
_EXPORT_LIST_RE = re.compile(r"\bexport\s*\{([^}]*)\}(\s*from\b)?")
_CJS_EXPORT_RE = re.compile(
    r"\b(?:module\.)?exports\.([A-Za-z_$][\w$]*)\s*=\s*([A-Za-z_$][\w$]*)"
)
_CJS_EXPORT_OBJ_RE = re.compile(r"\bmodule\.exports\s*=\s*\{([^}]*)\}")
# These need the original text, because module specifiers are strings.
_ESM_BINDING_RE = re.compile(
    r"""\bimport\s+(?:type\s+)?(?:([A-Za-z_$][\w$]*)\s*,?\s*)?(?:\{([^}]*)\}\s*)?"""
    r"""from\s*['"]([^'"]+)['"]"""
)
_CJS_BINDING_RE = re.compile(
    r"""\b(?:const|let|var)\s+(?:([A-Za-z_$][\w$]*)|\{([^}]*)\})\s*=\s*"""
    r"""require\(\s*['"]([^'"]+)['"]\s*\)"""
)
_REQUIRE_ARG_RE = re.compile(r"""^require\(\s*['"]([^'"]+)['"]\s*\)$""")
_IDENT_RE = re.compile(r"^[A-Za-z_$][\w$]*$")
_MEMBER_RE = re.compile(r"^[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+$")
# A non-literal first argument to use() is a path only when it is named like one
# (API_PREFIX, config.basePath). Otherwise it is a middleware or a router.
_PREFIX_NAME_RE = re.compile(r"(?i)(?:path|prefix|url|base|version|mount)$")
_TEMPLATE_HOLE_RE = re.compile(r"\$\{([^}]*)\}")
_SOURCE_EXTENSIONS = (".js", ".ts", ".mjs", ".cjs", ".jsx", ".tsx")
_SIGNATURE_CALL_RE = re.compile(r"\bwebhooks\.constructEvent(?:Async)?\s*\(")
_BULLMQ_WORKER_RE = re.compile(r"""new\s+Worker\(\s*['"]([^'"]+)['"]""")
_BULLMQ_QUEUE_RE = re.compile(r"""new\s+Queue\(\s*['"]([^'"]+)['"]""")
# Custom task-runner infrastructure (v0.1.3, Cal.com proof run): Cal.com's Tasker
# (InternalTasker / RedisTasker / task-processor) is real background-job behavior
# that the BullMQ-only patterns above cannot see. Matches task-runner classes and
# enqueue/task-processing verbs - NOT bare "task"/"job" words (todo apps,
# employment taxonomy) and NOT service workers.
# NOTE: no `\w*` prefixes here - `\w*Tasker` backtracks catastrophically on long
# identifiers in bundled/minified files (took a 4s Cal.com scan to 135s).
_TASK_RUNNER_RE = re.compile(
    r"Tasker|task[-_]processor|\btask_queue\b|\.enqueue\s*\(|\bprocessTasks?\s*\("
)


_ROUTE_CHAIN_RE = re.compile(
    r"""\b([A-Za-z_$][\w$]*)\s*\.\s*route\(\s*['"]([^'"]+)['"]\s*\)"""
)
_CHAINED_METHOD_RE = re.compile(r"\s*\.\s*(get|post|put|patch|delete)\s*\(", re.I)
_USE_ANY_RE = re.compile(r"\.\s*use\s*\(")
_FOREACH_RE = re.compile(
    r"\b([A-Za-z_$][\w$]*)\s*\.\s*forEach\s*(\()\s*\(?\s*([A-Za-z_$][\w$]*)\s*\)?\s*=>"
)


def _array_of_objects(text: str, code: str, name: str) -> list[dict[str, str]]:
    """Property maps of `const name = [{ key: value }, ...]`, values as source."""
    m = re.search(rf"\b(?:const|let|var)\s+{re.escape(name)}\s*(?::[^=\n]+)?=\s*\[", code)
    if not m:
        return []
    open_idx = m.end() - 1
    close = balanced_end(code, open_idx)
    if close == -1:
        return []
    inner_code = code[open_idx + 1 : close]
    inner_raw = text[open_idx + 1 : close]
    objects: list[dict[str, str]] = []
    for s, e in split_top_level(inner_code, inner_raw):
        # Located in the code view: a comment before an element is blank there.
        piece = inner_code[s:e]
        if not (piece.strip().startswith("{") and piece.strip().endswith("}")):
            continue
        lb = inner_code.index("{", s, e)
        rb = inner_code.rindex("}", s, e)
        obj_code = inner_code[lb + 1 : rb]
        obj_raw = inner_raw[lb + 1 : rb]
        props: dict[str, str] = {}
        for s2, e2 in split_top_level(obj_code, obj_raw):
            key, sep, value = obj_raw[s2:e2].partition(":")
            key = key.strip().strip("'\"")
            props[key] = value.strip() if sep else key  # `{ authRoute }` shorthand
        objects.append(props)
    return objects


def _foreach_mounts(text: str, code: str) -> dict[int, list[str]]:
    """Mounts registered in a loop over an array literal (v0.8.0).

    `defaultRoutes.forEach((route) => { router.use(route.path, route.route); })`
    over `const defaultRoutes = [{ path: "/auth", route: authRoute }, ...]` is
    a widely copied Express idiom (node-express-boilerplate). Each element is a
    mount. Returns {offset of the use() call: [argument source per element]}.
    """
    out: dict[int, list[str]] = {}
    for m in _FOREACH_RE.finditer(code):
        array, param = m.group(1), m.group(3)
        close = balanced_end(code, m.start(2))
        if close == -1:
            continue
        member = re.compile(rf"{re.escape(param)}\s*\.\s*([A-Za-z_$][\w$]*)")
        for use in _USE_ANY_RE.finditer(code, m.start(2), close):
            paren = use.end() - 1
            end = balanced_end(code, paren)
            if end == -1:
                continue
            spans = split_top_level(code[paren + 1 : end], text[paren + 1 : end])
            props = [member.fullmatch(code[paren + 1 + s : paren + 1 + e]) for s, e in spans]
            if not props or not all(props):
                continue
            keys = [p.group(1) for p in props]
            elements = [
                ", ".join(obj[k] for k in keys)
                for obj in _array_of_objects(text, code, array)
                if all(k in obj for k in keys)
            ]
            if elements:
                out[use.start()] = elements
    return out
# The name given to a router created inline and exported as the module default:
# `export default Router().use("/api", api)`.
_ANONYMOUS_DEFAULT = "<default>"


def _skip_space_back(code: str, i: int) -> int:
    while i >= 0 and code[i].isspace():
        i -= 1
    return i


def _ident_ending_at(code: str, i: int) -> tuple[str, int]:
    """(identifier ending at index i, its start index)."""
    j = i
    while j >= 0 and (code[j].isalnum() or code[j] in "_$"):
        j -= 1
    return code[j + 1 : i + 1], j + 1


def _open_paren_for(code: str, close: int) -> int:
    depth = 0
    for k in range(close, max(-1, close - 4000), -1):
        if code[k] == ")":
            depth += 1
        elif code[k] == "(":
            depth -= 1
            if depth == 0:
                return k
    return -1


def _assigned_name(code: str, i: int) -> str | None:
    """The variable an expression ending just after index ``i`` is assigned to.

    `const api = Router()` -> "api"; `const api: Router = Router()` -> "api";
    `export default Router()` and `module.exports = Router()` -> the anonymous
    default.
    """
    if i < 0:
        return None
    if code[i] == "=" and (i == 0 or code[i - 1] not in "=!<>"):
        j = _skip_space_back(code, i - 1)
        name, start = _ident_ending_at(code, j)
        k = _skip_space_back(code, start - 1)
        if k >= 0 and code[k] == ":":  # a type annotation came after the name
            name, start = _ident_ending_at(code, _skip_space_back(code, k - 1))
        if name == "exports":
            return _ANONYMOUS_DEFAULT
        return name or None
    if code[max(0, i - 13) : i + 1] == "export default":
        return _ANONYMOUS_DEFAULT
    return None


def _use_receiver(code: str, dot: int) -> str | None:
    """The router a `.use(` at index ``dot`` is called on, following chains."""
    i = _skip_space_back(code, dot - 1)
    for _ in range(64):
        if i < 0:
            return None
        if code[i] != ")":
            name, _ = _ident_ending_at(code, i)
            return name or None
        k = _open_paren_for(code, i)
        if k <= 0:
            return None
        callee, start = _ident_ending_at(code, _skip_space_back(code, k - 1))
        if not callee:
            return None
        before = _skip_space_back(code, start - 1)
        if callee == "Router":
            # Step over a qualifier: express.Router(), require("express").Router(),
            # new Router().
            if before >= 0 and code[before] == ".":
                q = _skip_space_back(code, before - 1)
                if q >= 0 and code[q] == ")":
                    q = _skip_space_back(code, _open_paren_for(code, q) - 1)
                _, qualifier_start = _ident_ending_at(code, q)
                before = _skip_space_back(code, qualifier_start - 1)
            elif code[max(0, before - 2) : before + 1] == "new":
                before = _skip_space_back(code, before - 3)
            return _assigned_name(code, before)
        if before >= 0 and code[before] == ".":
            i = _skip_space_back(code, before - 1)
            continue
        return None  # makeRouter().use(...): not a router DevTime can name
    return None


def _module_path(file_rel: str, source: str) -> str | None:
    """Repository-relative path (no extension) of a relative import, or None."""
    if not source.startswith("."):
        return None  # a package or a path alias; not resolved
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(file_rel), source))
    for ext in _SOURCE_EXTENSIONS:
        if joined.endswith(ext):
            return joined[: -len(ext)]
    return joined


def _named_bindings(spec: str, separator: str) -> list[tuple[str, str]]:
    """(local, imported) pairs from `a, b as c` (ESM) or `a, b: c` (CJS)."""
    out: list[tuple[str, str]] = []
    for part in spec.split(","):
        part = part.strip()
        if part.startswith("type "):
            part = part[5:].strip()
        if not part:
            continue
        if separator in part:
            imported, local = (p.strip() for p in part.split(separator, 1))
        else:
            imported = local = part
        if _IDENT_RE.match(imported) and _IDENT_RE.match(local):
            out.append((local, imported))
    return out


def _import_bindings(text: str) -> dict[str, tuple[str, str]]:
    """local name -> (module specifier, imported name or "default")."""
    out: dict[str, tuple[str, str]] = {}
    for m in _ESM_BINDING_RE.finditer(text):
        default, named, source = m.groups()
        if default:
            out[default] = (source, "default")
        if named:
            for local, imported in _named_bindings(named, " as "):
                out[local] = (source, imported)
    for m in _CJS_BINDING_RE.finditer(text):
        single, named, source = m.groups()
        if single:
            out[single] = (source, "default")
        if named:
            for local, imported in _named_bindings(named, ":"):
                out[local] = (source, imported)
    return out


def _exports(code: str) -> tuple[str | None, dict[str, set[str]]]:
    """(default-exported variable, {variable: names it is exported as})."""
    default: str | None = None
    for m in _DEFAULT_EXPORT_RE.finditer(code):
        default = m.group(1) or m.group(2)
    names: dict[str, set[str]] = {}
    for m in _EXPORT_DECL_RE.finditer(code):
        names.setdefault(m.group(1), set()).add(m.group(1))
    for m in _EXPORT_LIST_RE.finditer(code):
        if m.group(2):
            continue  # `export { x } from "./y"` re-exports another module
        # `export { router as adminRouter }`: _named_bindings reads the name after
        # `as` as the alias, which for an export is the exported name.
        for alias, var in _named_bindings(m.group(1), " as "):
            if alias == "default":
                default = var
            else:
                names.setdefault(var, set()).add(alias)
    for m in _CJS_EXPORT_RE.finditer(code):
        names.setdefault(m.group(2), set()).add(m.group(1))
    for m in _CJS_EXPORT_OBJ_RE.finditer(code):
        # `{ adminRouter: router }` exports variable `router` as `adminRouter`.
        for var, alias in _named_bindings(m.group(1), ":"):
            names.setdefault(var, set()).add(alias)
    if default in ("function", "class", "async", "new"):
        default = None
    return default, names


def _is_function_like(code: str) -> bool:
    s = code.strip()
    return "=>" in s or s.startswith("function") or s.startswith("async ")


def _describe_arg(
    raw: str, code: str, bindings: dict[str, tuple[str, str]], file_rel: str
) -> dict:
    raw_s = raw.strip()
    code_s = code.strip()
    arg: dict = {"text": " ".join(raw_s.split())[:100], "code": code_s.lower()[:300]}
    req = _REQUIRE_ARG_RE.match(raw_s)
    if req:
        arg.update(kind="require", imported="default",
                   module_path=_module_path(file_rel, req.group(1)))
    elif _is_function_like(code_s):
        arg["kind"] = "function"
    elif _IDENT_RE.match(code_s):
        arg.update(kind="ident", ident=code_s)
        bound = bindings.get(code_s)
        if bound:
            arg.update(module_path=_module_path(file_rel, bound[0]), imported=bound[1])
    else:
        arg["kind"] = "expr"
    return arg


def _describe_args(
    raw: str, code: str, spans, bindings: dict[str, tuple[str, str]], file_rel: str
) -> list[dict]:
    """Describe call arguments, flattening arrays (`[auth, validate(schema)]`)."""
    out: list[dict] = []
    for s, e in spans:
        piece = code[s:e]
        if piece.startswith("[") and piece.endswith("]"):
            inner_code = piece[1:-1]
            inner_raw = raw[s + 1 : e - 1]
            out += _describe_args(
                inner_raw, inner_code, split_top_level(inner_code, inner_raw), bindings, file_rel
            )
        else:
            out.append(_describe_arg(raw[s:e], piece, bindings, file_rel))
    return out


def _use_prefix(raw: str, code: str) -> tuple[list | None, str | None]:
    """The mount path of a use() call's first argument, if it is one."""
    if raw[:1] in ("'", '"'):
        literal = raw[1:-1]
        return path_segments(literal), literal
    if raw[:1] == "`":
        template = _TEMPLATE_HOLE_RE.sub(r"{\1}", raw[1:-1])
        return path_segments(template, template=True), template
    name = code.strip()
    if (_IDENT_RE.match(name) or _MEMBER_RE.match(name)) and _PREFIX_NAME_RE.search(
        name.rsplit(".", 1)[-1]
    ):
        return [["expr", name]], "{" + name + "}"
    return None, None


def extract_typescript_signals(file: WalkedFile) -> list[Signal]:
    text = read_text(file)
    line_of = line_locator(text)
    code = code_only(text, "typescript")
    signals: list[Signal] = []

    for match in _IMPORT_RE.finditer(text):
        module = match.group(1)
        # Skip relative imports; external dependencies are the useful signal.
        if module.startswith("."):
            continue
        signals.append(signal("dependency", name=module, file=file, confidence=0.6))

    defs: dict[str, str] = {}
    for match in _ROUTER_DEF_RE.finditer(code):
        defs[match.group(1)] = "router" if "Router" in match.group(2) else "app"

    bindings = _import_bindings(text)
    receivers: set[str] = set()

    def add_route(recv: str, method: str, path: str, offset: int,
                  raw_args: str, code_args: str, spans: list) -> None:
        # v0.5.1: the route's own arguments are what can protect it. v0.8.0:
        # every argument but the last is middleware; the last is the handler,
        # whose NAME (listSuperusers) says nothing about a guard. An inline
        # handler's body is kept, because a check written inside it is real.
        receivers.add(recv)
        guards = _describe_args(raw_args, code_args, spans[:-1], bindings, file.rel_path)
        inline = ""
        if spans and _is_function_like(code_args[spans[-1][0] : spans[-1][1]]):
            inline = code_args[spans[-1][0] : spans[-1][1]].lower()[:1500]
        signals.append(
            signal(
                "route",
                name=f"{method} {path}",
                file=file,
                start_line=line_of(offset),
                confidence=0.8,
                metadata={
                    "method": method,
                    "path": path,
                    "framework": "express",
                    "handlers": raw_args.strip()[:600],
                    "router": recv,
                    "offset": offset,
                    "guards": [{"text": g["text"], "code": g["code"], "kind": g["kind"]}
                               for g in guards],
                    "inline_handler": inline,
                },
            )
        )

    for match in _ROUTE_RE.finditer(text):
        recv = match.group(1)
        if code[match.start(1)] != recv[0]:
            continue  # inside a comment or a string
        if not (_ROUTERISH_RE.match(recv) or recv in defs):
            continue
        paren = match.start(3)
        end = balanced_end(code, paren)
        if end == -1:
            end = min(len(text), paren + 600)
        raw_args = text[paren + 1 : end]
        code_args = code[paren + 1 : end]
        add_route(recv, match.group(2).upper(), match.group(4), match.start(),
                  raw_args, code_args, split_top_level(code_args, raw_args)[1:])

    # `router.route("/products").get(list).post(protect, admin, create)`: one
    # path, a chain of methods (v0.8.0). No argument of a chained method is a
    # path, so every one but the last is middleware.
    for match in _ROUTE_CHAIN_RE.finditer(text):
        recv = match.group(1)
        if code[match.start(1)] != recv[0]:
            continue
        if not (_ROUTERISH_RE.match(recv) or recv in defs):
            continue
        pos = match.end()
        while True:
            step = _CHAINED_METHOD_RE.match(code, pos)
            if not step:
                break
            paren = step.end() - 1
            end = balanced_end(code, paren)
            if end == -1:
                break
            raw_args = text[paren + 1 : end]
            code_args = code[paren + 1 : end]
            add_route(recv, step.group(1).upper(), match.group(2), step.start(1),
                      raw_args, code_args, split_top_level(code_args, raw_args))
            pos = end + 1

    # v0.8.0: mounts and router-wide middleware. `app.use("/admin", requireAdmin,
    # adminRouter)` says where adminRouter's routes are served and what runs
    # before them; `router.use(requireAuth)` guards the routes declared after it.
    # Chains count too: `const api = Router().use(users).use(admin)` and
    # `export default Router().use("/api", api)` (found on the RealWorld app).
    anonymous_default = False
    looped = _foreach_mounts(text, code) if ".forEach" in code else {}
    for match in _USE_ANY_RE.finditer(code):
        recv = _use_receiver(code, match.start())
        if not recv:
            continue
        if recv == _ANONYMOUS_DEFAULT:
            defs.setdefault(_ANONYMOUS_DEFAULT, "router")
            anonymous_default = True
        elif not (_ROUTERISH_RE.match(recv) or recv in defs or recv in receivers
                  or recv.lower() in ("server", "api")):
            continue
        paren = match.end() - 1
        end = balanced_end(code, paren)
        if end == -1:
            continue
        if match.start() in looped:
            # One mount per array element, as if each were written out.
            calls = [(raw, code_only(raw, "typescript")) for raw in looped[match.start()]]
        else:
            calls = [(text[paren + 1 : end], code[paren + 1 : end])]
        for raw_args, code_args in calls:
            spans = split_top_level(code_args, raw_args)
            if not spans:
                continue
            prefix, prefix_text = (None, None)
            if len(spans) >= 2 or raw_args[spans[0][0]:spans[0][0] + 1] in ("'", '"', "`"):
                s0, e0 = spans[0]
                prefix, prefix_text = _use_prefix(raw_args[s0:e0], code_args[s0:e0])
            args = _describe_args(
                raw_args, code_args, spans[1:] if prefix is not None else spans,
                bindings, file.rel_path,
            )
            signals.append(
                signal(
                    "route_use",
                    name=f"{recv}.use",
                    file=file,
                    start_line=line_of(match.start()),
                    confidence=0.7,
                    metadata={
                        "framework": "express",
                        "receiver": recv,
                        "prefix": prefix,
                        "prefix_text": prefix_text,
                        "args": args,
                        "offset": match.start(),
                    },
                )
            )

    if defs:
        default_var, exported = _exports(code)
        if default_var is None and anonymous_default:
            default_var = _ANONYMOUS_DEFAULT
        for var, kind in defs.items():
            signals.append(
                signal(
                    "router_def",
                    name=var,
                    file=file,
                    confidence=0.7,
                    metadata={
                        "framework": "express",
                        "var": var,
                        "type": kind,
                        "default_export": var == default_var,
                        "export_names": sorted(exported.get(var, set())),
                    },
                )
            )

    if _MIDDLEWARE_RE.search(text):
        signals.append(
            signal("middleware", name="auth", file=file, confidence=0.7)
        )

    # v0.7.0: a verification CALL in executable code, never the name alone in a
    # comment or string. Any client variable (stripe, stripeClient, ...).
    verify_call = _SIGNATURE_CALL_RE.search(code)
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

    if re.search(r"\bjsonwebtoken\b|\bjwt\.(sign|verify)\b", text):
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

    # File uploads: multipart / multer / busboy / formData with a file part.
    if re.search(r"multipart/form-data|\bmulter\b|\bbusboy\b|\.formData\(", text):
        signals.append(
            signal("upload_endpoint", name="upload", file=file, confidence=0.75)
        )

    for match in _BULLMQ_WORKER_RE.finditer(text):
        signals.append(
            signal(
                "background_job",
                name=f"worker:{match.group(1)}",
                file=file,
                confidence=0.8,
            )
        )
    for match in _BULLMQ_QUEUE_RE.finditer(text):
        signals.append(
            signal("queue", name=f"queue:{match.group(1)}", file=file, confidence=0.8)
        )

    if _TASK_RUNNER_RE.search(text):
        signals.append(
            signal("background_job", name="task-runner", file=file, confidence=0.75)
        )

    return signals
