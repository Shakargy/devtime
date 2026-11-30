"""Routes as the application serves them (v0.8.0).

Extractors record what each file says on its own: a route and the variable it
is declared on, a router definition and how it is exported, a mount
(`app.use("/admin", requireAdmin, adminRouter)`, `include_router(...)`), a
reusable FastAPI dependency. No single fact says which URL a route is served at
or which guards run before it. This module joins them.

For every route it follows the chain of mounts upward and composes:
  - the served path: mount prefixes + router prefix + declared path;
  - every guard that runs first: application-wide middleware registered before
    the mount, guards passed to the mount, `router.use(...)` before the route,
    the route's own middleware, and FastAPI `Depends`/`Security` dependencies on
    the app, `include_router`, the `APIRouter`, the decorator, and the handler's
    parameters;
  - the files the answer depends on, so a result goes stale when any of them
    changes.

Rules:
  - A chain DevTime cannot follow is reported as such. Resolution never adds a
    guard it did not see and never hides one it did.
  - Mounts in tests, examples, and fixtures are ignored: a test that mounts a
    router without its guard says nothing about how the application serves it.
  - Pure and deterministic: the same rows always produce the same routes.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping

from devtime.scanner.extractors.base import code_only, path_segments, split_top_level

AUTHZ = "authz"  # a role or permission decision
AUTHN = "authn"  # identity only

# How a route's serving chain was resolved.
ROOT = "root"  # declared on the application itself
MOUNTED = "mounted"  # reached through one or more mounts DevTime followed
UNMOUNTED = "unmounted"  # declared on a router DevTime did not find mounted
UNRESOLVED = "unresolved"  # a routing style whose guards are not parsed yet

_MAX_DEPTH = 8
_END = 10**12  # "after everything": FastAPI registration order does not matter

_WHERE = {
    "route": "on the route",
    "handler": "inside the route's handler",
    "router": "on its router",
    "mount": "where its router is mounted",
    "app": "application-wide",
    "parameter": "as a dependency of the handler",
    "decorator": "as a decorator on the handler",
}


# --------------------------------------------------------------------------- #
# Application surface
# --------------------------------------------------------------------------- #

def is_test_path(path: str) -> bool:
    low = (path or "").lower().replace("\\", "/")
    if ".test." in low or ".spec." in low or "_test." in low:
        return True
    segments = low.split("/")
    if segments and segments[-1].startswith("test_") and segments[-1].endswith(".py"):
        return True
    return any(
        seg in ("test", "tests", "__tests__", "spec", "specs", "e2e")
        for seg in segments[:-1]
    )


# Directories whose routes are illustrations or fixtures, not application surface.
_NON_APP_SEGMENTS = ("examples", "example", "samples", "demo", "demos",
                     "fixtures", "benchmarks", "docs")


def is_non_app_path(path: str) -> bool:
    """True for test, example, fixture, and benchmark code.

    A route defined in a test or an example is not part of the application's
    HTTP surface (v0.5.1: express reported 142 such "routes", nearly all of them
    from its own test/ and examples/ directories).
    """
    low = (path or "").lower().replace("\\", "/")
    if is_test_path(low):
        return True
    return any(seg in _NON_APP_SEGMENTS for seg in low.split("/")[:-1])


# --------------------------------------------------------------------------- #
# Guards
# --------------------------------------------------------------------------- #

# Read from identifiers in guard position: middleware arguments, use() calls,
# Depends()/Security() targets, decorators.
_AUTHZ_WORDS = (
    "admin", "superuser", "staff", "role", "permission", "rbac", "authorize",
    "scopes", "requirescope", "checkscope", "requiredscope",
)
_AUTHN_WORDS = (
    "auth", "login", "loggedin", "signedin", "jwt", "token", "currentuser",
    "requireuser", "ensureuser", "verifyuser", "bearer", "apikey",
)
# Present in a guard-position expression, these mean it is not a required
# check. Several are middleware that ATTACH an identity without rejecting
# anyone: passport.initialize() / passport.session(), Clerk's clerkMiddleware()
# and ClerkExpressWithAuth(), express-jwt with credentialsRequired: false. Found
# on hackathon-starter, where app.use(passport.session()) made every route look
# authenticated.
_NEUTRAL_WORDS = (
    "optional", "csrf", "ratelimit", "limiter", "passportinitialize",
    "passportsession", "clerkmiddleware", "clerkexpresswithauth",
    "credentialsrequiredfalse", "attachuser", "loaduser", "populateuser",
    "deserializeuser",
)
# In Express a middleware named currentUser conventionally loads the user and
# calls next() either way; requireAuth is the one that rejects. A FastAPI
# get_current_user dependency raises 401, so there it does count.
_EXPRESS_ATTACH_ONLY = ("currentuser",)
# A router or sub-application passed to use() is never itself a guard, even
# when it is named adminRouter.
_NOT_A_GUARD_RE = re.compile(r"(?:router|routes|app|controller)$")
# Read from an inline handler body, where most identifiers are ordinary code:
# only explicit check calls count.
_BODY_AUTHZ = (
    "isadmin", "hasrole", "requirerole", "checkrole", "haspermission",
    "checkpermission", "requirepermission", "requireadmin", "ensureadmin",
    "isstaff", "issuperuser", "rbac", "authorize",
)
_BODY_AUTHN = (
    "isauthenticated", "requireauth", "getserversession", "verifytoken",
    "jwtverify", "currentuser", "requirelogin", "ensureloggedin", "verifyidtoken",
)


def _norm(code: str) -> str:
    norm = re.sub(r"[^a-z0-9]", "", (code or "").lower())
    # "unauthorized" contains "authorize" but is a response, not a check.
    return norm.replace("unauthorized", "").replace("unauthorised", "")


def classify_guard(code: str, *, body: bool = False, express: bool = False) -> str | None:
    """AUTHZ, AUTHN, or None for a guard expression (or an inline body)."""
    norm = _norm(code)
    if not norm:
        return None
    if body:
        if any(w in norm for w in _BODY_AUTHZ):
            return AUTHZ
        if any(w in norm for w in _BODY_AUTHN):
            return AUTHN
        return None
    if any(w in norm for w in _NEUTRAL_WORDS):
        return None
    # A middleware call is what its CALLEE is, never what its arguments mention:
    # validate(authValidation.register) is validation (found on
    # node-express-boilerplate, where it made every route look authenticated),
    # while requireRole("admin") and auth("manageUsers") are guards.
    callee = _norm(code.split("(", 1)[0])
    if not callee or _NOT_A_GUARD_RE.search(callee):
        return None
    if any(w in callee for w in _AUTHZ_WORDS):
        return AUTHZ
    if callee.startswith("protect"):
        return AUTHN
    # "author" (authorsRouter, loadAuthor) is not "auth".
    identity = re.sub(r"author(?!iz)", "", callee)
    if express:
        for word in _EXPRESS_ATTACH_ONLY:
            identity = identity.replace(word, "")
    if any(w in identity for w in _AUTHN_WORDS):
        return AUTHN
    return None


@dataclass(frozen=True)
class Guard:
    text: str
    level: str  # AUTHZ | AUTHN
    where: str  # a key of _WHERE
    file: str
    line: int | None = None

    def describe(self) -> str:
        location = f"{self.file}:{self.line}" if self.line else self.file
        return f"{self.text} ({_WHERE.get(self.where, self.where)}, {location})"


# --------------------------------------------------------------------------- #
# Resolved routes
# --------------------------------------------------------------------------- #

def _display(segment: tuple[str, str]) -> str:
    kind, text = segment
    return "{" + text + "}" if kind == "expr" else text


@dataclass
class ResolvedRoute:
    method: str
    declared_path: str
    segments: tuple[tuple[str, str], ...]
    file: str
    line: int | None
    framework: str
    mount: str
    guards: tuple[Guard, ...]
    files: frozenset[str]
    row: Any = field(default=None, repr=False, compare=False)

    @property
    def path(self) -> str:
        return "/" + "/".join(_display(s) for s in self.segments)

    @property
    def literal_path(self) -> str:
        """The served path with runtime-computed and parameter segments removed."""
        return ("/" + "/".join(t for k, t in self.segments if k == "lit")).lower()

    @property
    def has_runtime_prefix(self) -> bool:
        return any(k == "expr" for k, _ in self.segments)

    @property
    def label(self) -> str:
        return f"{self.method} {self.path} ({self.file})"

    def guard(self, level: str) -> Guard | None:
        for g in self.guards:
            if g.level == level:
                return g
        return None

    @property
    def authorized(self) -> bool:
        return self.guard(AUTHZ) is not None

    @property
    def authenticated(self) -> bool:
        # A role or permission check implies a known caller.
        return self.authorized or self.guard(AUTHN) is not None


# --------------------------------------------------------------------------- #
# Resolution
# --------------------------------------------------------------------------- #

def _meta(row: Mapping) -> dict:
    try:
        return json.loads(row["metadata_json"] or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}


def _segments(raw) -> list[tuple[str, str]]:
    return [(str(k), str(t)) for k, t in (raw or [])]


@dataclass
class _Mount:
    file: str
    receiver: str
    offset: int
    prefix: list[tuple[str, str]]
    guards: list[Guard]


@dataclass
class _GuardUse:
    offset: int
    prefix: list[tuple[str, str]] | None  # None: applies to every path
    guards: list[Guard]


@dataclass
class _Serving:
    prefix: list[tuple[str, str]]
    guards: list[Guard]
    files: set[str]
    status: str


class _Files:
    _TS = (".ts", ".js", ".tsx", ".jsx", ".mjs", ".cjs")

    def __init__(self, paths: Iterable[str]):
        self.paths = set(paths)
        self.by_name: dict[str, list[str]] = defaultdict(list)
        for p in self.paths:
            self.by_name[p.rsplit("/", 1)[-1]].append(p)

    def ts(self, module_path: str) -> str | None:
        for ext in self._TS:
            if module_path + ext in self.paths:
                return module_path + ext
        for ext in self._TS:
            if f"{module_path}/index{ext}" in self.paths:
                return f"{module_path}/index{ext}"
        return None

    def py(self, module_path: str, exact: bool, near: str) -> str | None:
        candidates = (module_path + ".py", module_path + "/__init__.py")
        if exact:
            return next((c for c in candidates if c in self.paths), None)
        matches = sorted(
            {
                p
                for c in candidates
                for p in self.by_name.get(c.rsplit("/", 1)[-1], [])
                if p == c or p.endswith("/" + c)
            }
        )
        if len(matches) <= 1:
            return matches[0] if matches else None
        # Several packages end the same way; prefer the one nearest the importer.
        near_parts = near.split("/")

        def shared(p: str) -> int:
            n = 0
            for a, b in zip(near_parts, p.split("/")):
                if a != b:
                    break
                n += 1
            return n

        return max(matches, key=lambda p: (shared(p), p))


def _seg_equal(a: tuple[str, str], b: tuple[str, str]) -> bool:
    if a[0] == "param" or b[0] == "param":
        return True
    return a[0] == b[0] and a[1].lower() == b[1].lower()


def _prefix_matches(prefix: list[tuple[str, str]], rel: list[tuple[str, str]]) -> bool:
    return len(prefix) <= len(rel) and all(_seg_equal(p, r) for p, r in zip(prefix, rel))


class _Context:
    def __init__(self, rows: list[Mapping]):
        self.defs: dict[tuple[str, str], dict] = {}
        self.receivers: dict[str, set[str]] = defaultdict(set)
        self.routes: list[Mapping] = []
        self.mounts: dict[tuple[str, str], list[_Mount]] = defaultdict(list)
        self.guard_uses: dict[tuple[str, str], list[_GuardUse]] = defaultdict(list)
        self.aliases: dict[str, list[tuple[dict, str, int | None]]] = defaultdict(list)
        uses: list[Mapping] = []
        for row in rows:
            kind = row["kind"]
            if kind == "route":
                self.routes.append(row)
                recv = _meta(row).get("router")
                if recv:
                    self.receivers[row["path"]].add(recv)
            elif kind == "router_def":
                meta = _meta(row)
                if meta.get("var"):
                    self.defs[(row["path"], meta["var"])] = {**meta, "line": row["start_line"]}
            elif kind == "route_use" and not is_non_app_path(row["path"]):
                uses.append(row)
            elif kind == "dependency_alias" and not is_non_app_path(row["path"]):
                meta = _meta(row)
                for dep in meta.get("deps") or []:
                    self.aliases[str(meta.get("alias") or row["name"])].append(
                        (dep, row["path"], row["start_line"])
                    )
        self.files = _Files({row["path"] for row in rows})
        self.routers_by_file: dict[str, set[str]] = defaultdict(set)
        for (f, var) in self.defs:
            self.routers_by_file[f].add(var)
        for f, recvs in self.receivers.items():
            self.routers_by_file[f] |= recvs
        for row in uses:
            meta = _meta(row)
            if meta.get("framework") == "fastapi":
                self._add_include(row, meta)
            else:
                self._add_use(row, meta)

    # -- Express ------------------------------------------------------------ #

    def _routers_in(self, path: str) -> set[str]:
        return self.routers_by_file.get(path, set())

    def _ts_export(self, path: str, imported: str) -> tuple[str, str] | None:
        routers = self._routers_in(path)
        if not routers:
            return None
        if imported == "default":
            for (f, var), d in self.defs.items():
                if f == path and d.get("default_export"):
                    return (f, var)
            return (path, next(iter(routers))) if len(routers) == 1 else None
        for (f, var), d in self.defs.items():
            if f == path and imported in (d.get("export_names") or []):
                return (f, var)
        return (path, imported) if imported in routers else None

    def _ts_target(self, path: str, arg: dict) -> tuple[str, str] | None:
        kind = arg.get("kind")
        if kind == "ident":
            ident = arg.get("ident") or ""
            if ident in self._routers_in(path):
                return (path, ident)
        if kind not in ("ident", "require") or not arg.get("module_path"):
            return None
        target = self.files.ts(arg["module_path"])
        if not target:
            return None
        return self._ts_export(target, arg.get("imported") or "default")

    def _add_use(self, row: Mapping, meta: dict) -> None:
        path = row["path"]
        recv = str(meta.get("receiver") or "")
        offset = int(meta.get("offset") or 0)
        has_prefix = meta.get("prefix") is not None
        prefix = _segments(meta.get("prefix"))
        before: list[Guard] = []
        mounted = False
        for arg in meta.get("args") or []:
            target = self._ts_target(path, arg)
            if target:
                self.mounts[target].append(
                    _Mount(path, recv, offset, prefix, list(before))
                )
                mounted = True
                continue
            level = classify_guard(
                arg.get("code") or "", body=arg.get("kind") == "function", express=True
            )
            if level:
                before.append(Guard(arg.get("text") or "middleware", level, "mount",
                                    path, row["start_line"]))
        if not mounted and before:
            self.guard_uses[(path, recv)].append(
                _GuardUse(offset, prefix if has_prefix else None, before)
            )

    # -- FastAPI ------------------------------------------------------------ #

    def _add_include(self, row: Mapping, meta: dict) -> None:
        path = row["path"]
        guards = []
        for dep in meta.get("deps") or []:
            level = classify_guard(dep.get("code") or "")
            if level:
                guards.append(Guard(dep.get("text") or "", level, "mount", path,
                                    row["start_line"]))
        for t in meta.get("targets") or []:
            var = str(t.get("var") or "")
            if t.get("module_path") is None:
                target_file = path
            else:
                target_file = self.files.py(str(t["module_path"]), bool(t.get("exact")), path)
            if target_file and var in self._routers_in(target_file):
                self.mounts[(target_file, var)].append(
                    _Mount(path, str(meta.get("receiver") or ""), _END,
                           _segments(meta.get("prefix")), guards)
                )
                return

    # -- chains ------------------------------------------------------------- #

    def servings(
        self,
        key: tuple[str, str],
        at_offset: int,
        rel: list[tuple[str, str]],
        depth: int = 0,
        seen: frozenset = frozenset(),
    ) -> list[_Serving]:
        path, var = key
        d = self.defs.get(key)
        is_app = (d.get("type") == "app") if d else var.lower() == "app"
        own_prefix = _segments(d.get("prefix")) if d else []
        where = "app" if is_app else "router"
        own: list[Guard] = []
        if d:
            for dep in d.get("deps") or []:
                level = classify_guard(dep.get("code") or "")
                if level:
                    own.append(Guard(dep.get("text") or "", level, where, path, d.get("line")))
        for gu in self.guard_uses.get(key, []):
            if gu.offset >= at_offset:
                continue  # registered after this point: it never runs first
            if gu.prefix is not None and not _prefix_matches(gu.prefix, rel):
                continue
            own += [replace(g, where=where) for g in gu.guards]

        results: list[_Serving] = []
        if depth < _MAX_DEPTH and key not in seen:
            for m in self.mounts.get(key, []):
                for parent in self.servings(
                    (m.file, m.receiver), m.offset, m.prefix + own_prefix + rel,
                    depth + 1, seen | {key},
                ):
                    results.append(
                        _Serving(
                            prefix=parent.prefix + m.prefix + own_prefix,
                            guards=parent.guards + m.guards + own,
                            files=parent.files | {m.file, path},
                            status=MOUNTED if parent.status in (ROOT, MOUNTED)
                            else parent.status,
                        )
                    )
        if results:
            return results
        return [_Serving(own_prefix, own, {path}, ROOT if is_app else UNMOUNTED)]


def _legacy_express_guards(handlers: str) -> tuple[list[dict], str]:
    """Middleware and inline body from a pre-v0.8.0 scan's `handlers` text."""
    code = code_only(handlers or "", "typescript")
    rest = split_top_level(code, handlers or "")[1:]
    guards = [{"code": code[s:e].lower(), "text": " ".join(handlers[s:e].split())[:100],
               "kind": "function" if "=>" in code[s:e] else "expr"} for s, e in rest[:-1]]
    inline = ""
    if rest and "=>" in code[rest[-1][0]:rest[-1][1]]:
        inline = code[rest[-1][0]:rest[-1][1]].lower()
    return guards, inline


