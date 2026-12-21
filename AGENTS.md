# AGENTS.md

Instructions for every AI coding agent in this repo: Claude Code, GitHub Copilot and Gemini/Antigravity.

## Project

`outfit-agent`: a Python CLI (uv, icalendar, recurring-ical-events) that picks a daily outfit
from the user's own closet using Open-Meteo weather, private ICS calendar feeds and outfit
history. It also adds items from photos of clothes and tags, picks from a subset of items,
plans trip packing and helps spend a shopping budget. LLM calls shell out to logged-in CLIs
(Copilot, then Gemini via `agy`, Claude last) or call model APIs with a key (Anthropic, OpenAI,
Google); offline rules take over when none answers.

## Commands

- Install: `uv sync`
- Run locally: `uv run outfit today --no-llm` (needs `.env`; see `.env.example`)
- Run web app locally: `uv run outfit web` (uses `APP_HOST`, default `127.0.0.1` locally and
  `0.0.0.0` in the container, and `APP_PORT`, default `8000`; also accepts `--host` / `--port`)
- Check setup: `uv run outfit check`
- Test: `uv run pytest` (runs `tests/` only; keep `testpaths = ["tests"]` in `pyproject.toml`)
- Acceptance tests: `uv run pytest acceptance/` (end-to-end charter checks; do not edit
  `acceptance/` or `.switchboard/app.json`)
- Lint / format: `uv run ruff check . && uv run ruff format --check .`
- Container: `docker compose build` (needs the sibling `../model-backends`, or set
  `MODEL_BACKENDS_DIR`), `docker compose config --quiet`, `docker compose up -d` (reads `.env`)
- Typecheck: no standalone typechecker is configured; keep static checks clean via
  `uv run ruff check .`.
- CI: `.github/workflows/ci.yml` runs the tests on Windows, macOS and Linux and the lint and
  format checks on every PR and push to `main`. Keep it free of secrets and network calls.
- Image: `.github/workflows/image.yml` builds the container image on every PR and, from `main`
  only, publishes `ghcr.io/grffn9/outfit-agent:main` and `:sha-<commit>`, which the VPS runs
  through `grffn9/vps-infra` (see `docs/self-hosting.md`). It pins `model-backends` with
  `MODEL_BACKENDS_REF`.

## Layout

