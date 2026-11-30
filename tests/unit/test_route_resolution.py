"""Route resolution: routes as the application serves them (v0.8.0).

Each test builds a few files, runs the real extractors over them, and resolves
the resulting signals. Several tests pin false positives found on real
repositories while building this release; their names say which.
"""

import json
from pathlib import Path

import pytest

from devtime.intelligence import routes as R
from devtime.scanner.extractors import python as py_extractor
from devtime.scanner.extractors import typescript as ts_extractor
from devtime.scanner.file_walker import WalkedFile


def _rows(tmp_path: Path, files: dict[str, str]) -> list[dict]:
    rows = []
    for rel, content in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        wf = WalkedFile(path=p, rel_path=rel, size_bytes=len(content),
                        extension=p.suffix, is_test=False, is_doc=False)
        extract = (py_extractor.extract_python_signals if rel.endswith(".py")
                   else ts_extractor.extract_typescript_signals)
        for s in extract(wf):
            rows.append({"kind": s.kind, "name": s.name, "path": rel,
                         "metadata_json": json.dumps(s.metadata),
                         "start_line": s.start_line, "sha256": None})
    return rows


def _resolve(tmp_path, files):
    return {f"{r.method} {r.path}": r for r in R.resolve_routes(_rows(tmp_path, files))}


ADMIN_ROUTER = (
    'import express from "express";\n'
    "const router = express.Router();\n"
    'router.get("/reports", listReports);\n'
    'router.post("/reports/purge", purgeReports);\n'
    "export default router;\n"
)


# --- Express mounts ---------------------------------------------------------------

def test_guard_on_the_mount_protects_the_mounted_router(tmp_path):
    routes = _resolve(tmp_path, {
        "src/server.ts":
            'import express from "express";\n'
            'import { requireAdmin } from "./auth";\n'
            'import adminRouter from "./routes/admin";\n'
            "const app = express();\n"
            'app.use("/admin", requireAdmin, adminRouter);\n',
        "src/routes/admin.ts": ADMIN_ROUTER,
    })
    route = routes["POST /admin/reports/purge"]
    assert route.mount == R.MOUNTED
    g = route.guard(R.AUTHZ)
    assert (g.text, g.where, g.file, g.line) == ("requireAdmin", "mount", "src/server.ts", 5)
    # Editing the mount must be able to invalidate a result about this route.
    assert route.files == {"src/routes/admin.ts", "src/server.ts"}


def test_router_use_guards_only_routes_declared_after_it(tmp_path):
    routes = _resolve(tmp_path, {
        "src/routes/admin.ts":
            'import { Router } from "express";\n'
            "const router = Router();\n"
            'router.get("/admin/public", h);\n'
            "router.use(requireAdmin);\n"
            'router.get("/admin/private", h);\n',
    })
    assert not routes["GET /admin/public"].authorized
    assert routes["GET /admin/private"].guard(R.AUTHZ).where == "router"


def test_app_wide_middleware_counts_only_before_the_mount(tmp_path):
    routes = _resolve(tmp_path, {
        "src/app.ts":
            'import express from "express";\n'
            'import early from "./early";\n'
            'import late from "./late";\n'
            "const app = express();\n"
            'app.use("/a", early);\n'
            "app.use(requireAuth);\n"
            'app.use("/b", late);\n',
        "src/early.ts": 'import { Router } from "express";\nconst r = Router();\n'
                        'r.post("/x", h);\nexport default r;\n',
        "src/late.ts": 'import { Router } from "express";\nconst r = Router();\n'
                       'r.post("/y", h);\nexport default r;\n',
    })
    assert not routes["POST /a/x"].authenticated
    assert routes["POST /b/y"].guard(R.AUTHN).where == "app"


def test_prefixed_guard_applies_only_under_its_prefix(tmp_path):
    routes = _resolve(tmp_path, {
        "src/app.ts":
            'import express from "express";\n'
            'import adminRouter from "./admin";\n'
            'import shopRouter from "./shop";\n'
            "const app = express();\n"
            'app.use("/admin", requireAdmin);\n'
            'app.use("/admin", adminRouter);\n'
            'app.use("/shop", shopRouter);\n',
        "src/admin.ts": ADMIN_ROUTER,
        "src/shop.ts": 'import { Router } from "express";\nconst r = Router();\n'
                       'r.post("/cart", h);\nexport default r;\n',
    })
    assert routes["GET /admin/reports"].authorized
    assert not routes["POST /shop/cart"].authenticated


