"""Internship / entry-level job bot.

    python job_bot.py                       # normal run: fetch, evaluate, queue, deliver, save state
    python job_bot.py --diagnose            # dry run: show exactly where jobs are lost (no messages, no state changes)
    python job_bot.py --diagnose --show rejected_location --limit 40
    python job_bot.py --diagnose --export diagnostics.json

Every fetched job ends in exactly ONE outcome: already_seen, rejected_location, rejected_level,
rejected_role, accepted, manual_review, deferred (description not fetched yet) or invalid_job.
Rejection is attributed to the first failing check in the order role -> level -> location; the
independent counts (each check on its own) are printed as well, so an over-strict check is visible.
"""
import argparse
import json
import os
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import matching
from matching import (ACCEPTED, ALREADY_SEEN, DEFERRED, INVALID, MANUAL, OUTCOMES, REJECTED_LEVEL, REJECTED_LOCATION,
                      REJECTED_ROLE, RULES_VERSION, evaluate_job)
from notify import ConsoleNotifier, NotificationError, TelegramNotifier
from sources import build_sources
from state import State

ROOT = Path(__file__).parent
STATE_FILE = Path(os.environ.get("JOB_BOT_STATE", ROOT / "seen_jobs.json"))
CONFIG_FILE = ROOT / "companies.json"
LABELS = [(ALREADY_SEEN, "Already seen"), (REJECTED_LOCATION, "Location rejected"), (REJECTED_LEVEL, "Level rejected"),
          (REJECTED_ROLE, "Role rejected"), (ACCEPTED, "Accepted"), (MANUAL, "Manual review"),
          (DEFERRED, "Deferred (description not read yet)"), (INVALID, "Unusable (no URL)")]


@dataclass
class Options:
    diagnose: bool = False
    max_messages: int = 30
    max_details: int = 150
    no_details: bool = False
    ignore_cache: bool = False


class Diagnostics:
    """Exactly-once accounting: every fetched job gets one outcome, and the totals must add up."""

    def __init__(self):
        self.fetched = 0
        self.outcomes = Counter()
        self.by_source = defaultdict(Counter)
        self.reasons = defaultdict(Counter)
        self.independent = Counter()   # how many evaluated jobs each check would reject on its own
        self.overlap = Counter()
        self.description_coverage = defaultdict(lambda: [0, 0])  # source -> [with description, total]
        self.records = []
        self.failed_sources = []
        self.detail_fetches = 0
        self.detail_failures = 0

    def add(self, job, outcome, code="", reason="", failed_stages=(), evaluated=False, cached=False):
        self.fetched += 1
        self.outcomes[outcome] += 1
        self.by_source[job.source][outcome] += 1
        self.reasons[outcome][code] += 1
        coverage = self.description_coverage[job.source]
        coverage[1] += 1
        coverage[0] += 1 if job.description else 0
        if evaluated:
            for stage in failed_stages:
                self.independent[stage] += 1
            if len(failed_stages) > 1:
                self.overlap["+".join(failed_stages)] += 1
        self.records.append({"outcome": outcome, "code": code, "reason": reason, "failed_stages": list(failed_stages),
                             "cached": cached, "source": job.source, "company": job.company, "title": job.title,
                             "location": job.location, "workplace_type": job.workplace_type, "url": job.url})

    def check(self):
        total = sum(self.outcomes.values())
        if total != self.fetched:
            raise AssertionError(f"accounting error: {total} outcomes for {self.fetched} fetched jobs")

    def report(self, show_sources=True):
        self.check()
        lines = ["", "Funnel (every fetched job counted exactly once):", f"  {'Fetched':<36}{self.fetched:>6}"]
        for outcome, label in LABELS:
            if self.outcomes[outcome] or outcome in (ALREADY_SEEN, REJECTED_LOCATION, REJECTED_LEVEL, REJECTED_ROLE, ACCEPTED, MANUAL):
                lines.append(f"  {label:<36}{self.outcomes[outcome]:>6}")
        lines.append("  A job failing several checks is counted once, under the first failing check (role -> level -> location).")
        if self.independent:
            lines += ["", "Each check on its own (a job can fail more than one):"]
            for stage in ("role", "level", "location"):
                lines.append(f"  {stage:<10}{self.independent[stage]:>6} jobs fail this check")
            for combo, count in self.overlap.most_common(4):
                lines.append(f"  fail both/all of {combo}: {count}")
        for outcome in (REJECTED_LOCATION, REJECTED_LEVEL, REJECTED_ROLE, MANUAL, DEFERRED):
            if self.reasons[outcome]:
                lines += ["", f"Top reasons for {outcome}:"]
                lines += [f"  {count:>5}  {code}" for code, count in self.reasons[outcome].most_common(6)]
        if show_sources and self.by_source:
            lines += ["", f"{'Source':<26}{'fetched':>8}{'seen':>6}{'loc':>6}{'level':>6}{'role':>6}{'acc':>5}{'man':>5}{'defer':>6}{'desc%':>7}"]
            for source in sorted(self.by_source):
                c = self.by_source[source]
                with_desc, total = self.description_coverage[source]
                lines.append(f"{source[:25]:<26}{sum(c.values()):>8}{c[ALREADY_SEEN]:>6}{c[REJECTED_LOCATION]:>6}"
                             f"{c[REJECTED_LEVEL]:>6}{c[REJECTED_ROLE]:>6}{c[ACCEPTED]:>5}{c[MANUAL]:>5}{c[DEFERRED]:>6}"
                             f"{(100 * with_desc // total if total else 0):>6}%")
        if self.detail_fetches or self.detail_failures:
            lines.append(f"\nDescriptions downloaded this run: {self.detail_fetches} (failed: {self.detail_failures})")
        if self.failed_sources:
            lines.append("Sources that failed (check slugs / network): " + ", ".join(self.failed_sources))
        return "\n".join(lines)


