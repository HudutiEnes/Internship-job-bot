# Internship job bot (v2)

Finds internship / entry-level software, backend, DevOps, cloud and infrastructure jobs you can really apply to from
Kosovo / North Macedonia, and sends them to Telegram.

## What changed

| Problem                                                                     | Fix                                                                                                                      |
| --------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------ |
| Matching used only the title                                                | Title **and** full description (Lever / Ashby / Remotive / WWR send it; Greenhouse is fetched per job, once, and cached) |
| One mixed filter                                                            | Three independent checks: **role relevance**, **experience level**, **location eligibility** (`matching.py`)             |
| Location = "is it in my city list"                                          | Real eligibility rules + `ELIGIBLE / INELIGIBLE / MANUAL_REVIEW`; Europe/EMEA/EU remote is never assumed OK              |
| Jobs marked seen before delivery; anything past the 30-message cap was lost | Persistent queue: a job is `seen` only after Telegram confirmed it                                                       |
| No visibility                                                               | `--diagnose` funnel with exactly-once accounting, reasons and per-job export                                             |

## Location rules (edit in `matching.py`)

- **Tetovo**: on-site, hybrid, remote. **Skopje / Prishtina**: hybrid or remote (on-site is rejected, arrangement unknown -> manual review).
- **Anywhere else**: only fully remote. A city office with no remote option is rejected (`LOC_NO_REMOTE_INDICATED`).
- **Remote jobs**: eligible if the label or description explicitly includes Kosovo / North Macedonia / the Balkans, or says
  "worldwide / anywhere". Rejected when limited to other countries ("Remote - US", "must be based in Berlin", "authorized to
  work in the US", "EU only"). **Remote - Europe / EMEA** or plain "Remote" with no region -> `MANUAL_REVIEW` after the
  description was checked for restrictions. Set `GLOBAL_REMOTE_IS_ELIGIBLE = False` to make "worldwide" a manual review too.
- If a job lists several locations, the best one counts.

## Level and role

- Level fails on senior titles (senior, staff, lead, manager, II/III...) and on descriptions asking for 3+ years of experience.
  Internships, trainees, graduates, juniors and "recent graduates welcome" pass. No level stated -> manual review.
- Role passes on a target title (DevOps, SRE, cloud, infrastructure, backend, software engineer...) or a generic engineering title
  plus a technical description. Non-technical titles (sales, marketing, designer, analyst...) fail.

## Using it

```bash
python job_bot.py                      # normal run (Telegram)
python job_bot.py --print              # print instead of Telegram (still marks jobs delivered)
python job_bot.py --diagnose           # where are jobs lost? no messages, no state changes
python job_bot.py --diagnose --show rejected_location --limit 40
python job_bot.py --diagnose --only gh:canonical --show manual_review
python job_bot.py --diagnose --export diagnostics.json
```

Outcomes: `already_seen`, `rejected_location`, `rejected_level`, `rejected_role`, `accepted`, `manual_review`, `deferred`
(description not downloaded yet, retried next run) and `invalid_job`. They always sum to _Fetched_. A job failing several checks
is counted once (first failing check: role -> level -> location); the "each check on its own" block shows the overlap.

**Read the diagnostics like this:** a huge `rejected_location` with reason `LOC_NO_REMOTE_INDICATED` is expected (office jobs);
look at `LOC_REMOTE_RESTRICTED` and `manual_review` instead. The `desc%` column shows how many jobs of each source arrived with a
description; if it is 0% for a source, that API field name needs checking in `sources.py`.

## Notification queue

1. New accepted / manual-review jobs are written to `pending` **before** any message is sent.
2. Each job moves to `seen` only after Telegram returned success, and the file is saved immediately after each delivery.
3. Failures stay in `pending` and are retried every run; after 3 consecutive failures the run stops hammering Telegram.
4. `--max-messages` (default 30) only limits one run; the rest stay queued. Missing Telegram secrets never mark anything as seen.
5. A queued job whose posting disappeared from the board for 14 days is dropped.

Delivery is _at-least-once_: if Telegram accepted a message but the confirmation was lost, you may get one duplicate.

## Setup

Secrets `TELEGRAM_TOKEN` and `TELEGRAM_CHAT_ID`; add companies to `companies.json` (slug = the name in the board URL).
The first runs download job descriptions gradually (`--max-details`, default 150 per run) so the backlog clears over a few runs.
Old `seen_jobs.json` files keep working.

## Not covered

Companies that run their own career site (Netcetera, Hornetsecurity, RLDatix, Init...) are not on Greenhouse/Lever/Ashby and are not
scraped; use their email alerts or add a source in `sources.py`.
