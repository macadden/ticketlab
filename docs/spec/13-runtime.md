# 13 · Runtime and dependency watch

TicketLab runs on Python 3.14. This file records why, the known risks of that choice, the rules
and tests that keep them under control, and how dependencies and vulnerabilities are watched.
Facts below were last checked on 2026-12-30; re-check them in every watch run instead of trusting them.

## Pinned runtime

| Where | Value |
| --- | --- |
| Backend, Celery workers, Beat | CPython 3.14, patch pinned in `backend/.python-version` and `lambdas/.python-version` (currently `3.14.11`, at or above the CPython floor below); `requires-python = ">=3.14,<3.15"` |
| Docker base images | `python:3.14.<patch>-slim-<debian release>`, full tag pinned, never `latest` or a bare `3.14` |
| Lambdas | `python3.14` runtime, `arm64`, Amazon Linux 2023 |
| SAM build image | `public.ecr.aws/sam/build-python3.14` |
| uv | `0.14.0` runs everywhere: `backend/Dockerfile` (`ghcr.io/astral-sh/uv:0.14.0`), `UV_VERSION` in `.github/workflows/ci.yml` and `runtime-watch.yml`, and developer machines (by convention). The floor, `required-version = ">=0.13.7"` under `[tool.uv]` in `backend/` and `lambdas/` `pyproject.toml`, is lower on purpose: it is the uv Dependabot runs ("uv and Dependabot"). Since 0.14.0, uv refuses to lower a lockfile revision written by a newer uv, so mixed versions fail instead of silently dropping lock fields |

Support windows: CPython 3.14 gets bugfix releases until 2027-10 and security fixes until 2030-10;
3.13 has been security-only since 2026-10. Lambda `python3.14` deprecation is scheduled for
2029-06-30. Sources: <https://devguide.python.org/versions/>,
<https://docs.aws.amazon.com/lambda/latest/dg/lambda-python.html>.

Do not move to 3.15 until Celery declares support for it and the Lambda runtime and SAM build
image exist; record the move in an ADR.

## Version floors

| Package | Floor | Reason |
| --- | --- | --- |
| CPython | 3.14.11 | 2026-12-08 maintenance release carrying about 15 security fixes: bundled libexpat 2.10/2.11, unbounded memory growth in asyncio TLS, `http.cookies` `;` injection (CVE-2026-16052), NUL bytes in `getaddrinfo` (CVE-2026-116566), imaplib STARTTLS, and a hashlib `-fips` fetch bug that affects only 3.14.10 (CVE-2026-119170). Installing it with uv needs uv 0.13.15 or later. `pip-audit` does not check the interpreter, so `test_interpreter.py` does. Raise it with every CPython release that carries security fixes, whether or not python.org labels it a security release |
| `celery` | 5.7.0 | First final release that officially supports CPython 3.14 (classifier, 2026-11-05); needs kombu 5.7 and billiard 4.3.2. It hard-pins `python-dateutil==2.9.0.post0` (pure Python), which is why that package is below its latest major |
| `pydantic` | 2.14.2 | 2.12 was the first release with 3.14 support (Pydantic V1 does not work on 3.14); 2.14.2 fixes GHSA-qpmf-fgh3-ff25 and GHSA-3r8g-cqwr-jr29 (`extra="allow"` paths) |
| `asyncpg` | 0.31 | First release with 3.14 support |
| uv | 0.13.7 | The uv Dependabot runs. A higher floor makes every Dependabot `uv` job fail with `tool_version_not_supported` (seen on 2026-12-21 with `>=0.14.0`, for all 10 packages), which stops Dependabot version and security updates for both uv projects; never raise it above Dependabot's uv ("uv and Dependabot"). Enforced by `required-version = ">=0.13.7"` under `[tool.uv]` in both `pyproject.toml` (an older uv refuses to run the project) and pinned by `tests/runtime/test_lockfiles.py`; `test_interpreter.py` does not check it, because uv is a tool, not an installed package. The project itself runs 0.14.0 ("Pinned runtime"). Installing CPython 3.14.11 needs uv 0.13.15 or later, so a developer on 0.13.7 to 0.13.14 cannot install the pinned interpreter and must upgrade uv. The 0.14.0 breaking changes were reviewed on 2026-12-20 and none affects this repository. The most relevant here: uv no longer lowers a lockfile revision (keep local, image and CI on the same uv), wheels are checked more strictly (duplicate entries, invalid script names), and `uv cache prune` needs a valid `CACHEDIR.TAG` (setup-uv `enable-cache` prunes; uv-created caches have it). The rest are in the [uv 0.14.0 release notes](https://github.com/astral-sh/uv/releases/tag/0.14.0) |
| `structlog` | 26.1.0 | Logging library (`14-logging.md`, ADR 0009); 26.1.0 lists Python 3.14 in its classifiers (checked 2026-10-23 on PyPI) |
| Any other package | a release with cp314 wheels, or pure Python with 3.14 in its classifiers or CI | Avoid source builds and untested combinations |