def fetch_all(sources, state, diag, opts, clock=time.time):
    fetched = []
    for source in sources:
        if source.gap and not opts.diagnose and clock() - state.last.get(source.name, 0) < source.gap:
            continue
        try:
            jobs = source.fetch()
        except Exception as exc:
            print(f"[warn] {source.name} failed: {type(exc).__name__}: {str(exc)[:120]}")
            diag.failed_sources.append(source.name)
            continue
        if source.gap and not opts.diagnose:
            state.last[source.name] = clock()
        print(f"[info] {source.name}: {len(jobs)} jobs")
        fetched += [(source, job) for job in jobs]
    return fetched


def process(fetched, state, opts, diag):
    seen_this_run = set()
    details_left = 0 if opts.no_details else opts.max_details
    for source, job in fetched:
        key = job.key
        if not key:
            diag.add(job, INVALID, "JOB_NO_URL", "posting has no URL")
            continue
        if key in seen_this_run:
            diag.add(job, ALREADY_SEEN, "DUPLICATE_IN_RUN", "same posting listed twice in this run")
            continue
        seen_this_run.add(key)
        if state.is_known(key):
            state.touch(key)
            diag.add(job, ALREADY_SEEN, "DELIVERED_OR_QUEUED", "already delivered or waiting in the queue")
            continue

        cached = None if opts.ignore_cache else state.cached_rejection(key, job.fingerprint(), RULES_VERSION)
        if cached:
            summary = cached["evaluation"]
            diag.add(job, summary["outcome"], summary["primary_code"], summary["primary_reason"],
                     summary["failed_stages"], evaluated=True, cached=True)
            continue

        if job.description is None and source.describe is None:
            job.description = ""  # this source has no description to fetch: evaluate with what we have
        evaluation = evaluate_job(job)
        if evaluation.outcome == DEFERRED and source.describe is not None and details_left > 0:
            try:
                job.description = source.describe(job) or ""
                diag.detail_fetches += 1
                details_left -= 1
                evaluation = evaluate_job(job)
            except Exception as exc:
                diag.detail_failures += 1
                print(f"[warn] description for {job.company} '{job.title}' unavailable: {type(exc).__name__}")
        outcome = evaluation.outcome
        diag.add(job, outcome, evaluation.primary_code, evaluation.primary_reason, evaluation.failed_stages, evaluated=True)

        if opts.diagnose:
            continue
        if outcome in (ACCEPTED, MANUAL):
            state.queue(key, job.brief(), evaluation.summary(), evaluation.priority)
        elif outcome in (REJECTED_ROLE, REJECTED_LEVEL, REJECTED_LOCATION):
            state.cache_rejection(key, job.fingerprint(), RULES_VERSION, evaluation.summary())
        # DEFERRED: nothing stored, so the next run tries again