def test_named_and_commonjs_exports_resolve(tmp_path):
    routes = _resolve(tmp_path, {
        "src/app.js":
            'const express = require("express");\n'
            'const { adminRouter } = require("./named");\n'
            "const app = express();\n"
            'app.use("/admin", requireAdmin, adminRouter);\n'
            'app.use("/v1", requireAuth, require("./cjs"));\n',
        "src/named.js": 'const router = require("express").Router();\n'
                        'router.get("/a", h);\nmodule.exports = { adminRouter: router };\n',
        "src/cjs.js": 'const express = require("express");\nconst router = express.Router();\n'
                      'router.post("/b", h);\nmodule.exports = router;\n',
    })
    assert routes["GET /admin/a"].authorized
    assert routes["POST /v1/b"].authenticated


def test_chained_routers_and_anonymous_default_export(tmp_path):
    # The RealWorld example app's shape.
    routes = _resolve(tmp_path, {
        "src/main.ts":
            'import express from "express";\nimport routes from "./routes/routes";\n'
            "const app = express();\napp.use(routes);\n",
        "src/routes/routes.ts":
            'import { Router } from "express";\n'
            'import articles from "./article/article.controller";\n'
            "const api = Router()\n  .use(articles);\n"
            "export default Router().use('/api', api);\n",
        "src/routes/article/article.controller.ts":
            'import { Router } from "express";\nconst router = Router();\n'
            'router.post("/articles", auth.required, create);\nexport default router;\n',
    })
    route = routes["POST /api/articles"]
    assert route.mount == R.MOUNTED and route.authenticated


def test_mounts_registered_in_a_loop_over_an_array(tmp_path):
    # node-express-boilerplate's shape.
    routes = _resolve(tmp_path, {
        "src/routes/index.js":
            'const express = require("express");\n'
            'const authRoute = require("./auth.route");\n'
            'const userRoute = require("./user.route");\n'
            "const router = express.Router();\n"
            "const defaultRoutes = [\n"
            "  // public and private routes\n"
            "  { path: '/auth', route: authRoute },\n"
            "  { path: '/users', route: userRoute },\n"
            "];\n"
            "defaultRoutes.forEach((route) => {\n  router.use(route.path, route.route);\n});\n"
            "module.exports = router;\n",
        "src/routes/auth.route.js": 'const router = require("express").Router();\n'
                                    'router.post("/login", login);\nmodule.exports = router;\n',
        "src/routes/user.route.js":
            'const router = require("express").Router();\n'
            "router\n  .route('/')\n  .post(auth('manageUsers'), validate(s.createUser), c.create)\n"
            "  .get(validate(s.list), c.list);\nmodule.exports = router;\n",
        "src/app.js": 'const express = require("express");\nconst routes = require("./routes");\n'
                      "const app = express();\napp.use('/v1', routes);\n",
    })
    assert routes["POST /v1/auth/login"].mount == R.MOUNTED
    assert routes["POST /v1/users"].authenticated
    assert not routes["GET /v1/users"].authenticated


def test_nested_mounts_compose_prefixes(tmp_path):
    routes = _resolve(tmp_path, {
        "src/app.ts": 'import express from "express";\nimport api from "./api";\n'
                      "const app = express();\napp.use(\"/api\", requireAuth, api);\n",
        "src/api.ts": 'import { Router } from "express";\nimport admin from "./admin";\n'
                      "const router = Router();\nrouter.use(\"/admin\", requireAdmin, admin);\n"
                      "export default router;\n",
        "src/admin.ts": ADMIN_ROUTER,
    })
    route = routes["GET /api/admin/reports"]
    assert [g.where for g in route.guards] == ["mount", "mount"]
    assert route.authorized and route.files == {"src/app.ts", "src/api.ts", "src/admin.ts"}


def test_a_mount_made_in_a_test_says_nothing_about_the_app(tmp_path):
    routes = _resolve(tmp_path, {
        "src/app.ts": 'import express from "express";\nimport admin from "./admin";\n'
                      "const app = express();\napp.use(\"/admin\", requireAdmin, admin);\n",
        "src/admin.ts": ADMIN_ROUTER,
        "tests/admin.test.ts": 'import express from "express";\nimport admin from "../src/admin";\n'
                               "const app = express();\napp.use(\"/admin\", admin);\n",
    })
    servings = [r for key, r in routes.items() if key == "GET /admin/reports"]
    assert servings and all(r.authorized for r in servings)