**Source-build exception (decided 2026-11-10).** `cryptography` publishes no macOS x86_64 wheels since
49.0.0 (2026-06-12; 48.0.1 was the last). It is the only package allowed to build from source, only on
Intel-Mac development machines, and only while every shipped artifact (backend images, Lambda
packages, CI) keeps installing prebuilt Linux wheels (manylinux abi3 for x86_64 and aarch64 exist). It
covers both uv projects: `lambdas/` (through moto, test-only) and `backend/` (from Day 4,
`pyjwt[crypto]` for EdDSA; Day 2 adds plain `pyjwt`, because HS256 needs no `cryptography`).
The build needs a Rust toolchain (rustup), listed as a prerequisite in `infra/README.md`: install it
before Day 4 on an Intel Mac. Pinning
`cryptography<49` was rejected: it would hold a security-critical library back. A watch run re-checks
whether macOS x86_64 wheels return; any other source build is still a finding.

**Dev-only exception: `docker` (decided 2026-11-10).** `docker` 7.2.0, pulled in by `testcontainers`
for the integration tests, lists no 3.14 classifier and docker-py's CI stops at 3.12. It is pure
Python, test tooling only (never in an image or a Lambda), and the integration suite exercises it on
3.14. Accepted on those conditions; each watch run re-checks whether a release declares 3.14.

## Risk register

| ID | Risk | Rule (where it is enforced) | Guard | Revisit when |
| --- | --- | --- | --- | --- |
| R-01 | Celery's 3.14 support is new (official only since 5.7.0) | Floor 5.7.0; tasks at module level with runtime-importable annotations (`rules/backend.md`, `celery-task` skill) | `tests/runtime/test_celery_runtime.py`; `tests/integration/test_worker_noop.py`; scenario tests Expiry and Worker crash | Any Celery 5.7.x release note mentions 3.14, PEP 649 or billiard's start method |
| R-02 | Pydantic has limited support for complex deferred annotations (models in functions, nested scopes) | Models at module level (`rules/backend.md`, `rules/lambdas.md`, `backend-endpoint` skill) | `tests/runtime/test_models_runtime.py` | Pydantic closes issue #12080 or a release note changes 3.14 support |
| R-03 | PEP 649 changes how FastAPI, Pydantic, SQLAlchemy and Celery read annotations | No `from __future__ import annotations`; no `TYPE_CHECKING`-only types in runtime annotations; floors above | `tests/runtime/test_annotations_runtime.py` | Any upgrade of those four libraries |
| R-04 | `python3.14` Lambda cold starts could be slower than on earlier runtimes | Measure the `Init Duration` after the first deploy and record it in `infra/README.md` (`rules/lambdas.md`) | Manual measurement during `/aws-provision` | A function's `Init Duration` exceeds 1 s, or the checkin p95 latency degrades |
| R-05 | On Linux, `ProcessPoolExecutor` now defaults to `forkserver`, so parent globals are not inherited | No process pools in `app/` or `lambdas/`; if needed, explicit `mp_context` plus an ADR (`rules/backend.md`) | `tests/runtime/test_no_process_pools.py` | Someone needs CPU parallelism outside Celery |
| R-06 | A dependency or the interpreter gets a published vulnerability | Watch procedure below; fixes reported before they are applied | `pip-audit`, `npm audit`, Dependabot alerts, scheduled CI | Every watch run |

