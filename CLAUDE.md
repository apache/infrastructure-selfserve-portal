# CLAUDE.md

ASF self-serve portal (selfserve.apache.org): lets committers/PMCs request Jira & Confluence accounts,
create Jira projects / Confluence spaces, and queue mailing-list creation. Python [asfquart](https://github.com/apache/infrastructure-asfquart)
(Quart) backend in `server/`, static Bootstrap + vanilla-JS frontend in `htdocs/`. Deployed as a PipService.

This file is shared by the team. When Claude gets something wrong here, add a line so it doesn't happen again.

## Commands

```bash
docker compose build                                   # image with MySQL, Postgres, fake webmod, smtpd
docker compose up                                      # app on http://localhost:8000
docker compose exec selfserve docker-config/smtpd.sh   # capture outgoing email (separate terminal)
docker compose run --rm -p8000:8000 --entrypoint /bin/bash selfserve   # then docker-config/start.sh to restart app only
pip install -r requirements-dev.txt                    # pinned pylint/mypy, same as CI
pylint --recursive y server                            # lint (config: pylintrc)
mypy --ignore-missing-imports server                   # types
python -m pytest tests                                 # run from repo root
```

Host machines usually lack the deps (`bonsai` needs libsasl2/libldap) — run lint/tests inside the container.
CI runs on every push, Python 3.10: `.github/workflows/lint.yml` (pylint) and `typecheck.yml` (mypy) —
kept separate so each has its own README badge. `pylintrc` has `fail-under=10.0`, so **any** pylint
message fails the build. Run both before pushing. Bump tool versions only in `requirements-dev.txt`.

## Layout

- `server/server.py` → `app.main()`; the app **must run with cwd `server/`** (paths like `../htdocs`, `../roleaccounts.txt`, `../selfserve-portal.yaml` are relative to it).
- `server/app/endpoints/*.py` — one module per feature, registered by import in `endpoints/__init__.py`.
- `server/app/lib/` — `config` (YAML → module globals + LDAP/webmod/whimsy refresh loops), `middleware`, `email`, `log` (incl. Slack), `jira` (REST client), `utils` (validators), `tokens` (role-account bearer tokens).
- `server/email_templates/*.txt` — `subject\n--\nbody`, rendered with `str.format(**variables)`.
- `htdocs/*.html` — page *fragments*; `htdocs/js/selfserve.js` — all frontend logic.
- `documentation/*.md` — policy docs. Not rendered by the app; user-facing text lives in `htdocs/`.
- `docker-config/` — local-dev only (fake services, DB setup, `config.yaml` copied to `selfserve-portal.yaml`).

## How things work (gotchas)

- **HTML is compiled at startup**: each `htdocs/*.html` is wrapped in `htdocs/templates/master.html` and written to `htdocs/compiled/` (gitignored). Edits to HTML or `selfserve.js` need an app restart (SRI hashes for scripts are computed then too). Never edit `compiled/`.
- **Config loads at import time** (`lib/config.py`). Prod uses `/opt/selfserve-portal/selfserve-portal.yaml` if present, else `server/config.yaml`. Endpoint modules create SQLite tables in `storage.db_dir` on import.
- **Asserts are load-bearing**: modules raise if `__debug__` is false. Never run with `python -O`. Keep the `if not __debug__: raise` guard in new modules.
- **Validation idiom**: `assert cond, "user-facing message"` inside `try/except AssertionError as e: return {"success": False, "message": str(e)}`. Responses are JSON `{"success": bool, "message": str}`.
- **Auth**: `@asfquart.auth.require(any_of={R.pmc_member, R.root, ...})` with `from asfquart.auth import Requirements as R`; session via `await asfquart.session.read()`; form/JSON via `await asfquart.utils.formdata()`. Root (`session.isRoot`) generally bypasses project checks — preserve that.
- **Mailing lists are queued, not created**: requests are JSON files in `storage.queue_dir`; external tooling pulls them via `GET /api/queue` (role account) and removes with `?rm=<file>`.
- **Jira actions use the REST API** via `lib/jira.py` with a personal access token (`jira.token`). Don't go back to ACLI for Jira: it refuses most user/project actions with a token, and its password login predates Jira 10.2. Workflow schemes can't be listed over REST, so they are read from Jira's PostgreSQL.
- **Confluence actions shell out to ACLI** (`/opt/confluence-cli/acli.sh`) — only present in prod. Use `asyncio.create_subprocess_exec` with an argument list, never a shell string.
- Email templates use `str.format`: literal `{`/`}` must be doubled. Missing variables raise at send time.
- Anything touching email, Slack, LDAP, Jira, or Confluence hits **real ASF services** unless you're in the docker setup. Don't point a dev instance at prod config.

## Adding a feature

1. Endpoint module in `server/app/endpoints/`, add it to `endpoints/__init__.py`.
2. Page fragment `htdocs/<feature>.html` + functions in `selfserve.js` named `<feature>_<verb>` using the `GET`/`POST` helpers and `toast()`.
3. Link it from `htdocs/index.html` and the nav in `htdocs/templates/master.html`.
4. Email templates in `server/email_templates/`; policy doc in `documentation/`.

## Style

- Target Python 3.10 (pylint `py-version`); async everywhere in request paths.
- New source files get the ASF license header (copy from an existing file).
- Frontend: no build step, no npm, no frameworks. Bootstrap 5 + Font Awesome are vendored in `htdocs/`.
- Small PRs against `main`; reference the INFRA Jira ticket (`INFRA-12345: ...`) in commits when there is one.
