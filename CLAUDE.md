# CLAUDE.md - Orange Copy Paste Backend

The cloud-sync API for the Orange Copy Paste desktop app. It is a stateless relay and store
for end-to-end encrypted data: FastAPI + Supabase (Postgres + GoTrue Auth) + Redis + S3/R2,
Python 3.14+, managed with **uv**. It lives in its own repo
(`RoverTools-Orange-Copy-Paste-Backend`), cloned inside the app repo's folder, which
ignores it (not a submodule). The workspace root `CLAUDE.md` applies here too; it holds the copy rules, git
rules and doc ownership.

**Every doc and every user-facing string here follows the workspace writing guide, with no
exceptions:**
[`docs/writing-docs.md`](https://github.com/NotRover/RoverTools-Orange-Copy-Paste-App/blob/main/docs/writing-docs.md)
in the app repo (`../docs/writing-docs.md` when cloned inside it). That covers
the README, everything in `docs/`, the HTML pages and emails in `src/web/templates/`,
announcement text, and error messages a person reads. Decide the kind of page before
writing it, and run the guide's "Checklist before merging a doc change" before calling a change done. This repo
does not keep its own copy of the guide.

**Owns:** the wire contract (`docs/architecture.md`), host and deployment
(`docs/DEPLOY.md`), and announcements (`docs/ANNOUNCEMENTS.md`).
**Not here:** client internals (app `docs/architecture.md`), who may do what (workspace
`docs/permissions.md`), and end-user how-to (the website). Link to those homes; never
restate them.

## Working notes

Context is lossy: compaction and long sessions wash out earlier detail. On any multi-step or
multi-file task (especially a contract change, a migration, or anything touching auth),
keep a todo list for tracking and a working-notes file for the reasoning instead of trusting
the context window to hold it.

- **File:** `.scratch/<YYYY-MM-DD>-<topic-slug>.md`, at the workspace root when this repo is
  cloned inside the app repo, else at this repo's root. Gitignored; never commit it. One
  file per task, reused across sessions.
- **Contents, terse:** goal and issue/PR link, plan checklist, decisions with a one-line
  reason, current state and next step, key files as `path:line`, which repo(s) each change
  lands in, checks run so far and their results, open questions.
- **Discipline:** create it early. Update it after each meaningful step, including
  approaches ruled out and why, and prune stale notes. After a compaction, re-read it before
  acting. Delete it once the work ships.

## The contract

`docs/architecture.md` is the readable form of the wire contract. It covers routes,
payloads, DDL, socket events and the crypto envelope. Read it before changing anything
that crosses the wire, and update it in the same commit. A wire change is a two-repo change
(this repo and the app) until you have checked otherwise.

- **Supabase owns identity.** This service verifies tokens and never signs one.
- **The server holds no key that opens anything it stores.** All crypto is client-side.
- **Deletes travel as tombstones.** There is no delete route for entries.
- **Device-scoped routes go through the shared dependencies** in `src/dependencies.py`.
  Never re-parse a token inside a route.

## Layout

- `src/main.py` - app composition and router mounting. `src/version.py` - API/service
  versions and route prefixes; never hardcode `/api/v1`.
- `changelog/` - one file per server release. A change to the wire adds a line to the file
  of the current `SERVICE_VERSION`, in the same commit.
- One package per domain, named for what it does and never for a version: `auth/`, `keys/`,
  `accounts/`, `sync/`, `tracing/`, `user_settings/`, `spaces/`, `blobs/`, `admin/`,
  `announcements/`, `web/`. Each has `router_v1.py`, `schemas_v1.py`, `service.py` and
  `models.py` as needed. A new domain follows the same layout. Code several packages share sits at
  the top of `src/`. Routers stay thin, with HTTP concerns in the route and logic in the
  domain service.
- **Files that define the API carry its version:** `router_v1.py` holds routes and
  `schemas_v1.py` what they take and return. `src/api/v1.py` lists every v1 router; a new
  router is added there. Services, models and helpers are shared by every version, so they
  carry none. Neither do routes that are never versioned: the probes and discovery in
  `admin/router.py`, `web/` and `realtime.py`.
- **A change that would break an existing app never edits a `_v1` file.** Add a `_v2` file
  beside it, and a `src/api/v2.py` that mounts it with every `_v1` router that did not
  change. A new route or an optional field is not a break and goes in v1.
- **Every new version says what it changes from the one before**, in three places: the first
  lines of each `_vN` file and of `src/api/vN.py`, the version table in `docs/architecture.md`
  section 5.0, and the release's changelog file. A new encryption format does the same in
  section 7.6.
- Schemas go in the package's `schemas_v1.py`, never inside a router or a service.
- Three kinds of settings: `config.py` is the environment, `operating_settings.py` is what an
  operator changes while the server runs, `user_settings/` is a user's own encrypted blob.
- `src/realtime.py` - the WebSocket endpoint, the in-process hub, Redis pub/sub fan-out and
  presence.
- `migrations/versions/` - Alembic revisions. `tests/` - pytest, one module per domain.
- `Dockerfile`, `docker-compose.yml` (dev), `docker-compose.prod.yml`, `caddy/`, `deploy/` -
  the self-hosted VPS stack. See `docs/DEPLOY.md`.

## Migrations: a deploy never migrates

The VPS deploy rebuilds and rolls out the image but runs no Alembic step. A merged revision
has not reached the database until someone applies it, and until then the route that
needs it fails with `relation ... does not exist`. The **Migrate database** workflow
previews pending DDL on any push to `main` that touches `migrations/**`. Applying is a
separate, deliberate dispatch. Write and review migrations freely, but **never run them
against a real database without explicit approval.**

## Commands

Always go through `uv run`, because `ruff` and `ty` are not on the venv PATH.

- Lint: `uv run ruff check src`
- Types: `uv run ty check src`
- Tests: `uv run pytest`
- Run: `uv run uvicorn src.main:app --reload`, or the full stack with `docker-compose up`

## Verification

- Any Python change: `uv run ty check src` and `uv run ruff check src`, with every error
  fixed. Run `uv run pytest` for logic changes. Use `# type: ignore` only for a documented
  third-party-stub false positive.
- Any doc, template, email or user-facing message: the writing guide's "Checklist before merging a doc change",
  with every item passing.
- `uv run` can rewrite `uv.lock`. If the task was not a dependency change, restore it with
  `git checkout -- uv.lock`.

## Git

Whether a change goes straight to `main` or gets a PR follows the workspace root
`CLAUDE.md` (the Git & Repos section); a PR is a draft against `main`. Keep
commits scoped to this repo. Never bundle a backend change with a parent-repo commit. Never push or apply migrations without explicit
approval.
