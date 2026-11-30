"""End to end: claims over routes as the application serves them (v0.8.0).

Scan -> verify -> freshness -> review, through the CLI and real git history.
"""

import json
import subprocess
from pathlib import Path

from typer.testing import CliRunner

from devtime.cli import app
from devtime.db import connection
from devtime.intelligence import concepts
from devtime.intelligence import verification as ver
from devtime.review_flow import run_review

runner = CliRunner()


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")


def _scan(root: Path, monkeypatch) -> None:
    monkeypatch.chdir(root)
    if not (root / ".devtime").exists():
        assert runner.invoke(app, ["init"]).exit_code == 0
    assert runner.invoke(app, ["scan"]).exit_code == 0


def _verify(slug: str):
    conn = connection.connect()
    try:
        return ver.verify_claim(conn, slug)
    finally:
        conn.close()


SERVER = (
    'import express from "express";\n'
    'import { requireAdmin } from "./auth";\n'
    'import adminRouter from "./routes/admin";\n'
    "const app = express();\n"
    'app.use("/admin", requireAdmin, adminRouter);\n'
)
SERVER_NO_GUARD = SERVER.replace("requireAdmin, adminRouter", "adminRouter")
ADMIN_ROUTES = (
    'import express from "express";\n'
    "const router = express.Router();\n"
    'router.get("/reports", listReports);\n'
    'router.post("/reports/purge", purgeReports);\n'
    "export default router;\n"
)
FASTAPI_ADMIN = (
    "from fastapi import APIRouter, Depends\n"
    "from app.deps import get_current_active_superuser\n\n"
    'admin_router = APIRouter(prefix="/admin")\n\n'
    '@admin_router.get("/users", dependencies=[Depends(get_current_active_superuser)])\n'
    "def list_users():\n    return []\n\n"
    '@admin_router.delete("/users/{user_id}")\n'
    "def delete_user(user_id: int, admin=Depends(get_current_active_superuser)):\n"
    "    return {}\n"
)


# --- the case v0.7.0 could not see ---------------------------------------------

def test_mounted_admin_routers_are_admin_surface_and_their_guards_count(tmp_path, monkeypatch):
    # v0.7.0 reported NOT_APPLICABLE here: the /admin prefix lives on the mount
    # and APIRouter, and `@admin_router.get` was not recognized as a route.
    _write(tmp_path, {
        "src/server.ts": SERVER,
        "src/routes/admin.ts": ADMIN_ROUTES,
        "app/api/admin.py": FASTAPI_ADMIN,
    })
    _scan(tmp_path, monkeypatch)
    result = _verify("admin-authorization")
    assert result.status == ver.SUPPORTED
    assert "4 of 4" in result.why[0]
    observations = " ".join(e.observation for e in result.supporting)
    assert ("GET /admin/reports is guarded by requireAdmin (where its router is "
            "mounted, src/server.ts:5)") in observations
    assert "src/server.ts" in result.dependencies


def test_removing_the_mount_guard_is_reported_with_the_served_path(tmp_path, monkeypatch):
    _write(tmp_path, {"src/server.ts": SERVER_NO_GUARD, "src/routes/admin.ts": ADMIN_ROUTES})
    _scan(tmp_path, monkeypatch)
    result = _verify("admin-authorization")
    assert result.status == ver.WEAK
    assert any("GET /admin/reports (src/routes/admin.ts)" in m for m in result.missing)
    assert any("not proof" in w for w in result.why)
    assert result.contradictions == []


def test_editing_only_the_mount_file_makes_the_admin_result_stale(tmp_path, monkeypatch):
    _write(tmp_path, {"src/server.ts": SERVER, "src/routes/admin.ts": ADMIN_ROUTES})
    _scan(tmp_path, monkeypatch)
    assert runner.invoke(app, ["verify", "admin-authorization"]).exit_code == 0
    _write(tmp_path, {"src/server.ts": SERVER_NO_GUARD})
    _scan(tmp_path, monkeypatch)
    conn = connection.connect()
    try:
        freshness, changed = ver.freshness_for(conn, "admin-authorization")
    finally:
        conn.close()
    assert freshness == ver.STALE
    assert changed == ["src/server.ts"]


# --- write route authentication ------------------------------------------------

WRITE_APP = (
    'import express from "express";\n'
    'import orders from "./routes/orders";\n'
    'import auth from "./routes/auth";\n'
    "const app = express();\n"
    'app.use("/auth", auth);\n'
    'app.post("/webhooks/stripe", stripeWebhook);\n'
    'app.get("/health", ok);\n'
    "app.use(requireAuth);\n"
    'app.use("/orders", orders);\n'
)
ORDERS = (
    'import { Router } from "express";\nconst router = Router();\n'
    'router.post("/", createOrder);\nrouter.delete("/:id", cancelOrder);\n'
    "export default router;\n"
)
AUTH_ROUTES = (
    'import { Router } from "express";\nconst router = Router();\n'
    'router.post("/login", login);\nrouter.post("/signup", signup);\n'
    'router.post("/refresh-token", refresh);\nexport default router;\n'
)