- `src/outfit_agent/`: `cli.py` commands, `db.py` SQLite closet/outfits/cache, `items.py` item
  model and field cleaning, `intake.py` photo/tag -> proposed item, `recommend.py` prompt,
  answer checking and offline rules, `pack.py` trips, `shop.py` shopping budgets, stores and
  verdicts, `links.py` product link checks, `weather.py` Open-Meteo and ZIP lookup,
  `events.py` ICS feeds, `llm.py` CLI and API backends, `render.py` text output, `notify.py` ntfy,
  `schedule.py` printed scheduler commands, `serve.py` phone intake page, `config.py` `.env`
  settings, `web.py` `outfit web` startup checks and pages, `web_home.py` the home page, `web_store.py` per-user web storage, keys and
  preferences, `web_ai.py` provider catalog, key checks and the per-user model chain,
  `web_profile.py` the optional client for a person's own keys in an AI profile service,
  `web_closet.py` per-user web closet, photos and photo intake, `web_closet_pages.py` the closet
  pages and photo routes, `web_outfits.py` per-user web picks, re-picks, subset picks, the morning
  auto-pick, worn/skip logging and history, `web_outfit_pages.py` the outfit pages, `web_calendars.py` per-user calendar sources (ICS links,
  uploaded `.ics` files, read-only Google/Microsoft OAuth) and a day's events for picks,
  `web_calendar_pages.py` the calendar pages and OAuth callbacks, `web_shop.py` per-user web
  shopping sessions, find verdicts, find photos and checked online links, `web_shop_pages.py` the
  shopping pages, `web_trips.py` per-user web trip packing (forecast or past years' weather) and
  saved trips, `web_trip_pages.py` the trip pages, `access.py` the Cloudflare Access gate in front of every web route,
  `csrf.py` web form tokens and same-origin checks, `healthcheck.py` the container health probe
  (any HTTP answer is healthy).
- `src/outfit_agent/theme.py` and `static/`: the look of every web page (design tokens, stylesheet,
  self-hosted fonts, item tags). Read `docs/design.md` before adding or changing a page.
- `Dockerfile`, `.dockerignore`, `compose.yaml`: the runtime-only web image, the app and the
  `cloudflared` tunnel sidecar on a private bridge with the `outfit-data` volume.
- `data/` (gitignored) holds the user's closet database, photos, daily outfits, trips and
  shopping sessions.

## Workflow

- Never commit directly to `main`. Work on a branch and land through a PR.
- Commit in small, logical steps with imperative messages.

## Rules

- Never commit secrets. Config goes in `.env` (gitignored) with a placeholder in `.env.example`.
  Calendar feed URLs are secrets: never print or log them (log the host at most).
- Code must work on Windows, macOS and Linux: use `pathlib`, no shell-specific scripts.
- Tests never touch the network, an LLM CLI or the user's `data/`: inject fake getters and
  `tests/conftest.py`'s `FakeChain`, and build closets in `tmp_path`.
- Every model answer is checked against the closet (`check_answer`, `check_plan`,
  `check_plan_answer`, `check_verdict`, `clean_fields`) before it is saved; keep it that way for
  new features.
- Do not build charter non-goals: no public signup, app-managed passwords or login sessions,
  public profiles, social feeds or cross-user data sharing.
- Do not add host LLM keys or CLIs in the web app, billing, usage metering, live store inventory,
  checkout, affiliate links or native mobile apps. The only host-funded web AI is the owner's
  shared AI gateway (`SHARED_AI_URL`, `web_ai.shared_backend`), which runs in `grffn9/vps-infra`,
  holds the keys, and decides who may use it and how much. A user's own keys always go first, and a
  profile outage never falls back to it (`UserStorage.shared_ai_email`).
- Never spend money, create accounts or API keys, deploy a tunnel, change a live dashboard or
  publish anything; all tests and acceptance checks must run locally and offline.
- Preserve the Python 3.12+ `uv` CLI, local SQLite and files in `data/`, Open-Meteo,
  `icalendar`/`recurring-ical-events`, CLI backend ordering and offline picks. Keep `today`,
  `wore`, `skip`, `history`, `add`, `items`, `show`, `note`, `edit`, `status`, `with`, `pack`,
  `shop`, `check`, `schedule` and private, token-protected `serve` working.
- Reuse `src/outfit_agent/` in the Python web backend with a responsive, accessible HTML UI
  (standard `<a href>`, `<form>`, `<label>`, `<input>`, `<select>`, `<textarea>` and `<button>`
  controls so core flows work over HTTP without requiring client JS execution) and per-user
  SQLite records and files under `OUTFIT_WEB_DATA` (default `data/web`, mounted on a named
  volume in Compose). Keep `clean_fields`, `check_answer`, `check_plan`, `check_plan_answer` and
  `check_verdict` on the corresponding model outputs. Treat calendar text as untrusted and never
  enable model tools when calendar text is in the prompt.
- Use the sibling checkout `../model-backends` for web AI, including in the local container image
  build, exposing its supported key-based providers, model choice and fallback order per user.
  Encrypt user API keys, private ICS URLs and calendar OAuth tokens at rest using
  `APP_SECRET_KEY` from the environment. Mask saved secrets in responses, log at most the ICS
  host and protect browser writes against CSRF (CSRF token + same-origin verification).
- Cloudflare Access owns identity (`CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD`, `ALLOWED_EMAILS`,
  optional `ALLOWED_SERVICE_TOKENS`). Fail startup when `APP_ENV` is `production` or unset if
  `CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD` or `ALLOWED_EMAILS` is missing or blank; enable local
  identity only when `APP_ENV=development` and `DEV_AUTH_EMAIL` is set, logging a startup
  warning, and never allow request input to enable or change it. Document allowlisted email PIN
  sign-in and optional TOTP (enrollment, recovery codes, disablement, MFA challenge on later
  sign-ins and excluding MFA-enrolled users from PIN-only access), tunnel target
  `http://app:<APP_PORT>` and Access placeholders `app.example.com` and `<team>`.
- Enforce one shared Access verification layer on every web route, including static assets,
  health checks and calendar OAuth callbacks (`GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`,
  `MICROSOFT_CLIENT_ID` / `MICROSOFT_CLIENT_SECRET`). Read `Cf-Access-Jwt-Assertion` only, verify
  RS256 against `<team-domain>/cdn-cgi/access/certs` with a maintained JWT library, exact issuer,
  expected audience and `exp`/`nbf`/`iat` checks with at most 60 seconds of skew, cache JWKS for
  1 hour and refresh once on unknown `kid` at most once per minute. Return a generic 403 on auth
  failure, log the failure category without credentials and pass only verified identity
  downstream; expose sign-out via `/cdn-cgi/access/logout`.
- Ship a pinned, non-root, runtime-only `Dockerfile` listening on `0.0.0.0` inside the
  container. Default Compose (`compose.yaml` / `docker-compose.yml`, with no committed override
  file) must use a private bridge network, publish no ports, set `APP_ENV=production` directly,
  use an internal health check that accepts any HTTP response and run a pinned `cloudflared`
  image with `tunnel --no-autoupdate run` reading `TUNNEL_TOKEN` from the environment, waiting
  for `app` health and restarting unless stopped.
- Keep operator secrets in gitignored `.env` with placeholders in `.env.example`. Never modify
  `acceptance/` or `.switchboard/app.json`.

## Learned conventions

<!-- When an agent gets something wrong in this repo, add a one-line rule here so no agent repeats it. -->

- Test web key redaction by emitting a credential from a request worker and checking what reaches the log handler.