def resolve_routes(rows: Iterable[Mapping]) -> list[ResolvedRoute]:
    """Every route in ``rows``, once per path it is served at."""
    ctx = _Context(list(rows))
    out: list[ResolvedRoute] = []
    seen: set[tuple] = set()
    for row in ctx.routes:
        meta = _meta(row)
        framework = str(meta.get("framework") or "")
        # `@router.get("")` serves the router's own prefix: an empty declared
        # path is a path, not a reason to fall back to the signal name.
        declared = str(meta["path"]) if "path" in meta else str(row["name"] or "")
        method = str(meta.get("method") or "ANY").upper()
        declared_segments = _segments(path_segments(declared))
        file = row["path"]
        line = row["start_line"]

        guards: list[Guard] = []
        extra_files: set[str] = set()
        status_override = None
        if framework == "express":
            if "guards" in meta:
                arg_guards, inline = meta.get("guards") or [], meta.get("inline_handler") or ""
            else:
                arg_guards, inline = _legacy_express_guards(str(meta.get("handlers") or ""))
            for g in arg_guards:
                level = classify_guard(
                    g.get("code") or "", body=g.get("kind") == "function", express=True
                )
                if level:
                    guards.append(Guard(g.get("text") or "middleware", level, "route", file, line))
            level = classify_guard(inline, body=True) if inline else None
            if level:
                guards.append(Guard("a check inside the handler", level, "handler", file, line))
        elif framework == "fastapi" and "deps" in meta:
            for dep in meta.get("deps") or []:
                level = classify_guard(dep.get("code") or "")
                if level:
                    where = "route" if dep.get("where") == "route" else "parameter"
                    guards.append(Guard(dep.get("text") or "", level, where, file, line))
            for dec in meta.get("decorators") or []:
                level = classify_guard(dec.get("code") or "")
                if level:
                    guards.append(Guard(dec.get("text") or "", level, "decorator", file, line))
            for annotation in meta.get("annotations") or []:
                for dep, alias_file, alias_line in ctx.aliases.get(annotation, []):
                    level = classify_guard(dep.get("code") or "")
                    if level:
                        guards.append(
                            Guard(f"{annotation} = {dep.get('text')}", level, "parameter",
                                  alias_file, alias_line)
                        )
                        extra_files.add(alias_file)
        else:
            # File-based routes (Next.js), and rows from a scan made before
            # v0.8.0, carry no guard information this resolver can read.
            status_override = UNRESOLVED

        recv = meta.get("router")
        if status_override:
            servings = [_Serving([], [], {file}, status_override)]
        elif not recv:
            servings = [_Serving([], [], {file}, ROOT)]  # pre-v0.8.0 express row
        else:
            at = int(meta.get("offset") or 0) if framework == "express" else _END
            servings = ctx.servings((file, str(recv)), at, declared_segments)

        for s in servings:
            segments = tuple(s.prefix + declared_segments)
            key = (method, segments, file, line)
            if key in seen:
                continue
            seen.add(key)
            out.append(
                ResolvedRoute(
                    method=method,
                    declared_path=declared,
                    segments=segments,
                    file=file,
                    line=line,
                    framework=framework,
                    mount=s.status,
                    guards=tuple(s.guards + guards),
                    files=frozenset(s.files | extra_files | {file}),
                    row=row,
                )
            )
    return out


def match_path(
    route: tuple[tuple[str, str], ...], request: tuple[tuple[str, str], ...]
) -> str | None:
    """Return "exact", "param" (matched through a path parameter), or None.

    A route parameter matches any request segment. A runtime prefix such as
    {settings.API_V1_STR} matches only the same expression in the request, so
    two different unknown prefixes are never assumed equal.
    """
    if len(route) != len(request):
        return None
    kind = "exact"
    for (rk, rv), (qk, qv) in zip(route, request):
        if rk == "param":
            kind = "param"
        elif rk == "lit":
            if qk != "lit" or qv.lower() != rv.lower():
                return None
        elif rk == "expr":
            if qk != "expr" or "".join(qv.split()) != "".join(rv.split()):
                return None
    return kind