**R-05 note: billiard on macOS (found 2026-11-10).** billiard 4.3.2 starts Celery's prefork children
with `spawn` on macOS (`billiard/context.py`, celery/celery#9894) and with `fork` on Linux. Celery's
prefork fast path expects forked children, so a worker run directly on a Mac fails every task
(`ValueError: not enough values to unpack (expected 3, got 0)` in `fast_trace_task`). Production and
compose workers run Linux images and fork, which `tests/integration/test_worker_noop.py` asserts
(`ForkPoolWorker`) with the image built from `backend/Dockerfile`. No host workaround was confirmed:
`FORKED_BY_MULTIPROCESSING=1` was tested and still fails, billiard has no start-method override, and
`set_start_method("fork")` in `app/` is what R-05 forbids. On a Mac, run workers through compose
(`infra/README.md`). Re-tested on Celery 5.7.0 (2026-11-10, time-boxed): its `process_initializer`
now sets up non-forked children, so the `ValueError` is gone and the worker logs each task as
succeeded, but the per-message results never reached the client; host workers on a Mac stay
unsupported. `worker_pool_start_method` (new in 5.7) only selects `spawn`, it cannot force `fork`.
Revisit when billiard or Celery changes its macOS start method.

## Guard tests

They live in `backend/tests/runtime/`, carry `@pytest.mark.runtime` (registered in
`pyproject.toml`), run in CI and are protected like `tests/security/`: repair the code, never the
assertion. Create each one as soon as the code it guards exists (the first two on Day 1).

| File | Asserts |
| --- | --- |
| `test_interpreter.py` | `sys.version_info[:2] == (3, 14)`, the patch at or above the CPython floor, and the installed versions of the Python packages in the floors table are at or above their floor (the uv floor is enforced by `required-version` and pinned by `test_lockfiles.py`) |
| `test_ids.py` | `new_id()` returns `uuid.UUID` with `version == 7`; consecutive ids sort in creation order |
| `test_annotations_runtime.py` | No module under `app/` contains `from __future__ import annotations`; `typing.get_type_hints` succeeds for every FastAPI route endpoint and dependency; `sqlalchemy.orm.configure_mappers()` succeeds |
| `test_models_runtime.py` | Every `BaseModel` subclass in `app/` (and in each Lambda) is complete (`__pydantic_complete__`) and its JSON schema builds; an AST scan finds no `BaseModel` or ORM class defined inside a function |
| `test_celery_runtime.py` | Every task in `05-async.md` is registered with its queue; `inspect.signature` and `typing.get_type_hints` work for each task function; in integration (testcontainers RabbitMQ), a real worker runs `expire_reservation` for an unknown reservation id and finishes as a no-op |
| `test_lockfiles.py` | `required-version` in both `pyproject.toml` is `>=` the uv Dependabot runs (0.13.7), and both `uv.lock` files are lockfile `version = 1` with `revision` at most 5, the highest uv 0.13.7 writes ("uv and Dependabot") |
| `test_no_process_pools.py` | An AST scan of `app/` and `lambdas/` finds no `ProcessPoolExecutor`, `multiprocessing.Pool` or `set_start_method` without an explicit `mp_context` |

## Watch procedure

Run `/runtime-watch` (it delegates to `runtime-watch-agent`, which is read-only):

- on Day 1, once `uv.lock` exists;
- after every `uv add`, `uv remove`, `uv lock --upgrade` or `npm install`;
- before every `/release-and-push`;
- at least every 14 days while the project is active.

Two reminders make the last two triggers hard to miss (both built on Day 1C):

- **In Claude Code sessions:** a `SessionStart` hook (a script under `.claude/hooks/`, registered in
  `.claude/settings.json`). It reads the date in the first column of the last row of the "Watch log"
  table below. When that date is 14 or more days before today (UTC), it reports
  `runtime-watch last run N days ago — run /runtime-watch`, and otherwise it says nothing. It is
  read-only, makes no network calls, never blocks or fails session start, and reports a single line
  if the table cannot be parsed, rather than staying silent.
- **Outside sessions:** a step in `.github/workflows/runtime-watch.yml` compares
  `backend/.python-version` with the latest CPython 3.14.x release published on python.org. It fails
  the job when a newer patch exists, so GitHub emails the owner, and it names both versions. A
  newer patch is handled like any watch finding: report, suggest the bump, and raise the CPython
  floor once the user agrees. It never edits files.

The run checks:

1. The interpreter: latest 3.14.x on python.org, whether the pinned patch is behind it, and any CPython security release since the last run.
2. The "Revisit when" column of the risk register: Celery 5.7.x notes, Pydantic 3.14 notes, the Lambda deprecation table, and whether the SAM build image still exists.
3. Vulnerabilities: `cd backend && uv run pip-audit`, the `lambdas/` lock (`uv export --frozen --format requirements-txt --no-emit-project` from `lambdas/`, then `uv run pip-audit --disable-pip -r <file>` from `backend/`), `uv run pip-audit -r ../lambdas/<name>/requirements.txt` for each Lambda, and `cd frontend && npm audit --omit=dev` (skipped, with a note, while `frontend/package-lock.json` does not exist).
4. Drift: `cd backend && uv tree --outdated --depth 1` and `cd frontend && npm outdated`; any package below a floor is a finding.
5. Guard tests: `cd backend && uv run pytest -q -m runtime`.

## Handling a finding

The watch never changes code, locks or configuration. It reports, suggests, and waits for the user.

| Severity | Examples | Response |
| --- | --- | --- |
| Critical | Exploitable CVE in a package reachable from the API, Lambdas or workers; CPython security release for a flaw the project uses | Tell the user at once; suggest the smallest fixed version; stop other work until the user decides |
| High | CVE with a fix in a direct dependency; a guard test failing | Report in the same session with the suggested fix |
| Medium | Package below a floor; a risk register "Revisit when" condition met; pinned CPython patch behind | Report and propose the upgrade for the next working day |
| Low | Outdated but supported package; documentation drift in this file | List it |

Every suggested fix must:

- keep business flows, business rules, API contracts, the domain model and every S-xx control unchanged;
- prefer the smallest version change that fixes the issue (patch before minor, minor before major);
- name the files that would change (`pyproject.toml`, `uv.lock` through `uv add`, `requirements.txt`, Dockerfile tag, SAM template) and the commands to validate it (`check all`, `-m runtime`, `-m scenario`);
- if the only fix changes behaviour or a public interface, say so plainly, propose an ADR, and never apply it without the user's explicit agreement;
- if no fix exists yet, propose a mitigation (disable the affected feature flag, restrict the input) and the date to re-check.

## Notifications outside Claude Code sessions

Configured on Day 1 together with CI, so GitHub notifies the owner by email even when no session is open:

- `.github/dependabot.yml` for `uv` (`/backend` and `/lambdas`), `docker` (`/backend`, the Dockerfile base images), `docker-compose` (`/infra`, the image tags in `compose.local.yml`) and `github-actions` (`/`, actions pinned by commit SHA); `pip` for each `/lambdas/<name>` is added on Day 5 as each function ships its `requirements.txt`, and `npm` (`/frontend`) on Day 6 once `frontend/package-lock.json` exists. The `uv` and `docker-compose` ecosystem values were checked against GitHub's "Supported ecosystems and repositories" page on 2026-12-20. Ignore rules keep each dependency on its designed version line ("Dependabot update policy"), and the `uv` updates work only while the uv floor matches Dependabot's uv ("uv and Dependabot"). Dependabot alerts and security updates are enabled in the repository settings once the repository is on GitHub. Dependabot pull requests are suggestions: they are merged only after `check all` and the runtime and scenario tests pass.
- `.github/workflows/runtime-watch.yml` scheduled weekly (and on `workflow_dispatch`) running `pip-audit` (backend, the `lambdas/` lock through `uv export`, and each `lambdas/<name>/requirements.txt`), `npm audit --omit=dev`, `pytest -m runtime` and the CPython patch check from "Watch procedure" (`scripts/check_cpython_patch.py`, which reads the python.org downloads API); a failure emails the owner. Every step runs even when an earlier one fails, so one run shows every finding. The `npm audit` step runs only when `frontend/package-lock.json` exists (the frontend starts on Day 6), and the same condition applies to it in the CI workflow.
- Pre-commit (`.pre-commit-config.yaml`, installed with `make hooks`): ruff check and format from `backend/uv.lock`, and the official gitleaks hook. `pre-commit` is a backend dev dependency; its `golang` hook bootstraps Go when the machine has none (pre-commit 3.0+). `.gitleaks.toml` extends the default rules and allow-lists only `lambdas/tests_shared/log_vectors.json`, whose values are fake by design.
- `.github/workflows/ci.yml` on every push and pull request: `make lint`, `make test` (integration tests included), `pytest -m runtime`, `uv lock --check` of both projects with Dependabot's uv ("uv and Dependabot"), the same `pip-audit` and conditional `npm audit` steps, and gitleaks over the full history. CI and pre-commit use the same gitleaks release (v8.30.1): pre-commit pins the hook repository by commit (`rev: <sha> # frozen: v8.30.1`), and CI checks the downloaded archive against a SHA-256 pinned in the workflow, so a moved tag or a replaced release asset fails instead of running. The lock check, audit and gitleaks steps run even when an earlier step failed (`if: ${{ !cancelled() }}`).

## uv and Dependabot

Dependabot runs its own uv, older than the project's. On 2026-12-21 its failed `uv` jobs reported
`"supported-versions": "0.13.7"` (GitHub's "Supported ecosystems and repositories" table said v0.11
that day; the job's own report wins). Three checks keep its version and security updates for `uv`
working:

| Check | Where | Why |
| --- | --- | --- |
| `required-version = ">=0.13.7"` | `[tool.uv]` in `backend/` and `lambdas/` `pyproject.toml` | Dependabot reads it: a floor above its uv fails every `uv` job with `tool_version_not_supported` (2026-12-21, with `>=0.14.0`) |
| Lockfile `revision` at most 5 | `tests/runtime/test_lockfiles.py` | uv 0.13.7 writes revision 5 and predates the 0.14.0 refusal to lower a revision: on a newer revision it would rewrite the lock and silently drop fields |
| `uv lock --check --python 3.14` with uv 0.13.7 on both projects | CI step "Locks accepted by Dependabot's uv" (`DEPENDABOT_UV_VERSION` in `ci.yml`) | Checks what Dependabot actually does, including what a revision number cannot show (a newer `[tool.uv]` setting, a lock 0.13.7 would write differently). On 2026-12-21 uv 0.13.7 accepted both locks and rewrote them byte for byte |

When GitHub moves Dependabot to a newer uv (its job logs show the version), raise
`required-version`, `DEPENDABOT_UV_VERSION` in `ci.yml` and the two constants in
`test_lockfiles.py` together, never above Dependabot's uv. Upgrading the project's own uv
(Dockerfile, `UV_VERSION`) needs no change here, unless the new uv writes a higher lock revision:
then `test_lockfiles.py` fails on the next relock and the upgrade waits for Dependabot.

**Resolved: the CPython patch for Dependabot (2026-12-21).** Both `.python-version` files pin
3.14.11, a patch Dependabot does not have. Its first run, on 74d0e14, selected CPython 3.14.10
through pyenv without complaint, and its first `uv` run after the floor change, on 16e4fd7,
succeeded and opened pull requests: uv 0.13.7 in Dependabot accepts the 3.14.11 pin with 3.14.10
installed. Locally, uv 0.13.7 with only 3.14.10 available stops with "No interpreter found for
Python 3.14.11", so Dependabot does not resolve the interpreter the way a plain `uv lock` does;
if a later Dependabot `uv` job fails that way, reopen this point.

## Dependabot update policy

`.github/dependabot.yml` ignores the update levels the design rules out; every other update,
patches included, still opens a pull request, merged only after `check all` and the runtime and
scenario tests pass.

| Dependency | Ecosystem (directory) | Ignored | Allowed | Reason |
| --- | --- | --- | --- | --- |
| `python` image | `docker` (`/backend`) | minor, major | patch (3.14.x) | CPython stays on 3.14; moving to 3.15 needs an ADR ("Pinned runtime") |
| `postgres` image | `docker-compose` (`/infra`) | major | minor | PostgreSQL 16, as RDS (`08-aws.md`). Dependabot reads `16.16` as major.minor, so PostgreSQL's own patch releases (16.17) arrive as "minor" |
| `redis` image | `docker-compose` (`/infra`) | major | minor, patch | Redis 7 (`.claude/rules/infra.md`); 6.2 or later for `ZADD GT` (`05-async.md`) |
| `rabbitmq` image | `docker-compose` (`/infra`) | minor, major | patch (4.3.x) | Stays on 4.3: 4.4 was not adopted (Watch log, 2026-11-10 and 2026-12-20) |
| `uv` image, `uv` packages, GitHub Actions | `docker`, `uv`, `github-actions` | nothing | all | Floors and guard tests catch what matters; a uv that writes a higher lock revision fails `test_lockfiles.py` |

GitHub's documentation does not say how ignore rules treat tag suffixes (`-slim-trixie`, `-trixie`,
`-management`). The first Dependabot pull requests (2026-12-21) kept the suffix and compared the
numbers as semver, which these rules rely on; the next run confirms that only allowed levels arrive.

The integration tests read the image tags from `infra/compose.local.yml`
(`docker compose config --no-interpolate --format json` in `tests/integration/conftest.py`), so a
`docker-compose` pull request runs them on the new image instead of on a duplicated tag.
`--no-interpolate` needs no `infra/.env` and never reads local secrets; image tags must therefore
not use variables, which the conftest checks.

To close an unwanted Dependabot pull request, comment `@dependabot ignore this major version` (or
`minor version`). GitHub stores that condition outside the repository
(`@dependabot show <dependency> ignore conditions` lists it), so a lasting rule also belongs in
`dependabot.yml` and in the table above.

## Watch log

Append one row per `/runtime-watch` run; never rewrite earlier rows.

| Date (UTC) | CPython | Celery | Findings (critical / high / medium / low) | Follow-up |
| --- | --- | --- | --- | --- |
| 2026-10-23 | 3.14.9 latest; 3.13 security-only | 5.6.3 stable, 5.7.0rc1 | Initial assessment: R-01..R-05 recorded, no code yet | Create guard tests and CI on Day 1 |
| 2026-11-03 | 3.14.10 latest (3.14.8, .9 and .10 security releases); venv was on 3.14.7; 3.15 released 2026-10-09 | 5.6.3 stable, 5.7.0rc1 (no final) | 1 / 0 / 0 / 4: CPython 3.14.7 behind security releases (critical); pydantic GHSA-qpmf-fgh3-ff25 and GHSA-3r8g-cqwr-jr29, locked 2.14.2 not affected (low); no interpreter patch guard (low); annotations and models guards possibly due (low); 3.15 doc drift (low). `pip-audit` clean, no drift, `-m runtime` 7 passed | Done the same day: uv 0.13.7, CPython 3.14.10 pinned in `.python-version`, CPython floor 3.14.10 and pydantic floor 2.14.2 with guard tests. Pending: annotations and models guards (Day 1C), Lambda and npm audits once those projects exist |
| 2026-11-10 | 3.14.10 latest (no new security release since 2026-10-25); 3.15.2 latest 3.15; Lambda python3.15 in preview, no SAM build-python3.15 | 5.6.3 locked at the start; 5.7.0 final 2026-11-05 (3.14 classifier, kombu 5.7, billiard 4.3.2) | 0 / 0 / 1 / 5: Celery 5.7.0 final available, R-01 revisit met (medium); docker 7.2.0 (dev-only, via testcontainers) lists no 3.14 classifier or CI (low); patch drift pydantic 2.14.3, fastapi 0.162.3, ruff 0.17.4, click 8.5.1 (low); rabbitmq 4.4.0 available, 4.3.7 is the current 4.3 patch (low); Celery 5.7 `worker_pool_start_method` to re-test against the R-05 macOS note (low); doc drift (low). `pip-audit` clean (backend; lambdas lock via `uv export`); all pinned image tags at their current patch; cryptography still has no macOS x86_64 wheels (exception holds); `-m runtime` 22 passed | Done the same day: Celery 5.7.0 (floor raised; it hard-pins python-dateutil 2.9.0.post0), docker dev-only exception recorded, R-05 note re-tested on 5.7.0 (host workers on a Mac still unsupported), doc dates updated. Not applied: patch bumps (optional), rabbitmq 4.4. Pending: per-Lambda requirements audits, npm audit (Day 6) |
| 2026-12-20 | 3.14.11 latest (2026-12-08, maintenance release with ~15 Security entries: libexpat 2.10/2.11, asyncio TLS memory growth, http.cookies, getaddrinfo, imaplib STARTTLS); pinned 3.14.10; uv >= 0.13.15 needed to install it; 3.15.3 latest 3.15; Lambda python3.15 and SAM build-python3.15 now available | 5.7.0 locked and latest (no 5.7.x since 2026-11-05; classifiers stop at 3.14) | 0 / 0 / 3 / 5: CPython 3.14.10 behind 3.14.11 security fixes (medium); filelock 4.2.7 with 30 advisories fixed in 4.3.0, dev-only via pre-commit and pip-audit[filecache], local-account preconditions, fails pip-audit in CI (medium); postgres 16.15 behind 16.16 (2026-11-12, ~40 CVEs) in compose and integration tests (medium); rabbitmq 4.3.9 available (low); patch drift pydantic 2.14.4, fastapi 0.168.3, sqlalchemy 2.1.10, uvicorn 0.58.0, ruff 0.17.8, moto 5.2.7 (low); ci.yml skipped the audits and gitleaks after an earlier failing step (low); doc drift: line 5 date, watch step 3 omitted the lambdas lock audit (low); run 40 days after the last (low). Day 1C additions (pre-commit 4.7.0, cfgv 3.5.0, distlib 0.4.5, identify 2.6.20, nodeenv 1.12.0, python-discovery 1.9.15, virtualenv 21.19.0) meet the 3.14 rule. Lambdas lock audit clean; no per-Lambda requirements or frontend yet; cryptography 51.0.1 and docker 7.2.0 exceptions hold; `-m runtime` 22 passed | Done the same day: filelock 4.3.3 (`uv lock --upgrade-package filelock==4.3.3`, lock-only; `pip-audit` clean for backend and the lambdas lock), `if: ${{ !cancelled() }}` on the ci.yml audit and gitleaks steps, watch step 3 lists the lambdas lock audit. Then, approved the same day: uv 0.14.0 everywhere (Dockerfile, both workflows, local); CPython 3.14.11 pinned in `backend/` and `lambdas/` `.python-version` and the Dockerfile images, floor raised to 3.14.11 (`test_interpreter.py`); `postgres:16.16-trixie` in compose, the integration conftest and the Day 8 note; "last checked" date updated. Not applied by decision: rabbitmq 4.3.9 (stays on 4.3.7) and the optional patch bumps. Pending: per-Lambda requirements audits (Day 5), npm audit (Day 6), R-04 measurement (AWS week) |
| 2026-12-20 | 3.14.11 latest (no release since 2026-12-08); pinned 3.14.11 in `backend/` and `lambdas/` and both Dockerfile images; `check_cpython_patch.py` exit 0 | 5.7.0 locked and latest (kombu 5.7.0, billiard 4.3.2 latest) | 0 / 0 / 0 / 3: uv floor has no guard (`test_interpreter.py` covers Python packages only; no `required-version` in `[tool.uv]`) (low); uv floor reason names 8 of the 23 breaking changes in 0.14.0, all 23 re-checked and none applies; setup-uv cache prune now needs `CACHEDIR.TAG`, present in uv-created caches (low); drift beyond the first run's list: pydantic-settings 2.16.4, redis 8.2.1, httpx 0.29.0, mypy 2.5.0, packaging 26.4, pytest-asyncio 1.5.0, transitive filelock 4.7.0 (low). Second run after the approved bumps (uv 0.14.0, CPython 3.14.11, postgres 16.16-trixie): pins consistent (no 0.13.7, 3.14.10 or 16.15 outside history rows and test fixtures); `python:3.14.11-slim-trixie` and `postgres:16.16-trixie` published 2026-12-19; locks still revision 5; `pip-audit` clean (backend and lambdas lock); `-m runtime` 22 passed. rabbitmq 4.3.9 and the optional patch bumps not applied by decision | Done the same day: `required-version = ">=0.14.0"` under `[tool.uv]` in both `pyproject.toml`, the uv floor row says what enforces it, and its reason names only the most relevant breaking changes with a link to the release notes. Pending: confirm the first CI run's setup-uv cache step on uv 0.14.0; per-Lambda requirements audits (Day 5), npm audit (Day 6), R-04 measurement (AWS week) |
| 2026-12-21 | 3.14.11 latest (no release since 2026-12-08); pinned 3.14.11 in `backend/` and `lambdas/` `.python-version` and both Dockerfile stages; 3.15.3 latest 3.15 | 5.7.0 locked and latest (no 5.7.x; changelog unchanged) | 0 / 0 / 0 / 2: patch drift in backend, with fastapi now 0.168.4 and the rest as on 2026-12-20 (low); lambdas dev drift: moto 5.2.7, transitive cryptography 51.0.1 over locked 50.0.2 (low). Pre-push check for the first `/release-and-push` (23 commits, HEAD 74d0e14). `pip-audit` clean (backend; lambdas lock via `uv export`); no per-Lambda requirements or frontend yet; floors met; uv 0.14.0 and `required-version` in both projects; static code-rule scan clean; cryptography (no macOS x86_64 wheels in 51.0.1) and docker 7.2.0 (classifiers up to 3.12) exceptions hold; Pydantic #12080 still open; Lambda `python3.14` deprecation 2029-06-30 and `sam/build-python3.14` listed; `-m runtime` 22 passed | None required before the push. Not applied by decision: the optional patch bumps and rabbitmq 4.3.9. Pending: confirm the first CI run (setup-uv cache step on uv 0.14.0, audits, gitleaks) once the push lands; turn on Dependabot alerts and security updates in the GitHub repository settings; per-Lambda requirements audits (Day 5), npm audit (Day 6), R-04 measurement (AWS week) |
| 2026-12-27 | 3.14.11 latest (no release since 2026-12-08); pinned 3.14.11 in `backend/` and `lambdas/` `.python-version` and both Dockerfile stages; 3.15.3 latest 3.15 | 5.7.0 locked and latest (kombu 5.7.0, billiard 4.3.2; no 5.7.x since 2026-11-05) | 0 / 0 / 0 / 2: optional drift: fastapi 0.169.0, sqlalchemy 2.1.10, uvicorn 0.58.0, httpx 0.29.0, mypy 2.5.0, packaging 26.4, ruff 0.17.8, testcontainers 4.16.0, moto 5.2.7, transitive starlette 1.11.2 over locked 1.10.0 (low); doc drift: line 5 date, rabbitmq 4.3.9 recorded as not applied (low). Run after merging six Dependabot PRs (ae7834e..717a1c2): fastapi 0.168.3, pydantic 2.14.4, pydantic-settings 2.16.4, redis 8.2.1, pytest-asyncio 1.5.0, rabbitmq 4.3.9-management; starlette unchanged. rabbitmq 4.3.9 patches GHSA-gp2g-v9wg-cxqx (moderate) and four low advisories checked. redis 8.2.1 is within kombu's `redis` extra (>=6.4.0,<9.0.0), which the lock does not enforce. R-03 revisit met, guards pass; Pydantic #12080 still open; cryptography and docker exceptions hold; `pip-audit` clean (backend; lambdas lock via `uv export`); `make lint` clean; `make test` 200 passed (backend, integration included) and 1 passed (lambdas); `-m runtime` 26 passed; CI on 717a1c2 confirmed green (run #33, 2026-12-21, checked by the owner in GitHub Actions) | rabbitmq 4.3.9 adopted through Dependabot, superseding the 2026-12-20 decision to stay on 4.3.7. Not applied: the optional bumps. Pending: per-Lambda requirements audits (Day 5), npm audit (Day 6), R-04 measurement (AWS week) |
| 2026-12-27 | 3.14.11 latest (no release since 2026-12-08); pinned 3.14.11 in `backend/` and `lambdas/` `.python-version` and both Dockerfile stages | 5.7.0 locked and latest (kombu 5.7.0; no 5.7.x since 2026-11-05) | 0 / 0 / 0 / 2: `kombu[redis]` 5.7.0 pins `packaging==26.3` exactly, so packaging 26.4 cannot be taken until a kombu release drops the pin, already gone on its main branch (low); optional drift otherwise unchanged from the first run (low). Second run of the day, after `celery>=5.7.0` became `celery[redis]>=5.7.0` (no locked version changed; the lock now enforces redis >=6.4.0,<9.0.0, and packaging is a runtime dependency) and `pyjwt>=2.15.1` was added without `[crypto]`. pyjwt 2.15.1 is the latest, pure Python, with 3.14 in its classifiers and CI; no advisory found affects it (the 2026 ones are fixed in 2.13.0 to 2.15.0). Floors met; both locks revision 5; Pydantic #12080 still open; cryptography (no macOS x86_64 wheels in 51.0.1) and docker 7.2.0 exceptions hold; `pip-audit` clean (backend; lambdas lock via `uv export`); `-m runtime` 27 passed | None required. Not applied: the optional bumps. Pending: Rust toolchain on the Intel Mac before `pyjwt[crypto]` (Day 4), per-Lambda requirements audits (Day 5), npm audit (Day 6), R-04 measurement (AWS week) |
| 2026-12-28 | 3.14.11 latest (no release since 2026-12-08); pinned 3.14.11 in `backend/` and `lambdas/` `.python-version` and both Dockerfile stages; 3.15.3 latest 3.15 | 5.7.0 locked and latest (kombu 5.7.0; no 5.7.x since 2026-11-05) | 0 / 0 / 0 / 2: optional drift, with fastapi now 0.170.1 and the rest as on 2026-12-27 (low); fastapi 0.169.1 (parameters validated in Pydantic string mode) and 0.170.0 (automatic `HEAD` for `GET` routes) may change API behaviour, so review them before merging a bump (low). Pre-push check of six commits (6e8c472..1388c84) with no dependency, lock, Dockerfile or compose change. `pip-audit` clean (backend; lambdas lock via `uv export`); no per-Lambda requirements or frontend yet; floors met; both locks revision 5; static code-rule scan clean, `expire_reservation` included; Pydantic #12080 still open; cryptography and docker 7.2.0 exceptions hold; postgres 16.16, redis 7.4.12 and rabbitmq 4.3.9 at their current patch; `-m runtime` 44 passed | None required before the push. Not applied: the optional bumps. Pending: check whether Redis 7.4 gets the ACL fix released for 8.x on 2026-12-08 (no ACL users here), Rust toolchain on the Intel Mac before `pyjwt[crypto]` (Day 4), per-Lambda requirements audits (Day 5), npm audit (Day 6), R-04 measurement (AWS week) |
| 2026-12-29 | 3.14.11 latest (no release since 2026-12-08); pinned 3.14.11 in `backend/` and `lambdas/` `.python-version` and both Dockerfile stages; 3.15.3 latest 3.15 | 5.7.0 locked and latest (kombu 5.7.0; no 5.7.x since 2026-11-05) | 0 / 0 / 0 / 3: optional drift, with fastapi now 0.170.3 and the other direct packages as on 2026-12-28; the 0.169.1 and 0.170.0 review note still applies (low); the Redis ACL fix of 2026-12-08 is still not listed for 7.4, whose latest is 7.4.12 (low); doc drift: line 5 date (low). Pre-push check of one commit (4aed44d) with no dependency, lock or Dockerfile change; it adds the `beat` service (same backend image) and the `periodic` queue. Beat's health check uses `--enable-remote-control`, new in Celery 5.7. `pip-audit` clean (backend; lambdas lock via `uv export`); no per-Lambda requirements or frontend yet; floors met; both locks revision 5; static code-rule scan clean, `sweep_expired_reservations` and `reconcile_stock` included; Pydantic #12080 still open; cryptography and docker 7.2.0 exceptions hold; postgres 16.16, redis 7.4.12 and rabbitmq 4.3.9 at their current patch; `-m runtime` 49 passed | None required before the push. Not applied: the optional bumps. Pending: re-check Redis 7.4 for the ACL fix, Rust toolchain on the Intel Mac before `pyjwt[crypto]` (Day 4), per-Lambda requirements audits (Day 5), npm audit (Day 6), R-04 measurement (AWS week) |
| 2026-12-30 | 3.14.11 latest (no release since 2026-12-08); pinned 3.14.11 in `backend/` and `lambdas/` `.python-version` and both Dockerfile stages; 3.15.3 latest 3.15 | 5.7.0 locked and latest (kombu 5.7.0; no 5.7.x since 2026-11-05) | 0 / 0 / 0 / 3: optional drift, with fastapi now 0.170.6 and the other direct packages as on 2026-12-29; the 0.169.1 and 0.170.0 review note still applies (low); the Redis ACL fix of 2026-12-08 is still not listed for 7.4, whose latest is 7.4.12 (low); doc drift: line 5 date (low). Pre-push check of one documentation-only commit (9cf6331: ADRs 0016 and 0019 to 0021, roadmap) with no dependency, lock, Dockerfile or compose change. `pip-audit` clean (backend; lambdas lock via `uv export`); no per-Lambda requirements or frontend yet; floors met; both locks revision 5; static code-rule scan clean; Pydantic #12080 still open; Lambda `python3.14` deprecation 2029-06-30 and `sam/build-python3.14` listed; cryptography and docker 7.2.0 exceptions hold; postgres 16.16, redis 7.4.12 and rabbitmq 4.3.9 at their current patch; `-m runtime` 49 passed | None required before the push. Not applied: the optional bumps. Pending: re-check Redis 7.4 for the ACL fix, per-Lambda requirements audits (Day 5), npm audit (Day 6), R-04 measurement (AWS week) |