def test_an_unresolvable_import_leaves_the_router_unmounted(tmp_path):
    routes = _resolve(tmp_path, {
        "src/app.ts": 'import express from "express";\nimport admin from "@/routes/admin";\n'
                      "const app = express();\napp.use(\"/admin\", requireAdmin, admin);\n",
        "src/routes/admin.ts": ADMIN_ROUTER,
    })
    route = routes["GET /reports"]
    assert route.mount == R.UNMOUNTED and not route.guards


def test_commented_out_routes_and_mounts_do_not_count(tmp_path):
    routes = _resolve(tmp_path, {
        "src/app.ts": 'import express from "express";\nconst app = express();\n'
                      '// app.get("/admin/old", requireAdmin, h);\n'
                      "/* app.use(requireAuth); */\n"
                      'app.post("/orders", create);\n',
    })
    assert set(routes) == {"POST /orders"}
    assert not routes["POST /orders"].authenticated


# --- FastAPI ------------------------------------------------------------------------

def test_fastapi_prefixes_dependencies_and_aliases(tmp_path):
    # The full-stack-fastapi-template's shape, under a backend/ directory.
    routes = _resolve(tmp_path, {
        "backend/app/main.py":
            "from fastapi import FastAPI\nfrom app.api.main import api_router\n"
            "app = FastAPI()\napp.include_router(api_router, prefix=settings.API_V1_STR)\n",
        "backend/app/api/main.py":
            "from fastapi import APIRouter, Depends\nfrom app.api.routes import items, admin\n"
            "api_router = APIRouter()\napi_router.include_router(items.router)\n"
            "api_router.include_router(admin.router, dependencies=[Depends(get_current_user)])\n",
        "backend/app/api/deps.py":
            "from typing import Annotated\nfrom fastapi import Depends\n"
            "CurrentUser = Annotated[User, Depends(get_current_user)]\n",
        "backend/app/api/routes/items.py":
            "from fastapi import APIRouter\nfrom app.api.deps import CurrentUser\n"
            'router = APIRouter(prefix="/items")\n\n'
            '@router.post("/")\ndef create(item: ItemIn, current_user: CurrentUser):\n    ...\n\n'
            '@router.get("")\ndef listing(session: SessionDep):\n    ...\n',
        "backend/app/api/routes/admin.py":
            "from fastapi import APIRouter, Depends\n"
            'admin_router = APIRouter(prefix="/admin")\nrouter = admin_router\n\n'
            '@admin_router.delete("/users/{user_id}", '
            "dependencies=[Depends(get_current_active_superuser)])\n"
            "def delete_user(user_id: int):\n    ...\n",
    })
    created = routes["POST /{settings.API_V1_STR}/items"]
    assert created.mount == R.MOUNTED and created.has_runtime_prefix
    alias = created.guard(R.AUTHN)
    assert alias.where == "parameter" and alias.file == "backend/app/api/deps.py"
    assert "backend/app/api/deps.py" in created.files
    assert not routes["GET /{settings.API_V1_STR}/items"].authenticated  # SessionDep
    # `router = admin_router` is not followed, so admin_router is unmounted, but
    # its own prefix and decorator dependency are still known.
    deleted = routes["DELETE /admin/users/{user_id}"]
    assert deleted.mount == R.UNMOUNTED and deleted.guard(R.AUTHZ).where == "route"


def test_fastapi_router_and_app_dependencies_apply(tmp_path):
    routes = _resolve(tmp_path, {
        "app/main.py": "from fastapi import FastAPI, Depends\nfrom .routers import billing\n"
                       "app = FastAPI(dependencies=[Depends(verify_api_key)])\n"
                       "app.include_router(billing.router)\n",
        "app/routers/billing.py":
            "from fastapi import APIRouter, Depends\n"
            'router = APIRouter(prefix="/billing", dependencies=[Depends(require_role)])\n'
            '@router.post("/refund")\nasync def refund(user=Depends(get_current_user)):\n    ...\n',
    })
    route = routes["POST /billing/refund"]
    assert [g.where for g in route.guards] == ["app", "router", "parameter"]
    assert route.authorized


def test_only_decorators_below_the_route_decorator_wrap_the_handler(tmp_path):
    # A decorator ABOVE @app.post wraps what the route registered, not the
    # registered function: it does not protect the route.
    routes = _resolve(tmp_path, {
        "app/views.py": "@login_required\n@app.post('/a')\ndef a():\n    ...\n\n"
                        "@app.post('/b')\n@login_required\ndef b():\n    ...\n",
    })
    assert not routes["POST /a"].authenticated
    assert routes["POST /b"].guard(R.AUTHN).where == "decorator"