def test_write_routes_supported_through_app_wide_auth(tmp_path, monkeypatch):
    _write(tmp_path, {"src/app.ts": WRITE_APP, "src/routes/orders.ts": ORDERS,
                      "src/routes/auth.ts": AUTH_ROUTES})
    _scan(tmp_path, monkeypatch)
    result = _verify("mutating-routes-authenticated")
    assert result.status == ver.SUPPORTED
    assert result.why[0].startswith("2 of 2 write route(s)")
    exempt = next(w for w in result.why if "public by design" in w)
    for label in ("POST /auth/login", "POST /auth/signup", "POST /auth/refresh-token",
                  "POST /webhooks/stripe"):
        assert label in exempt
    assert "is authenticated by requireAuth (application-wide" in result.supporting[0].observation


def test_a_write_route_mounted_before_the_auth_middleware_is_weak(tmp_path, monkeypatch):
    app_ts = WRITE_APP.replace('app.use("/auth", auth);\n',
                               'app.use("/auth", auth);\napp.use("/orders", orders);\n', 1)
    _write(tmp_path, {"src/app.ts": app_ts, "src/routes/orders.ts": ORDERS,
                      "src/routes/auth.ts": AUTH_ROUTES})
    _scan(tmp_path, monkeypatch)
    result = _verify("mutating-routes-authenticated")
    assert result.status == ver.WEAK
    assert any("POST /orders (src/routes/orders.ts)" in m for m in result.missing)


def test_identity_attaching_middleware_never_counts_as_auth(tmp_path, monkeypatch):
    # hackathon-starter: app.use(passport.session()) made every route look
    # authenticated. node-express-boilerplate: validate(authValidation.x) did.
    _write(tmp_path, {"app.js":
        'const express = require("express");\nconst app = express();\n'
        "app.use(passport.initialize());\napp.use(passport.session());\n"
        "app.use(clerkMiddleware());\n"
        'app.post("/orders", validate(authValidation.order), createOrder);\n'})
    _scan(tmp_path, monkeypatch)
    result = _verify("mutating-routes-authenticated")
    assert result.status == ver.WEAK
    assert "0 of 1" in result.why[0]


def test_fastapi_write_routes(tmp_path, monkeypatch):
    _write(tmp_path, {
        "app/main.py": "from fastapi import FastAPI\nfrom app.routers import items\n"
                       "app = FastAPI()\napp.include_router(items.router, prefix=\"/api\")\n",
        "app/routers/items.py":
            "from fastapi import APIRouter, Depends\nrouter = APIRouter(prefix=\"/items\")\n\n"
            '@router.post("/")\ndef create(user=Depends(get_current_user)):\n    ...\n\n'
            '@router.delete("/{item_id}")\ndef delete(item_id: int):\n    ...\n',
    })
    _scan(tmp_path, monkeypatch)
    result = _verify("mutating-routes-authenticated")
    assert result.status == ver.WEAK
    assert "1 of 2" in result.why[0]
    assert any("DELETE /api/items/{item_id}" in m for m in result.missing)


def test_no_write_routes_is_not_applicable(tmp_path, monkeypatch):
    _write(tmp_path, {"src/app.ts": 'import express from "express";\n'
                                    'const app = express();\napp.get("/items", list);\n'})
    _scan(tmp_path, monkeypatch)
    assert _verify("mutating-routes-authenticated").status == ver.NOT_APPLICABLE


def test_only_public_write_routes_is_not_applicable_and_says_which(tmp_path, monkeypatch):
    _write(tmp_path, {"src/app.ts": 'import express from "express";\nconst app = express();\n'
                                    'app.post("/login", login);\n'})
    _scan(tmp_path, monkeypatch)
    result = _verify("mutating-routes-authenticated")
    assert result.status == ver.NOT_APPLICABLE
    assert any("POST /login" in w for w in result.why)


def test_unresolvable_routing_styles_are_unknown_not_weak(tmp_path, monkeypatch):
    _write(tmp_path, {"app/api/orders/route.ts":
        "export async function POST(req: Request) {\n  return Response.json({});\n}\n"})
    _scan(tmp_path, monkeypatch)
    result = _verify("mutating-routes-authenticated")
    assert result.status == ver.UNKNOWN
    assert any("cannot resolve yet" in w for w in result.why)


# --- route test association on served paths ------------------------------------

