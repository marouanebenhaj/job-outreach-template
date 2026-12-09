---
name: find-job-sources
description: Find, verify and (after the user approves) add free, officially allowed job sources that fit THIS user's profile (country/city, on-site/hybrid/remote, job or internship, field). Run it during onboarding right after config/profile.yaml is filled, and whenever the user asks for more sources or the daily report shows few new jobs.
---

# Find job sources for this user

This repo ships with a few built-in sources (remote job boards). They rarely fit every user: someone looking for an
on-site accounting internship in Lyon needs different sources than a remote developer. Your job is to find the
sources that fit **this** user, prove they are allowed, get the user's OK, and only then add them to the code.

Work in this order. **Stop and wait for the user at every "STOP".** Talk to the user in plain, non-technical
language; they may not be a developer.

## 0. Hard rules (break one = the source is rejected, no exceptions, no workarounds)
1. **Free.** No paid plan, no trial that becomes paid. A free API key is fine only if it needs no credit card.
2. **Officially allowed.** Only a documented public API, an official RSS/Atom/XML feed, or an official open-data
   dataset. The provider's terms must allow automated access and storing the results for a personal job search.
   You must quote the exact sentence(s) and give the URL.
3. **robots.txt must allow the exact URL path** the code would call. Quote the lines. Never propose or add a
   robots.txt exception; if the user insists, explain the risk and let them decide in writing, and record it.
4. **Never** use LinkedIn, Indeed, Glassdoor, Welcome to the Jungle, or any site whose robots.txt or terms forbid
   automated access; never scrape job-board web pages; never log in, solve captchas or get around rate limits;
   never use unofficial mirrors/exports of those sites.
5. **Secrets stay secret.** If a source needs a key, the user creates it and stores it themselves
   (`! gh secret set NAME` and their local `.env`). Never ask them to paste a key into the chat, never print one,
   never commit one.
6. **No guessing.** If the docs or terms are unclear, the verdict is "maybe" with the open question, not "recommend".

## 1. Read the user's needs
From `config/profile.yaml` (filled by onboarding) note:
- `search_for`: jobs / internships / both
- field/profession, target titles, languages the user can work in
- work modes (remote / hybrid / on-site) and, for on-site/hybrid, the countries and cities they accept
- for internships: dates, length, paid only or unpaid OK
Then read `config/sources.yaml` (sources already enabled) and `config/source_registry.yaml` (sources this project
has already verified, with the date and verdict). Write down which needs are **not** covered yet, e.g.
"on-site jobs in Lyon, France: no source", "internships: only remote boards".

If everything is already covered, tell the user so and stop here.

## 2. Reuse what is already verified
For every source in `config/source_registry.yaml` that covers an uncovered need:
- verified less than 6 months ago and still `recommend` -> it only needs the user's OK (step 4), no new research;
- older than 6 months -> re-check its terms and robots.txt (step 3) before proposing it.

## 3. Research new sources (only for needs still uncovered)
Look first for the **public employment service** of each country the user wants (many have free official APIs),
then national/regional job APIs and aggregators with official APIs, then official feeds of field-specific boards
(e.g. a university careers service, a professional association, a government internship portal).

For each candidate, by reading the official pages yourself (blog posts and your memory are only pointers):
- API docs: endpoint(s), authentication, filters (location / radius, contract type, internship, category,
  language, date), pagination, fields returned (title, company, location, description, salary, contract type,
  posting date, apply URL, any published contact email).
- Terms of use / API terms: automated use allowed? storing allowed? attribution required? personal vs commercial
  use? Quote them, with URL and the date you read them.
- robots.txt of the API host: quote the lines that apply to the endpoint path.
- Rate limits (quote numbers; "not documented" if none).
- Key: none / free key without card (what signup asks for) / paid (= reject).
- At most ONE test request, only if no key is needed and robots.txt allows it, with the project's User-Agent
  (`fetch.user_agent` in config/settings.yaml). Note how many results the user's location/role query returns.
  Never sign up, never create keys yourself.

Write everything to `docs/research/job_sources_<YYYY-MM-DD>.md`:
1. A table: `source | what it covers for this user | free? (key/card) | countries | on-site + location filter |
   internships | fields | rate limit | attribution | robots.txt OK | terms allow it | verdict (recommend/maybe/reject)`
2. Per source: endpoints, quoted terms and robots lines with URLs + dates, filters, sample fields, risks.
3. Rejected sources and the exact rule each broke.
4. Recommendation: the smallest set that covers the user's needs; what stays uncovered (be honest: "no free
   official source lists on-site internships in Tunis" is a valid finding).
5. Questions for the user.

## 4. Ask the user (STOP)
Explain in plain words, for each recommended or maybe source: what it would add for them (e.g. "on-site jobs in
Lyon and the Rhône region, including internships, about 200 new posts a week"), what it costs them (nothing / a
free account to create a key), and what the site asks in return (e.g. "show 'jobs by Adzuna' in reports").
Ask which ones to add (multi-select). Do nothing else until they answer. If a source needs a key, give the user
the signup link and the exact commands to store the key themselves:
`! gh secret set <NAME>` (for GitHub Actions) and a line `<NAME>=...` in their local `.env` (never committed).

## 5. Add the approved sources
For each approved source:
1. `src/sources/<name>.py` with `fetch(http, cfg, ctx) -> list[Job]` (see an existing module, e.g.
   `src/sources/arbeitnow.py`). Use the `http` session it receives (it enforces robots.txt, the 1-3 s delay, the
   cache and 429 back-off); never create your own requests session. Map every field you can into `Job`
   (`src/sources/base.py`): location_text, employment_type (`normalize_employment_type`), salary fields,
   description via `html_to_text`, `post_emails` via `extract_emails` (published addresses only), `links`,
   `posted_at`, and source-specific data in `extra` (e.g. `{"city": ..., "remote": false, "internship": true}`).
   Stop paging once posts are older than `ctx.cutoff`.
2. Register it in `MODULES` in `src/sources/__init__.py`.
3. Add its block to `config/sources.yaml`: `enabled`, endpoint, query params built from the profile (roles,
   location, internship flag), `max_requests_per_day` / `min_hours_between_runs` within the documented limits
   (stay at half of them or less), `max_pages`, `attribution` (the exact rule you quoted), and `key_env` if it
   needs a key. The module must skip itself with a clear message when the key is missing.
4. Keys: add the env var name to the secret scanner's literal list (`scripts/check_secrets.py`) and to the `env:`
   block of `.github/workflows/daily.yml` as `${{ secrets.NAME }}`.
5. Add the source to `config/source_registry.yaml` (name, URL of docs/terms/robots, date verified, countries,
   covers, verdict, attribution, key needed) so future runs and other users reuse the research.
6. Tests in `tests/test_sources_parsing.py`: a small saved sample response (fake but realistic, no real personal
   data) parsed into `Job`s; no network in tests. Run the whole test suite.
7. Real check: `python -m src.main fetch --source <name>` then `python -m src.main filter`; show the user how many
   posts came in and the top 5 that fit them. If the numbers look wrong (0 results, wrong city, wrong field), fix
   the query before going on.
8. Update CLAUDE.md (sources section: what was added, date, why) and the README source list, then commit and push
   (the pre-commit secret scan must pass).

## 6. Report back (STOP)
Tell the user: which sources were added, what each found on the first fetch, what remains uncovered and what they
can do about it (e.g. add companies by hand to `config/manual_companies.csv`). Suggest running this skill again in a
few months, or when the daily report shows few new jobs.
