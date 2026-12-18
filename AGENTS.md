# AGENTS.md — tumblr-artfolio-bot

Rules for AI coding agents in this repository. The bot posts one public-domain or CC0 artwork per hour to the `artfolio.db` Tumblr blog, picked from open museum APIs (Met, Rijksmuseum, CMA, SMK; AIC and Harvard are wired but blocked) and scored 0-100 with a publishing threshold of 80. It runs only on GitHub Actions and commits its state back to `main`. `README.md` (Turkish) is the full reference for the rights table, the journal flow, retry policy, circuit breaker and scheduling; read the relevant section before changing one of those areas.

## Working with the owner

- Explain plans and results to the owner in Turkish. Code, identifiers and commit messages are English; existing comments, docstrings and log messages are Turkish, so keep the surrounding language when you edit them.
- Project memory lives in UfukOS: `/Users/ufuk/Documents/UfukOS/300-Projects/Tumblr-Artfolio/` (`CURRENT.md`, `DECISIONS.md`). Code details stay here.
- Ask before pushing or opening a PR. A merge to `main` is live within the hour.

## Layout

- `main.py` makes one publish attempt per invocation: load state, select, reserve, process the image, post, record. It exits 1 on failure.
- `config.py` reads env vars and validates them at import time.
- `artfolio/sources/<museum>.py`: one adapter per museum owns endpoints, parsing, the rights mapping and `Artwork` normalisation. `base.py` holds the shared timeout (connect 5 s, read 20 s).
- `artfolio/curation/museum_client.py` (`MuseumAPIClient`) only orchestrates: source rotation, selection, stats. `diversity.py` and `source_health.py` sit beside it.
- `artfolio/scoring/`: `scorer.py` (`ArtworkScorer`), `source_fairness.py` (`fair_score`), `telemetry.py` (observation only, never feeds selection).
- `publication_state.py` (journal), `tumblr_poster.py` (caption, tags, final rights gate, `create_photo`), `http_requests.py` (shared bounded retry), `image_processor.py`, `run_budget.py` (posts due this run).
- `scripts/`: `source_health_alert.py` (CI only; with `source_outages.py` it also counts transient failures across runs in `source_outages.json`), `live_api_check.py` (manual live museum check), `refresh_rijksmuseum_top1000.py` (rebuilds `data/rijksmuseum_top1000.json`, a candidate pre-filter only).

## Checks

Run from the repo root; all three finish in under a second:

```bash
python3 -m unittest discover    # 289 tests; network and Tumblr are mocked
ruff check .                    # rule set in pyproject.toml
python3 -m compileall -q .
```

CI runs the same three on Python 3.11 with ruff from `requirements-dev.lock` (<0.15); they also pass locally on Python 3.13 with ruff 0.17. `pytest` collects the same suite, but `unittest` is what CI runs. Tests must leave `posted_ids.json`, `publication_state.json` and `source_outages.json` untouched (CI fails otherwise), so new tests write state to temp paths. Mock credentials come from `tests/_mock_tumblr_credentials.py`; do not add credential-shaped literals.

There is no dry-run mode. `python main.py` with real credentials posts to the live blog and rewrites the state files, so do not run it locally.

## GitHub Actions

- `ci.yml` (push and PR to `main`, manual): compileall, ruff, unittest, then fails if the state files changed. It has `contents: read` and no Tumblr secrets.
- `tumblr.yml` (production): job `curate-and-post` rebases onto the latest `main` first (a re-run against a stale SHA would miss earlier reservations and double-post), runs `run_budget.py`, calls `main.py` that many times (0 to `MAX_POSTS_PER_RUN`, stopping at the first failure), uploads scoring telemetry, lets `source_health_alert.py` open or close a `source-health` issue, then commits only the state files (`posted_ids.json`, `publication_state.json`, `source_outages.json`) as `Auto: Update publication state [skip ci]` with three pull-rebase-push attempts.
- The hourly rhythm is a self-dispatch chain, because GitHub's cron here runs hours late: job `schedule-next` waits in the `hourly-delay` environment (55 min wait timer) and dispatches the workflow again. Cron `17 * * * *` only restarts a broken chain. Concurrency group `tumblr-publish` with `cancel-in-progress: false` keeps one running and one pending run; keep it that way, since cancelling mid-publish can leave an ambiguous post. To stop the bot, disable the workflow in the Actions tab.

