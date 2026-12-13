"""Persistent state with a reliable notification queue.

    seen      url -> date          jobs that were DELIVERED (or legacy entries from the first version)
    pending   url -> {...}         accepted / manual-review jobs waiting to be delivered (survives failures)
    evaluated url -> {...}         cached REJECTIONS, so each posting is analysed (and its description downloaded) once
    last      source -> timestamp  throttling for slow sources

A job moves pending -> seen only after the notifier confirmed delivery; the file is rewritten after every
confirmed delivery, so a crash cannot lose or duplicate more than the message in flight.
"""
import datetime
import json
import os
import tempfile
import time
from pathlib import Path

PENDING_MAX_AGE_DAYS = 14   # drop queued jobs that vanished from their job board this long ago
EVALUATED_MAX_AGE_DAYS = 120


def today():
    return datetime.date.today().isoformat()


class State:
    def __init__(self, path):
        self.path = Path(path)
        data = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.seen = data.get("seen", {})
        self.last = data.get("last", {})
        self.pending = data.get("pending", {})
        self.evaluated = data.get("evaluated", {})

    # ---------------------------------------------------------------- queries
    def is_known(self, key):
        return key in self.seen or key in self.pending

    def cached_rejection(self, key, fingerprint, rules_version):
        entry = self.evaluated.get(key)
        if entry and entry.get("fp") == fingerprint and entry.get("rules") == rules_version:
            return entry
        return None

    # ---------------------------------------------------------------- updates
    def cache_rejection(self, key, fingerprint, rules_version, evaluation_summary):
        self.evaluated[key] = {"fp": fingerprint, "rules": rules_version, "date": today(), "evaluation": evaluation_summary}

    def queue(self, key, job_brief, evaluation_summary, priority):
        entry = self.pending.get(key, {})
        entry.update({"job": job_brief, "evaluation": evaluation_summary, "priority": priority,
                      "queued": entry.get("queued", today()), "attempts": entry.get("attempts", 0),
                      "last_seen": today()})
        self.pending[key] = entry
        self.evaluated.pop(key, None)

    def touch(self, key):
        if key in self.pending:
            self.pending[key]["last_seen"] = today()

    def mark_delivered(self, key):
        self.pending.pop(key, None)
        self.seen[key] = today()

    def mark_failed(self, key, error):
        entry = self.pending.get(key)
        if entry is not None:
            entry["attempts"] = entry.get("attempts", 0) + 1
            entry["last_error"] = str(error)[:200]

    def pending_in_order(self):
        """Delivery order: accepted before manual review, best score first, oldest first."""
        def sort_key(item):
            _, entry = item
            accepted = entry["evaluation"]["outcome"] == "accepted"
            return (0 if accepted else 1, -entry.get("priority", 0), entry.get("queued", ""))
        return sorted(self.pending.items(), key=sort_key)

    def prune(self):
        cutoff = (datetime.date.today() - datetime.timedelta(days=PENDING_MAX_AGE_DAYS)).isoformat()
        for key in [k for k, e in self.pending.items() if e.get("last_seen", e.get("queued", "")) < cutoff]:
            del self.pending[key]
        cutoff = (datetime.date.today() - datetime.timedelta(days=EVALUATED_MAX_AGE_DAYS)).isoformat()
        for key in [k for k, e in self.evaluated.items() if e.get("date", "") < cutoff]:
            del self.evaluated[key]

    # ---------------------------------------------------------------- persistence
    def save(self):
        payload = {"version": 2, "seen": self.seen, "last": self.last, "pending": self.pending, "evaluated": self.evaluated}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".state-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(payload, handle, indent=1, sort_keys=True)
            os.replace(tmp, self.path)  # atomic: a crash can never leave a half-written file
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
