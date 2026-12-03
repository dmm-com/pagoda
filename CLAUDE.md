# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Pagoda (formerly AirOne) is an entity/metadata management platform with flexible data-structure, relations, and ACL. Backend is Django + DRF, frontend is React + TypeScript + Material-UI.

## Build, Lint, and Test Commands

### Lite mode (no containers at all) — prefer this while iterating
`tools/test_local.sh --sqlite` (below) removes the MySQL container. Lite mode
removes the other two as well: an in-process search index replaces
Elasticsearch and kombu's `memory://` replaces RabbitMQ, so nothing has to be
started, and it covers the dev server rather than only tests.

- **Whole suite, one process per app (mirrors CI's matrix):** `tools/lite.sh test`
  — writes `.pagoda-lite/testlogs/results.json` (per-app counts, durations,
  failing test names) so you do not have to parse stdout. Its concurrency
  budget is shared across all worktrees, so parallel agents throttle each
  other instead of thrashing the machine; override with `PAGODA_TEST_JOBS`.
- **One target:** `tools/lite.sh test entry.tests.misc.test_service`
- **Dev server on this checkout's own port:** `tools/lite.sh init` then `tools/lite.sh run`
- **Show this checkout's slot/port/paths:** `tools/lite.sh info`
- **Is my dev server up?** `tools/lite.sh status`
- **Any manage.py command:** prefix with `PAGODA_LITE=1`

Migrations are generated, not committed; `lite.sh` creates them when missing
and regenerates them when models have changed, so a fresh or freshly-rebased
worktree needs no extra step.

The pieces compose, so `AIRONE_ES_BACKEND=inmemory tools/test_local.sh --sqlite
<target>` also runs container-free.

Do NOT run every app in a single `manage.py test` process — some apps leave
process-global state behind and the combined run reports failures CI never
sees. See `docs/content/getting_started/lite_mode.md` for the fidelity limits
(search scoring is approximate; escalate to the real stack before shipping
search-semantics changes).

### Backend (Python/Django)
- **Run all tests for an app:** `uv run python manage.py test <app_name>`
- **Run a specific test:** `uv run python manage.py test <app_name>.tests.<test_file>.<TestClass>.<test_method>`
- **Fast local test runs:** `tools/test_local.sh <target>...` — serial + `--keepdb`
  (skips ~28s of test-DB creation per run; local Docker MySQL/ES is I/O-bound so
  `--parallel` is slower here, while CI keeps using `--parallel`). The test DB is
  isolated per checkout, so parallel worktrees/sessions don't corrupt each other.
  Use `tools/test_local.sh --fresh <target>` after changing models/migrations.
- **Fastest (development iteration):** `tools/test_local.sh --sqlite <target>...`
  runs against in-memory SQLite. SQL round-trips dominate local test time, so
  this cuts the whole backend suite from ~19min to ~3min (entity: 99s → 14s).
  Migrations run in-memory each time; `--keepdb`/DB isolation are unnecessary.
  SQLite runs go through `airone/db/backends/sqlite_pagoda`, which restores the
  MySQL behaviour Django's stock SQLite backend drops — integer-range
  validators, case-insensitive text comparison and `__regex` case folding — so
  those no longer diverge. Elasticsearch semantics still can, so keep running
  the final pre-push check against the real stack or rely on CI.
- **Lint (ruff):** `uv run ruff check .`
- **Type check:** `PAGODA_LITE=1 uv run mypy .` shows all current diagnostics.
  CI runs `uv run python tools/mypy_ratchet.py --base-ref <git-ref>` and fails
  only when the diagnostic multiset grows relative to that revision. It uses
  the current checkout's mypy configuration and dependencies for both runs.
  This is a source-regression gate: configuration or toolchain changes can
  alter both measurements and may cancel out diagnostic changes. Git-detected
  file renames are normalized before comparison.
- **Generate test data:** `uv run python tools/generate_testdata.py`

### Frontend (TypeScript/React)
- **Build:** `npm run build`
- **Build production:** `npm run build:production`
- **Lint:** `npm run lint` (eslint + biome + knip)
- **Fix lint:** `npm run fix`
- **Run tests:** `npm run test`
- **Run specific test:** `npm run test -- -t "test name pattern"`
- **Watch mode:** `npm run watch`

### Local mutation checks for coding agents

After ordinary Vitest tests pass for changed behavior, use the mutation
runner to check whether the assertions detect plausible regressions. Set up
the frontend dependencies and run the following on macOS or Linux with Node 24+.

```bash
npm ci --prefix tools/mutation --ignore-scripts
npm run test:mutation -- --since HEAD
```

Use `HEAD` for uncommitted changes or the target branch or base commit for
committed changes. The runner compares against the merge base and includes
mutants reached by or imported from changed tests. The command prints the
source scope. Repeat `--include <frontend-source-path>` to replace the
default scope. Use `--all` to check the entire selected scope or seed a
baseline before changing tests. Keep the same scope and toolchain for
comparisons. The default time budget is 120 seconds.

Read `.mutator/pagoda/runs/<run>/agent.json` and select up to three gaps
relevant to the change. For `notReached`, exercise a path that reaches the
code. For `notInfected`, choose input that distinguishes the mutant. For
`notDetected`, assert the observable outcome required by the issue, API
contract, or user-facing behavior. Rerun the ordinary test and then recheck
with `--only <id>` and the same source scope. Verify which assertion caught
the mutation before reporting it. Explain any equivalent mutant in terms of
observable behavior.

Inspect `run.log` if setup or the baseline fails (exit 4) or if the hard
deadline expires (exit 124). An empty selection, pending mutants, timeouts,
or warnings limit the evidence. Use the results as local review feedback.

### API Client Generation
- **Generate client:** `npm run generate:client`
- **Generate custom client:** `npm run generate:custom_client`

### API Client Generation Workflow

The generated TypeScript client is committed in
`frontend/src/apiclient/autogenerated/`. After changing the API schema, run
`npm run generate:client` and include the generated changes in the same PR.
CI regenerates the client and fails on any added, modified, or deleted file.
No separate API client package release or dependency bump is needed.
Core code imports from `apiclient/autogenerated`; extension applications import
API types and enums from `@dmm-com/pagoda-core` or
`@dmm-com/pagoda-core/apiclient` (all original generated names).
Custom API generation uses `frontend/src/apiclient/custom_autogenerated/`.

## Architecture

### Django Apps
All models with access control inherit from `acl.models.ACLBase`. Core domain apps:
- **entity/** - Entity/schema definitions (EntityAttr, Entity)
- **entry/** - Data records (Entry, AttributeValue, AliasEntry)
- **acl/** - Access control layer (ACLBase permission system)
- **user/** - Custom User model (extends AbstractUser)
- **group/**, **role/** - User grouping and RBAC
- **job/** - Async job tracking with Celery (JobOperation enum defines 22+ operation types)
- **trigger/** - Conditional triggers on entry operations
- **webhook/** - Event notifications to external systems
- **category/** - Categorization system
- **dashboard/** - Dashboard views

### API Versions
- **api_v1/** - Primary REST API at `/api/v1/` (entity, entry, job, user endpoints)
- **api_v2/** - Plugin-focused API at `/api/v2/` (custom_view and plugin handlers)

### Frontend (`frontend/src/`)
- **pages/** - Page components (routes under `/ui/`)
- **components/** - Reusable React components
- **hooks/** - Custom hooks (usePage, usePagodaSWR, etc.)
- **routes/** - Route configuration (entity-scoped: `/ui/entities/{entityId}/entries/*`)
- **repository/** - API client (AironeApiClient)
- **plugins/** - Frontend plugin integration

### Plugin System
- **plugin/sdk/** - Independent plugin SDK (`pagoda_plugin_sdk`, separate from Django)
- **plugin/examples/** - Sample plugins (hello-world, cross-entity)
- **airone/plugins/override_manager.py** - Registry for operation overrides (CREATE/RETRIEVE/UPDATE/DELETE/LIST)
- **airone/lib/plugin_dispatch.py** - `PluginOverrideMixin` intercepts ViewSet actions and routes to plugin handlers
- **Request flow:** Request → PluginOverrideMixin._dispatch_override → override_registry → handler(OverrideContext)

### Custom View System
- **custom_view/** - Optional app for extending without forking
- Registered at `/api/v1/advanced/` and `/api/v2/custom/`
- Custom views take precedence over default views
- `custom_view/lib/task.py` defines CUSTOM_TASKS for job system integration

### Key Infrastructure
- **Elasticsearch** (`airone/lib/elasticsearch.py`) - Advanced search, auto-indexing on entry changes
- **Celery** - Heavy operations (import/export/indexing) are async via job/ app
- **MySQL** with read-replica routing via `django-replicated` (5s write pin)
- **Authentication** - LDAP (`airone/auth/ldap.py`), SAML, social auth, token auth
- **Settings** - `airone/settings_common.py` (base), `airone/settings.py` (Dev/Prd configurations via django-configurations)

### Operational Scripts (`tools/`)
- `clear_and_initdb.sh` - Database initialization
- `register_user.sh` - User creation
- `generate_client.sh` - API client codegen (OpenAPI → TypeScript)
- `initialize_es_document.py`, `sync_es_index.sh` - Elasticsearch management

## Code Style Guidelines
- **Python:** PEP 8, max 100 chars (ruff), type annotations encouraged
- **TypeScript:** Strict typing, ESLint + Biome rules
- **Comments and documentation:** Write in English only
- **Imports:** All imports at file top. No mid-function imports except for circular dependency prevention (e.g., Entity model import inside plugin mixin methods)
- **Frontend naming:** PascalCase for components, camelCase for variables/functions
- **Frontend imports:** Group by external/internal, sort alphabetically

## Pull Requests

Use [the PR template](.github/pull_request_template.md) when creating or updating a
PR. Read the existing body before editing and preserve relevant context and issue
links. Keep the English Why and What sections aligned with the current diff. Add
a How section only when a decision or trade-off needs context beyond the diff.
Skip details a reviewer or review agent can readily infer from the code.

When using `gh pr create` or `gh pr edit`, pass the completed body with
`--body-file`.