## State files

- `publication_state.json` is the authoritative journal: `schema_version` plus `records` keyed by `museum:artwork_id`, each `reserved`, `published` or `failed`. `posted_ids.json` is the legacy per-museum ID list and is still read as an exclusion list.
- Both are written atomically by the code (temp file, fsync, `os.replace`). A corrupt file stops the bot on purpose instead of being reset. Change them only through `PublicationStateStore`, never by hand.
- Removing a `published` record or a legacy ID allows a repost. A `reserved` record left after a transport error is deliberate (the post may be live) and expires after `PUBLICATION_RESERVATION_TTL_MINUTES`; do not clean those up.
- The bot pushes state to `main` hourly. Do not commit state-file changes from a feature branch; on a conflict, take `main`'s version.
- `output/` (telemetry, source-health snapshots) is per-run and gitignored.

## Environment variables (names only)

- Required, stored as GitHub secrets and in a local `.env` (gitignored): `TUMBLR_CONSUMER_KEY`, `TUMBLR_CONSUMER_SECRET`, `TUMBLR_OAUTH_TOKEN`, `TUMBLR_OAUTH_SECRET`, `TUMBLR_BLOG_NAME`.
- Optional: `HARVARD_API_KEY` (the workflow does not pass it; Harvard is rejected on rights anyway).
- Tunables, with defaults in `config.py` and `.env.example`: `MINIMUM_QUALITY_SCORE`, `PUBLICATION_RESERVATION_TTL_MINUTES`, `SOURCE_CIRCUIT_FAILURE_THRESHOLD`, `SOURCE_CIRCUIT_COOLDOWN_SECONDS`, `TARGET_POST_INTERVAL_MINUTES`, `MAX_POSTS_PER_RUN`, `POST_INTERVAL_GRACE_MINUTES`, `ARTIST_COOLDOWN_POSTS`, `SOURCE_MAX_CONSECUTIVE_POSTS`, `MEDIUM_MAX_CONSECUTIVE_POSTS`, `UNKNOWN_ARTIST_MAX_CONSECUTIVE_POSTS`. The workflow sets none of them, so production runs on the defaults.

## Rules the code does not make obvious

- Rights are fail-closed and come only from the provider's per-work metadata (PD or CC0, per the README table), never from the artwork's age, the artist's death date or the museum's reputation. They are checked at selection and again in `TumblrPoster` right before posting; keep both gates. A high score never overrides rights.
- Gate order is duplicate, rights, quality, then diversity. Diversity never overrides the earlier gates, and a diversity rejection is not a source failure.
- When a source structurally lacks a scoring signal (highlight, on-view, extra images), list it in `SOURCE_UNSUPPORTED_SIGNALS` so `fair_score` rescales it, rather than lowering the threshold or adding per-source bonuses. SMK posted 0 of 513 times until this was fixed.
- A new source needs an adapter in `artfolio/sources/`, an export in its `__init__.py`, an entry in `MuseumAPIClient._sources`, an entry in `SOURCE_UNSUPPORTED_SIGNALS`, and tests with mocked HTTP.
- Tumblr `create_photo` is not idempotent and is never retried; an unknown outcome stays `reserved`. Other HTTP goes through `http_requests.py`, where 403 is not retried by default and full URLs or keys are never logged.
- Posts carry exactly 5 tags. Provider URLs pass `safe_source_url()` before they reach a caption or click-through link.
- Drawing and Object are switched off through `CONTENT_WEIGHTS` on purpose (2026-08-29); AIC is off through `AIC_PUBLISHING_ENABLED`.
- Dependencies change in `requirements*.in`, then the `.lock` files are regenerated with `pip-compile`; the locks are not edited by hand.

## Commits and branches

- Conventional commits with a scope, for example `feat(caption): ...`, `fix(scoring): ...`, `perf(sources): ...`. The body says why, with the measured numbers behind the change.
- Work on a feature branch and open a PR to `main`; the owner merges. Leave the bot's `Auto: Update publication state` commits as they are.