def test_tests_requesting_the_served_path_associate(tmp_path, monkeypatch):
    _write(tmp_path, {
        "src/app.ts": 'import express from "express";\nimport users from "./users";\n'
                      'const app = express();\napp.use("/api/users", users);\n',
        "src/users.ts": 'import { Router } from "express";\nconst router = Router();\n'
                        'router.get("/:id", show);\nrouter.get("/me", me);\n'
                        'router.delete("/:id", remove);\nexport default router;\n',
        "tests/users.test.ts": 'import request from "supertest";\n'
                               'it("shows", async () => { await request(app).get("/api/users/42"); });\n'
                               'it("me", async () => { await request(app).get("/api/users/me"); });\n'
                               'it("rm", async () => { await request(app).delete(`/api/users/${id}`); });\n',
    })
    _scan(tmp_path, monkeypatch)
    result = _verify("route-test-coverage")
    assert result.status == ver.SUPPORTED
    reasons = " ".join(e.observation for e in result.supporting)
    # /api/users/me matches the literal route exactly, so it is not ALSO
    # credited to /:id; /api/users/42 is.
    assert "GET /api/users/:id has a test that requests or imports it " \
           "(tests/users.test.ts requests GET /api/users/42)" in reasons
    assert "requests DELETE /api/users/{id}" in reasons


def test_fstring_requests_match_a_runtime_prefix(tmp_path, monkeypatch):
    _write(tmp_path, {
        "app/main.py": "from fastapi import FastAPI\nfrom app.routers import items\n"
                       "app = FastAPI()\napp.include_router(items.router, prefix=settings.API_V1_STR)\n",
        "app/routers/items.py": 'from fastapi import APIRouter\nrouter = APIRouter(prefix="/items")\n'
                                '@router.get("/{item_id}")\ndef show(item_id: int):\n    ...\n'
                                '@router.post("/")\ndef create():\n    ...\n',
        "tests/test_items.py": "def test_show(client):\n"
                               '    client.get(f"{settings.API_V1_STR}/items/{item.id}")\n',
    })
    _scan(tmp_path, monkeypatch)
    result = _verify("route-test-coverage")
    assert "1 of 2" in result.why[0]
    # The untested route's full URL depends on a value DevTime cannot know.
    assert any("POST /{settings.API_V1_STR}/items" in m for m in result.missing)
    assert any("computed at runtime" in w for w in result.why)


# --- review, concepts, CLI ------------------------------------------------------

def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def test_review_attributes_a_guard_removed_from_the_mount(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "core.autocrlf", "false")
    _write(repo, {"src/server.ts": SERVER, "src/routes/admin.ts": ADMIN_ROUTES})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "drop-guard")
    _write(repo, {"src/server.ts": SERVER_NO_GUARD})
    _git(repo, "commit", "-q", "-am", "drop the admin guard")

    report = run_review(repo, "main")
    regressions = {t["claim_id"]: t for t in report["transitions"] if t["kind"] == "regression"}
    assert set(regressions) == {"admin-authorization", "mutating-routes-authenticated"}
    admin = regressions["admin-authorization"]
    assert (admin["base_status"], admin["head_status"]) == ("SUPPORTED", "WEAK")
    # The route file did not change; the mount did, and the review says so.
    assert admin["changed_evidence"] == ["src/server.ts"]


def test_router_variable_names_do_not_create_concepts(tmp_path, monkeypatch):
    # Route-resolution metadata is kept out of concept matching: a router named
    # adminRouter is structure, not evidence of an admin feature.
    _write(tmp_path, {"src/r.ts": 'import { Router } from "express";\n'
                                  "const adminRouter = Router();\n"
                                  'adminRouter.get("/reports", list);\n'})
    _scan(tmp_path, monkeypatch)
    names = {c["name"] for c in concepts_list()}
    assert "Admin Permissions" not in names


def concepts_list():
    conn = connection.connect()
    try:
        return [dict(r) for r in conn.execute("SELECT name FROM concepts").fetchall()]
    finally:
        conn.close()


def test_cli_lists_and_verifies_the_new_claim(tmp_path, monkeypatch):
    _write(tmp_path, {"src/app.ts": WRITE_APP, "src/routes/orders.ts": ORDERS,
                      "src/routes/auth.ts": AUTH_ROUTES})
    _scan(tmp_path, monkeypatch)
    listing = runner.invoke(app, ["verify", "--list"])
    assert "mutating-routes-authenticated" in listing.stdout
    out = runner.invoke(app, ["verify", "mutating-routes-authenticated", "--json"])
    assert out.exit_code == 0
    payload = json.loads(out.stdout)
    data = payload["results"][0] if "results" in payload else payload
    assert data["claim_id"] == "mutating-routes-authenticated"
    assert data["status"] == "SUPPORTED"