def format_message(entry):
    job, evaluation = entry["job"], entry["evaluation"]
    accepted = evaluation["outcome"] == ACCEPTED
    head = "✅ ELIGIBLE" if accepted else "🔎 MANUAL REVIEW"
    lines = [f"{head}: {job['title']} @ {job['company']}",
             f"📍 {job['location'] or 'location not stated'}" + (f" ({job['workplace_type']})" if job.get("workplace_type") else ""),
             f"🎯 Role: {evaluation['role'][2]}", f"🎓 Level: {evaluation['level'][2]}", f"🌍 Location: {evaluation['location'][2]}"]
    if not accepted:
        lines.append(f"⚠️ Check: {evaluation['primary_reason']}")
    lines.append(job["url"])
    return "\n".join(lines)


def deliver(state, notifier, max_messages):
    """Send queued jobs. A job leaves the queue only after the notifier confirmed delivery."""
    stats = {"sent": 0, "failed": 0, "waiting": 0, "errors": []}
    consecutive_failures = 0
    for key, entry in state.pending_in_order():
        if stats["sent"] >= max_messages:
            stats["waiting"] += 1  # stays queued for the next run: never marked as seen
            continue
        if consecutive_failures >= 3:
            stats["waiting"] += 1
            continue
        try:
            notifier.send(format_message(entry))
        except NotificationError as exc:
            state.mark_failed(key, exc)
            stats["failed"] += 1
            stats["errors"].append(str(exc))
            consecutive_failures += 1
            continue
        consecutive_failures = 0
        state.mark_delivered(key)
        state.save()  # persist right away: a crash now cannot cause a duplicate of this job
        stats["sent"] += 1
    return stats


def run(sources, state, notifier, opts, clock=time.time):
    diag = Diagnostics()
    fetched = fetch_all(sources, state, diag, opts, clock)
    process(fetched, state, opts, diag)
    diag.check()
    result = {"diagnostics": diag, "delivery": None}
    if opts.diagnose:
        return result
    state.prune()
    state.save()  # queue persisted BEFORE any delivery attempt
    result["delivery"] = deliver(state, notifier, opts.max_messages)
    state.save()
    return result


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--diagnose", action="store_true", help="dry run: no messages, no state changes, cache ignored")
    parser.add_argument("--show", choices=[o for o in OUTCOMES], help="list the jobs that ended in this outcome (needs --diagnose)")
    parser.add_argument("--limit", type=int, default=30, help="how many jobs --show lists")
    parser.add_argument("--export", help="write every job with its outcome and reasons to this JSON file")
    parser.add_argument("--no-details", action="store_true", help="never download job descriptions (fast, less accurate)")
    parser.add_argument("--max-details", type=int, default=150, help="description downloads per run; the rest wait for the next run")
    parser.add_argument("--max-messages", type=int, default=30, help="messages per run; the rest stay queued")
    parser.add_argument("--print", dest="console", action="store_true", help="print instead of sending to Telegram")
    parser.add_argument("--only", help="only sources whose name contains this text, e.g. gh:canonical")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    config = json.loads(CONFIG_FILE.read_text())
    sources = build_sources(config)
    if args.only:
        sources = [s for s in sources if args.only in s.name]
    state = State(STATE_FILE)
    notifier = ConsoleNotifier() if args.console else TelegramNotifier()
    opts = Options(diagnose=args.diagnose, max_messages=args.max_messages, max_details=args.max_details,
                   no_details=args.no_details, ignore_cache=args.diagnose)
    result = run(sources, state, notifier, opts)
    diag = result["diagnostics"]
    print(diag.report())

    if args.show:
        rows = [r for r in diag.records if r["outcome"] == args.show][: args.limit]
        print(f"\n--- {args.show}: first {len(rows)} jobs ---")
        for r in rows:
            print(f"{r['company']} | {r['title']} | {r['location']} | {r['code']}: {r['reason']}\n    {r['url']}")
    if args.export:
        Path(args.export).write_text(json.dumps(diag.records, indent=1, ensure_ascii=False), encoding="utf-8")
        print(f"\nWrote {len(diag.records)} job records to {args.export}")

    delivery = result["delivery"]
    if delivery:
        print(f"\nDelivered {delivery['sent']}, failed {delivery['failed']}, still queued {len(state.pending)}")
        if delivery["errors"]:
            print("Notification errors: " + "; ".join(sorted(set(delivery["errors"]))))
        if delivery["failed"] and not delivery["sent"]:
            return 1  # nothing could be delivered: make the run visibly fail (the queue is saved, nothing is lost)
    return 0


if __name__ == "__main__":
    sys.exit(main())
