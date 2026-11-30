# Limitations

DevTime is an early, local-first V0. It is deliberately honest about what it cannot
do. Read this before trusting any single output.

## 1. Current limitations

- DevTime is a **heuristic scanner**, not a full semantic compiler or type-aware
  analyzer. It reasons from patterns in code, paths, tests, configs, and docs.
- **Closed concept ontology.** V0 only detects six supported concept families
  (Authentication, Billing Webhooks, Background Jobs, Data Export, Admin Permissions,
  File Uploads). It does **not** discover arbitrary domain concepts. Anything else is
  out of scope.
- **Word-sense detection is heuristic.** Gates reduce false positives (a job *title*
  is not a Background Job; an avatar *URL* is not a File Upload; a calendar
  *subscription* is not a Billing Webhook), but they are pattern-based and imperfect.
- It builds **local repository memory** only. There is no cloud, no team sync, and
  no shared state between machines.
- There is **no UI**. DevTime is a command-line tool.
- **Understanding Debt is a product signal, not an objective universal truth.** It is
  a useful, explainable heuristic for "how well can this concept be explained from
  evidence?" - not a grade of code quality.

## 2. Accuracy limitations

- **False positives are possible.** DevTime may name or claim a concept that is not
  really there. The file-local evidence gating reduces this, but cannot eliminate it.
- **False negatives are possible.** DevTime may miss a real concept whose evidence it
  cannot parse (e.g. an unsupported framework or an unusual code style).
- Confidence scores and Understanding Debt are **relative heuristics**, calibrated on
  fixtures, not absolute measurements.

## 3. Framework coverage limitations

- DevTime is currently strongest on repositories that resemble its fixtures:
  **TypeScript / JavaScript (Express routers and mounts, `router.route()`
  chains, Next.js App Router)** and **Python (FastAPI routers, `include_router`,
  `Depends`; Celery-style workers)**.
- Frameworks **not** yet parsed include NestJS, Django, Flask, Rails, Spring, Go
  HTTP frameworks, and many others. On these, detection degrades to weak,
  dependency-level evidence (and DevTime should say so via uncertainty).

## 4. Risk review limitations

- `dtc risk --diff` is **advisory**. It is not a gate and must not block PRs.
- It reviews a git diff against local memory using heuristics; it does not prove a
  change is broken, and it can both miss real risks and surface ones that turn out to
  be fine.
- Risk findings are keyed to a **narrow** set of known change classes (e.g. JWT
  algorithm weakening; retry/idempotency on billing webhooks). Most changes to a known
  concept return **`unsupported_change_class`** - meaning "a tracked file changed but
  V0 has no rule for this change; review it manually" - not a clean bill of health.
- The result states are explicit: `review_failed`, `no_findings`,
  `unsupported_change_class`, `finding`. A git failure is `review_failed`, never
  `no_findings`.

## 5. Privacy and security boundaries

- DevTime runs locally: **no network access and no code execution during a scan.**
- Ignored directories are pruned before traversal; ignored files and secrets are
  excluded from evidence by design.
- These are engineering boundaries enforced by code and tests, **not** a formal
  security guarantee or audit. Review `dtc doctor --privacy` output for your repo.

## 6. AI and MCP limitations

- **No AI provider is wired.** DevTime never calls a model. AI narration is an
  intentional future option, not part of V0.
- **MCP transport is read-only and narrow (v0.1.2).** `dtc mcp start` runs a local
  stdio server exposing three read tools (list_concepts, explain_concept,
  get_context_pack). No write tools, no network listener, no source code returned.
  The rest of the planned tool surface is not implemented yet.

## 6b. Verification limitations (experimental)

- Five built-in claims (route-test-coverage, admin-authorization,
  mutating-routes-authenticated, billing-webhook-signature, jwt-authentication).
  User-defined claims are not supported yet, deliberately.
- Route test association accepts a test that requests the route's served path or
  imports the route's implementation. It is still a static association, not
  execution coverage. A request built from a variable or a helper is not
  resolved; a route whose full URL DevTime could not determine is reported as
  unresolved rather than untested.
- Guards are resolved along the chain that serves a route (v0.8): the route's own
  middleware, `router.use(...)` before it, the mount that serves its router, and
  application-wide middleware registered before that mount for Express;
  `Depends`/`Security` on the route, its parameters, its `APIRouter`,
  `include_router`, and the app for FastAPI. WEAK means DevTime found no
  connected evidence, never that a route is confirmed unprotected.

