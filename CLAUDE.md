# CLAUDE.md

This repository is a **template**. Each user creates their own PRIVATE copy ("Use this template") and works there.

## First thing in every session
If `config/profile.yaml` has `onboarded: false`: the onboarding skill is not written yet (work in progress). Tell the
user so, and do not run `send` or the workflow with real sending.

## Hard rules (always)
- Free tools only. No paid APIs or plans.
- Never scrape LinkedIn, Indeed, Glassdoor, Welcome to the Jungle, or any site whose robots.txt or terms forbid it.
  No bypassing logins, captchas or rate limits. New sources only through the `find-job-sources` skill, with the
  user's OK.
- Never invent email addresses. Only addresses published in the job post, on the company's own site, or given by the
  user in `config/manual_contacts.csv`.
- Never mention pay in an email (the pay floor is a filter only). Only skills listed in `config/profile.yaml` may be
  claimed.
- Sending limits, kill switches, do-not-contact list, one sequence per company: see `config/settings.yaml`. Dry run by
  default; real sending only on GitHub Actions with `DRY_RUN=false`.
- Never commit or print secrets (Gmail App Password, API keys). They live only in GitHub Secrets or a local `.env`.
  The user's repo must stay private. The database lives only on branch `data`.

## Layout
`src/` pipeline (fetch → filter → companies → enrich → contacts → verify → draft → followup → send → report, plus
check-replies and forget), `config/` (profile, settings, sources, templates, CSVs), `scripts/` (secret scanner, DB
branch tool), `.github/workflows/` (daily run + checks), `tests/` (fixtures in `tests/fixtures/`).
Commands: `python -m src.main <command>`; tests: `.venv/Scripts/python -m pytest -q`.
