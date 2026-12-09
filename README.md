# job-outreach-template

A daily job-search pipeline that runs on **your own** GitHub Actions (your computer can be off). It finds jobs or
internships that fit you (any field; remote, hybrid or on-site in your cities), finds contact addresses that
companies **publish**, writes short personal plain-text emails with your CV attached, sends them from your Gmail
within safe limits, follows up, stops when someone replies or opts out, and writes a daily report.

Free tools only. No paid APIs, no scraping of LinkedIn / Indeed / Glassdoor / Welcome to the Jungle, robots.txt is
respected, and no email address is ever guessed.

> **Status: work in progress.** The pipeline code is generic and tested. The guided onboarding (Claude asks you the
> questions, reads your CV, sets up GitHub and Gmail with you) is being written next.

## How it will work
1. Click **Use this template** → create a **private** repository (your CV and emails live there, never here).
2. Clone it and open it with Claude Code. Claude sees `onboarded: false` in `config/profile.yaml` and runs the
   onboarding: job, internship or both; your field and titles; CV; pay floor (filter only, never in emails);
   remote / hybrid / on-site and where; languages; links.
3. Claude helps you store your Gmail address and its app-specific credential as GitHub **Secrets** (you type them
   yourself; Claude never sees them) and turns on the workflow in **dry-run** mode. Nothing is sent until you switch `DRY_RUN` to `false`.

## Safety defaults
- Dry run by default; `PAUSED=true` stops everything; scheduled runs only when `SCHEDULE_ENABLED=true`.
- 15 emails/day for the first 14 days, then 20, never more than 25; Monday-Thursday; 1-3 minutes between emails.
- Bounce rate above 3 % or 3 SMTP errors in a row stops sending and emails you an alert.
- A reply or opt-out puts the company on a permanent do-not-contact list.
- Your database lives on a separate `data` branch of your private repo.

## Development
```
py -3.11 -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt
.venv/Scripts/python -m pytest -q
```
Tests use fictional profiles in `tests/fixtures/` (a remote developer, an on-site accountant in Lyon, an internship
seeker in Toronto), never `config/profile.yaml`.

Job sources: see `config/sources.yaml`. To research and add free sources for your country or field, ask Claude to use
the `find-job-sources` skill (`.claude/skills/find-job-sources/SKILL.md`).