def test_test_doubles_are_not_routes(tmp_path):
    routes = _resolve(tmp_path, {
        "app/test_x.py": '@mock.patch("app.services.charge")\ndef test_charge(m):\n    ...\n',
    })
    assert routes == {}


# --- guard classification ----------------------------------------------------------

@pytest.mark.parametrize("code,expected", [
    ("requireAdmin", R.AUTHZ),
    ('requireRole("admin")', R.AUTHZ),
    ("isAdmin", R.AUTHZ),
    ("get_current_active_superuser", R.AUTHZ),
    ("PermissionsDependency([OrgMember])", R.AUTHZ),
    ("requireAuth", R.AUTHN),
    ("passport.authenticate('jwt', { session: false })", R.AUTHN),
    ("auth.required", R.AUTHN),
    ("auth('manageUsers')", R.AUTHN),
    ("checkJwt", R.AUTHN),
    ("protect", R.AUTHN),
    ("get_current_user", R.AUTHN),
    # Attach an identity but reject no one (found on hackathon-starter):
    ("passport.initialize()", None),
    ("passport.session()", None),
    ("clerkMiddleware()", None),
    ("auth.optional", None),
    ("expressjwt({ secret, credentialsRequired: false })", None),
    # Arguments are not the callee (found on node-express-boilerplate):
    ("validate(authValidation.register)", None),
    # Routers are not guards, whatever they are named:
    ("adminRouter", None),
    ("authorsRouter", None),
    ("loadAuthor", None),
    ("cors()", None),
    ("express.json()", None),
    ("csrfProtection", None),
])
def test_guard_classification(code, expected):
    assert R.classify_guard(code) == expected


def test_express_currentuser_middleware_only_attaches_an_identity():
    assert R.classify_guard("currentUser", express=True) is None
    assert R.classify_guard("requireAuth", express=True) == R.AUTHN
    assert R.classify_guard("get_current_user") == R.AUTHN


def test_inline_handler_bodies_need_an_explicit_check():
    assert R.classify_guard("(req, res) => { if (!isAdmin(req.user)) return res.sendStatus(403); }",
                            body=True) == R.AUTHZ
    assert R.classify_guard("(req, res) => res.status(401).json(unauthorized())",
                            body=True) is None
    assert R.classify_guard("(req, res) => res.json({ auth: req.headers.authorization })",
                            body=True) is None


def test_the_handler_name_is_not_a_guard(tmp_path):
    routes = _resolve(tmp_path, {
        "src/admin.ts": 'import { Router } from "express";\nconst router = Router();\n'
                        'router.get("/admin/superusers", listSuperusers);\n'
                        'router.get("/admin/roles", (req, res) => { if (hasRole(req.user, "x")) ok(); });\n',
    })
    assert not routes["GET /admin/superusers"].guards
    assert routes["GET /admin/roles"].guard(R.AUTHZ).where == "handler"


# --- matching -----------------------------------------------------------------------

def test_path_matching():
    route = (("lit", "users"), ("param", ":id"))
    assert R.match_path(route, (("lit", "users"), ("lit", "42"))) == "param"
    assert R.match_path(route, (("lit", "orders"), ("lit", "42"))) is None
    prefixed = (("expr", "settings.API_V1_STR"), ("lit", "items"))
    assert R.match_path(prefixed, (("expr", "settings.API_V1_STR"), ("lit", "items"))) == "exact"
    # Two different unknown prefixes are never assumed equal.
    assert R.match_path(prefixed, (("expr", "OTHER_PREFIX"), ("lit", "items"))) is None
    assert R.match_path(prefixed, (("lit", "api"), ("lit", "items"))) is None


def test_rows_from_a_scan_before_v080_still_resolve(tmp_path):
    legacy = [{"kind": "route", "name": "GET /admin/a", "path": "src/a.ts", "start_line": 3,
               "sha256": None, "metadata_json": json.dumps({
                   "method": "GET", "path": "/admin/a", "framework": "express",
                   "handlers": '"/admin/a", requireAdmin, handler'})},
              {"kind": "route", "name": "POST /items", "path": "app/items.py", "start_line": None,
               "sha256": None, "metadata_json": json.dumps({
                   "method": "POST", "path": "/items", "framework": "fastapi"})}]
    routes = {f"{r.method} {r.path}": r for r in R.resolve_routes(legacy)}
    assert routes["GET /admin/a"].authorized
    assert routes["POST /items"].mount == R.UNRESOLVED