## 6c. Route resolution limitations (v0.8)

- Express mounts are followed through relative ESM and CommonJS imports. A path
  alias (`@/routes/admin`, tsconfig `paths`), a re-export through an index file,
  or a router produced by a function call (`makeRouter()`) is not followed; its
  routes are reported as declared on an unmounted router, and a guard applied at
  that mount is not visible.
- Mounts registered in a loop are resolved only for the common shape of a
  `forEach` over an array literal of `{ path, route }` objects in the same file.
- FastAPI `include_router` targets are resolved through `from ... import`
  statements. A router reassigned to another variable (`router = admin_router`)
  or re-exported from a package `__init__.py` is not followed.
- A prefix computed at runtime is kept as an expression such as
  `{settings.API_V1_STR}`, not evaluated. Two different expressions are never
  assumed to be equal.
- Guards are recognized by the name of the middleware or dependency they call.
  A custom guard with an unusual name (`gatekeeper`) is not recognized, and a
  middleware named like a guard is trusted to behave like one. Known attach-only
  middleware (`passport.session()`, `clerkMiddleware()`, `auth.optional`, an
  Express `currentUser`) is not counted as authentication.
- A check written inside a named handler function is not read. A check written
  inline in the route's handler is, when it calls an explicit check such as
  `isAdmin(...)` or `hasRole(...)`.
- Next.js route handlers, NestJS guards, Flask blueprints, and Django views are
  not resolved yet. Next.js write routes make the write-route claim UNKNOWN.
- Routes named like public endpoints (login, signup, token, password reset,
  OAuth callback, webhook, health) are excluded from the write-route claim when
  no guard was found on them. They are always listed so a reader can check them.
- Billing webhook signature verification is connected per handler by file.
  Verification reached through an imported helper is not resolved yet.
- Verification is rule-driven over scanner signals; it inherits every scanner
  coverage limitation listed here.
- Statuses mean "per DevTime's evidence rules", not formal proof or a security
  guarantee. See [VERIFICATION.md](VERIFICATION.md).
- Behavior evidence comes from executable code only: comments and string
  literals are blanked by a small lexer before calls are matched. It is a lexer,
  not a parser: code inside template-literal interpolations is blanked too, and
  a JavaScript regex literal containing a quote can occasionally confuse it. It
  errs toward hiding evidence, never inventing it.
- Documentation is read as documentation of the repository. A project whose docs
  discuss a technology (for example DevTime's own release notes about its JWT
  claim) can show that claim as WEAK rather than NOT_APPLICABLE.

## 6d. Change review limitations (v0.7)

- `dtc review` compares commits. Uncommitted changes are not part of either
  snapshot; the review warns when they exist.
- Each snapshot is scanned with the ignore rules committed at that commit. A
  local, untracked `.devtimeignore` is not applied, and files excluded by
  `export-ignore` in `.gitattributes` are not part of a snapshot.
- A shallow clone cannot provide the merge base. In GitHub Actions use
  `fetch-depth: 0`.
- Transitions come from the same static analysis as `dtc verify`, with the same
  limits. A regression is a signal to look, not a verdict.

## 7. Performance limitations

- Scans prune ignored directories before traversal, which makes them fast on typical
  repos (sub-second on the demo; ~0.5s on a 355-file real repo).
- **Very large repositories can take much longer.** Private reviewers saw scans of
  tens of seconds to several minutes on large monorepos (tens of thousands of files).
  `dtc scan` prints a local progress heartbeat and a boundary report (files scanned,
  pruned directories, skipped files, duration); this is local only - no telemetry.
- Detection is single-pass and in-process; there is no incremental/cached scan yet.

## 8. What is intentionally not built yet

To keep V0 trustworthy rather than large, the following are deliberately **out of
scope** for now:

- git-history signals (freshness, ownership, lineage from commits)
- write-enabled MCP tools (the wired transport is read-only)
- an AI provider integration
- a UI
- cloud, team sync, and enterprise policy layers
- billing, auth, and multi-user features

---

*Trust before novelty. DevTime aims to be embarrassingly clear about both its promise
and its limits.*
