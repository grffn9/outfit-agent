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
- Check setup: `uv run outfit check`
- Test: `uv run pytest`
- Lint / format: `uv run ruff check . && uv run ruff format --check .`
- CI: `.github/workflows/ci.yml` runs the tests on Windows, macOS and Linux and the lint and
  format checks on every PR and push to `main`. Keep it free of secrets and network calls.

## Layout

- `src/outfit_agent/`: `cli.py` commands, `db.py` SQLite closet/outfits/cache, `items.py` item
  model and field cleaning, `intake.py` photo/tag -> proposed item, `recommend.py` prompt,
  answer checking and offline rules, `pack.py` trips, `shop.py` shopping budgets, stores and
  verdicts, `links.py` product link checks, `weather.py` Open-Meteo and ZIP lookup,
  `events.py` ICS feeds, `llm.py` CLI and API backends, `render.py` text output, `notify.py` ntfy,
  `schedule.py` printed scheduler commands, `serve.py` phone intake page, `config.py` `.env`
  settings.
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

## Learned conventions

<!-- When an agent gets something wrong in this repo, add a one-line rule here so no agent repeats it. -->
