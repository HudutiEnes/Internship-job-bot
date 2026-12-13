import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import job_bot
from job_bot import Options
from matching import RULES_VERSION
from models import Job, canonical_url
from notify import NotificationError, TelegramNotifier
from sources import Source, ashby, greenhouse, lever, remotive, weworkremotely
from state import State

FILLER = "We build reliable software for customers around the world. " * 4


def job(n, title="Junior DevOps Engineer", location="Skopje (Hybrid)", description=None, source="s"):
    return Job(source, "acme", str(n), f"https://example.com/jobs/{n}", title, location, None, None, description)


class FakeNotifier:
    def __init__(self, fail_on=(), always_fail=False, crash_on=None):
        self.sent, self.fail_on, self.always_fail, self.crash_on = [], set(fail_on), always_fail, crash_on

    def send(self, text):
        if self.crash_on and self.crash_on in text:
            raise RuntimeError("process killed")
        if self.always_fail or any(marker in text for marker in self.fail_on):
            raise NotificationError("telegram down")
        self.sent.append(text)


def source(jobs, name="s", describe=None, gap=0):
    return Source(name, lambda: list(jobs), gap=gap, describe=describe)


class BotCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "seen_jobs.json"

    def run_bot(self, sources, notifier, **options):
        state = State(self.path)
        result = job_bot.run(sources, state, notifier, Options(**options))
        return state, result

    def reload(self):
        return State(self.path)


class QueueReliabilityTests(BotCase):
    def test_failed_notification_keeps_the_job_for_a_retry(self):
        sources = [source([job(1)])]
        state, result = self.run_bot(sources, FakeNotifier(always_fail=True))
        self.assertEqual(result["delivery"]["failed"], 1)
        self.assertEqual(state.seen, {})
        reloaded = self.reload()
        self.assertEqual(len(reloaded.pending), 1)            # survives on disk
        self.assertEqual(list(reloaded.pending.values())[0]["attempts"], 1)

        working = FakeNotifier()
        state, result = self.run_bot(sources, working)        # next run retries and succeeds
        self.assertEqual(len(working.sent), 1)
        self.assertEqual((len(state.seen), len(state.pending)), (1, 0))

    def test_no_duplicate_notifications(self):
        notifier = FakeNotifier()
        for _ in range(3):
            self.run_bot([source([job(1), job(2)])], notifier)
        self.assertEqual(len(notifier.sent), 2)

    def test_only_the_failed_job_is_retried(self):
        sources = [source([job(1), job(2), job(3)])]
        first = FakeNotifier(fail_on=["jobs/2"])
        self.run_bot(sources, first)
        self.assertEqual(len(first.sent), 2)
        state = self.reload()
        self.assertEqual([k.endswith("/2") for k in state.pending], [True])
        second = FakeNotifier()
        self.run_bot(sources, second)
        self.assertEqual(len(second.sent), 1)
        self.assertIn("jobs/2", second.sent[0])

    def test_message_cap_defers_the_rest_instead_of_losing_it(self):
        sources = [source([job(n) for n in range(1, 6)])]
        notifier = FakeNotifier()
        state, result = self.run_bot(sources, notifier, max_messages=2)
        self.assertEqual((result["delivery"]["sent"], result["delivery"]["waiting"]), (2, 3))
        self.assertEqual((len(state.seen), len(state.pending)), (2, 3))
        self.run_bot(sources, notifier, max_messages=2)
        self.run_bot(sources, notifier, max_messages=2)
        self.assertEqual(len(notifier.sent), 5)
        self.assertEqual(len({text.splitlines()[-1] for text in notifier.sent}), 5)  # five different jobs

    def test_missing_telegram_credentials_never_mark_jobs_as_seen(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            notifier = TelegramNotifier()
            state, result = self.run_bot([source([job(1)])], notifier)
        self.assertEqual(state.seen, {})
        self.assertEqual(len(state.pending), 1)
        self.assertIn("not set", result["delivery"]["errors"][0])

    def test_a_crash_midway_keeps_confirmed_deliveries_and_the_rest_of_the_queue(self):
        sources = [source([job(1), job(2), job(3)])]
        with self.assertRaises(RuntimeError):
            self.run_bot(sources, FakeNotifier(crash_on="jobs/3"))
        state = self.reload()
        self.assertEqual(len(state.seen), 2)       # delivered before the crash: never sent again
        self.assertEqual(len(state.pending), 1)    # queued before delivery began: still there
        later = FakeNotifier()
        self.run_bot(sources, later)
        self.assertEqual(len(later.sent), 1)

    def test_repeated_failures_stop_hammering_the_notifier(self):
        notifier = FakeNotifier(always_fail=True)
        state, result = self.run_bot([source([job(n) for n in range(1, 9)])], notifier)
        self.assertEqual(result["delivery"]["failed"], 3)
        self.assertEqual(result["delivery"]["waiting"], 5)
        self.assertEqual(len(state.pending), 8)

    def test_accepted_jobs_are_sent_before_manual_review(self):
        accepted = job(1, location="Skopje (Hybrid)")
        manual = job(2, location="Skopje")  # arrangement unknown -> manual review
        manual_first = [source([manual, accepted])]
        notifier = FakeNotifier()
        self.run_bot(manual_first, notifier)
        self.assertIn("ELIGIBLE", notifier.sent[0])
        self.assertIn("MANUAL REVIEW", notifier.sent[1])

    def test_legacy_state_file_is_still_understood(self):
        self.path.write_text(json.dumps({"seen": {"https://example.com/jobs/1": "2026-10-01"}, "last": {"wwr": 123}}))
        notifier = FakeNotifier()
        state, result = self.run_bot([source([job(1), job(2)])], notifier)
        self.assertEqual(len(notifier.sent), 1)   # job 1 was already seen
        self.assertEqual(state.last["wwr"], 123)
        self.assertEqual(result["diagnostics"].outcomes["already_seen"], 1)

    def test_tracking_parameters_do_not_create_duplicates(self):
        self.assertEqual(canonical_url("https://x.com/jobs/1/?utm_source=a&gh_src=b#apply"), "https://x.com/jobs/1")
        a, b = job(1), job(1)
        b.url += "?utm_campaign=z"
        notifier = FakeNotifier()
        self.run_bot([source([a, b])], notifier)
        self.assertEqual(len(notifier.sent), 1)

    def test_stale_queue_entries_expire_when_the_posting_disappears(self):
        state = State(self.path)
        state.queue("https://example.com/jobs/9", {"title": "x"}, {"outcome": "accepted"}, 1.0)
        state.pending["https://example.com/jobs/9"]["last_seen"] = "2020-01-01"
        state.prune()
        self.assertEqual(state.pending, {})


class DiagnosticsTests(BotCase):
    def mixed_sources(self):
        return [source([
            job(1),                                                       # accepted
            job(2, location="Skopje"),                                    # manual review
            job(3, title="Senior Backend Engineer", location="London"),   # rejected: level (also location)
            job(4, title="Junior Backend Engineer", location="London"),   # rejected: location
            job(5, title="Marketing Intern", location="Skopje (Hybrid)"), # rejected: role
            job(6, title="Backend Engineer", location="Tetovo"),          # deferred (needs description)
            Job("s", "acme", "7", "", "No URL job", "Skopje (Hybrid)"),   # invalid
        ], describe=lambda j: FILLER + "Recent graduates welcome. Python and Docker.")]

    def test_every_fetched_job_has_exactly_one_outcome(self):
        _, result = self.run_bot(self.mixed_sources(), FakeNotifier(), no_details=True)
        d = result["diagnostics"]
        self.assertEqual(d.fetched, 7)
        self.assertEqual(sum(d.outcomes.values()), 7)
        self.assertEqual(len(d.records), 7)
        self.assertEqual(dict(d.outcomes), {"accepted": 1, "manual_review": 1, "rejected_level": 1, "rejected_location": 1,
                                            "rejected_role": 1, "deferred": 1, "invalid_job": 1})

    def test_already_seen_counts_and_no_double_counting_between_filters(self):
        self.run_bot(self.mixed_sources(), FakeNotifier(), no_details=True)
        _, result = self.run_bot(self.mixed_sources(), FakeNotifier(), no_details=True)
        d = result["diagnostics"]
        self.assertEqual(d.outcomes["already_seen"], 2)  # the accepted and the manual-review job were delivered
        self.assertEqual(sum(d.outcomes.values()), d.fetched)
        # the senior job in London fails two checks but is counted once, and the overlap is visible
        self.assertEqual(d.outcomes["rejected_level"], 1)
        self.assertEqual(d.independent["level"], 1)
        self.assertEqual(d.independent["location"], 2)
        self.assertEqual(d.overlap["level+location"], 1)

    def test_diagnose_mode_changes_nothing_and_sends_nothing(self):
        notifier = FakeNotifier()
        state, result = self.run_bot(self.mixed_sources(), notifier, diagnose=True, no_details=True)
        self.assertEqual(notifier.sent, [])
        self.assertFalse(self.path.exists())
        self.assertEqual(result["diagnostics"].outcomes["accepted"], 1)
        self.assertIsNone(result["delivery"])

    def test_report_contains_the_funnel_and_reasons(self):
        _, result = self.run_bot(self.mixed_sources(), FakeNotifier(), diagnose=True, no_details=True)
        text = result["diagnostics"].report()
        for expected in ("Fetched", "Already seen", "Location rejected", "Level rejected", "Role rejected", "Accepted",
                         "Manual review", "LOC_NO_REMOTE_INDICATED", "LEVEL_SENIOR_TITLE"):
            self.assertIn(expected, text)

    def test_rejected_jobs_can_be_inspected_with_their_reason(self):
        _, result = self.run_bot(self.mixed_sources(), FakeNotifier(), diagnose=True, no_details=True)
        rejected = [r for r in result["diagnostics"].records if r["outcome"] == "rejected_location"]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["code"], "LOC_NO_REMOTE_INDICATED")
        self.assertIn("London", rejected[0]["reason"])

    def test_failing_source_is_reported_and_does_not_stop_the_run(self):
        def boom():
            raise ConnectionError("down")
        sources = [Source("broken", boom), source([job(1)])]
        notifier = FakeNotifier()
        _, result = self.run_bot(sources, notifier)
        self.assertEqual(result["diagnostics"].failed_sources, ["broken"])
        self.assertEqual(len(notifier.sent), 1)


class CommandLineTests(BotCase):
    def test_diagnose_show_and_export(self):
        import io
        from contextlib import redirect_stdout
        export = Path(self.tmp.name) / "diag.json"
        fake = [source([job(1), job(2, title="Junior Backend Engineer", location="London")])]
        buffer = io.StringIO()
        with mock.patch.object(job_bot, "build_sources", return_value=fake), mock.patch.object(job_bot, "STATE_FILE", self.path), \
                redirect_stdout(buffer):
            code = job_bot.main(["--diagnose", "--no-details", "--show", "rejected_location", "--export", str(export)])
        output = buffer.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("Fetched", output)
        self.assertIn("LOC_NO_REMOTE_INDICATED", output)
        self.assertFalse(self.path.exists())  # diagnose never touches the state
        records = json.loads(export.read_text())
        self.assertEqual(len(records), 2)
        self.assertEqual({r["outcome"] for r in records}, {"accepted", "rejected_location"})

    def test_normal_run_exits_nonzero_when_nothing_can_be_delivered(self):
        import io
        from contextlib import redirect_stdout
        fake = [source([job(1)])]
        with mock.patch.object(job_bot, "build_sources", return_value=fake), mock.patch.object(job_bot, "STATE_FILE", self.path), \
                mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(io.StringIO()):
            code = job_bot.main([])
        self.assertEqual(code, 1)                         # visible failure in CI ...
        self.assertEqual(len(State(self.path).pending), 1)  # ... but the job is kept, not lost

    def test_print_mode_delivers_to_the_console(self):
        import io
        from contextlib import redirect_stdout
        fake = [source([job(1)])]
        buffer = io.StringIO()
        with mock.patch.object(job_bot, "build_sources", return_value=fake), mock.patch.object(job_bot, "STATE_FILE", self.path), \
                redirect_stdout(buffer):
            code = job_bot.main(["--print"])
        self.assertEqual(code, 0)
        self.assertIn("ELIGIBLE", buffer.getvalue())
        self.assertEqual(len(State(self.path).seen), 1)


class DescriptionHandlingTests(BotCase):
    def test_descriptions_are_fetched_once_and_rejections_are_cached(self):
        calls = []

        def describe(j):
            calls.append(j.job_id)
            return FILLER + "5+ years of experience required. Python."
        sources = [source([job(1, title="Backend Engineer", location="Tetovo")], describe=describe)]
        _, first = self.run_bot(sources, FakeNotifier())
        self.assertEqual(first["diagnostics"].outcomes["rejected_level"], 1)
        _, second = self.run_bot(sources, FakeNotifier())
        self.assertEqual(calls, ["1"])                                   # never downloaded twice
        self.assertEqual(second["diagnostics"].outcomes["rejected_level"], 1)

    def test_cache_is_ignored_when_the_posting_changes_or_the_rules_change(self):
        calls = []
        sources = lambda title: [source([job(1, title=title, location="Tetovo")],
                                        describe=lambda j: calls.append(1) or FILLER + "5+ years of experience. Python.")]
        self.run_bot(sources("Backend Engineer"), FakeNotifier())
        self.run_bot(sources("Backend Engineer II"), FakeNotifier())        # title changed -> evaluated again
        state = self.reload()
        key = next(iter(state.evaluated))
        state.evaluated[key]["rules"] = RULES_VERSION - 1                    # rules changed since the cache was written
        state.save()
        self.run_bot(sources("Backend Engineer II"), FakeNotifier())
        self.assertEqual(self.reload().evaluated[key]["rules"], RULES_VERSION)

    def test_description_budget_defers_instead_of_dropping(self):
        described = []

        def describe(j):
            described.append(j.job_id)
            return FILLER + "Recent graduates welcome. Python and Docker."
        jobs = [job(n, title="Backend Engineer", location="Tetovo") for n in range(1, 4)]
        sources = [source(jobs, describe=describe)]
        notifier = FakeNotifier()
        state, result = self.run_bot(sources, notifier, max_details=1)
        self.assertEqual(result["diagnostics"].outcomes["deferred"], 2)
        self.assertEqual(len(notifier.sent), 1)
        self.assertEqual(state.evaluated, {})                                # deferred jobs are not cached as rejections
        self.run_bot(sources, notifier, max_details=5)
        self.assertEqual(len(notifier.sent), 3)

    def test_description_download_failure_defers_the_job(self):
        def describe(j):
            raise TimeoutError("slow")
        state, result = self.run_bot([source([job(1, title="Backend Engineer", location="Tetovo")], describe=describe)], FakeNotifier())
        self.assertEqual(result["diagnostics"].outcomes["deferred"], 1)
        self.assertEqual(result["diagnostics"].detail_failures, 1)

    def test_sources_without_descriptions_are_judged_on_what_exists(self):
        no_desc = [source([job(1, title="Backend Engineer", location="Tetovo")], describe=None)]
        _, result = self.run_bot(no_desc, FakeNotifier(), diagnose=True)
        self.assertEqual(result["diagnostics"].outcomes["manual_review"], 1)  # level unverifiable -> flagged, not dropped


class FakeResponse:
    def __init__(self, status=200, body=None, text=""):
        self.status_code, self._body, self.text = status, body or {}, text

    def json(self):
        return self._body


class TelegramTests(unittest.TestCase):
    def notifier(self, responses):
        session = mock.Mock()
        session.post.side_effect = responses
        return TelegramNotifier("TOKEN123", "42", session=session, sleep=lambda s: None), session

    def test_success(self):
        notifier, session = self.notifier([FakeResponse(200)])
        notifier.send("hi")
        self.assertEqual(session.post.call_count, 1)

    def test_rate_limit_is_retried(self):
        notifier, session = self.notifier([FakeResponse(429, {"parameters": {"retry_after": 1}}), FakeResponse(200)])
        notifier.send("hi")
        self.assertEqual(session.post.call_count, 2)

    def test_server_errors_are_retried_then_reported(self):
        notifier, session = self.notifier([FakeResponse(502)] * 3)
        with self.assertRaises(NotificationError):
            notifier.send("hi")
        self.assertEqual(session.post.call_count, 3)

    def test_client_errors_fail_immediately_without_leaking_the_token(self):
        notifier, session = self.notifier([FakeResponse(401, text="Unauthorized")])
        with self.assertRaises(NotificationError) as ctx:
            notifier.send("hi")
        self.assertEqual(session.post.call_count, 1)
        self.assertNotIn("TOKEN123", str(ctx.exception))


class SourceParsingTests(unittest.TestCase):
    def fake_get(self, mapping):
        def get(url):
            body = mapping[url]
            return mock.Mock(json=lambda: body, content=body if isinstance(body, bytes) else b"")
        return get

    def test_greenhouse_list_and_description(self):
        base = "https://boards-api.greenhouse.io/v1/boards/acme/jobs"
        get = self.fake_get({base: {"jobs": [{"id": 7, "title": "Backend Intern", "absolute_url": "https://x/7",
                                              "location": {"name": "Skopje"}, "departments": [{"name": "Eng"}]}]},
                             base + "/7": {"content": "&lt;p&gt;Learn &lt;b&gt;Python&lt;/b&gt; &amp;amp; Docker&lt;/p&gt;"}})
        src = greenhouse("acme", get)
        jobs = src.fetch()
        self.assertEqual((jobs[0].title, jobs[0].location, jobs[0].department), ("Backend Intern", "Skopje", "Eng"))
        self.assertIsNone(jobs[0].description)
        self.assertEqual(src.describe(jobs[0]), "Learn Python & Docker")

    def test_lever_includes_description_and_workplace(self):
        get = self.fake_get({"https://api.lever.co/v0/postings/acme?mode=json": [{
            "id": "abc", "text": "DevOps Intern", "hostedUrl": "https://jobs.lever.co/acme/abc", "workplaceType": "remote",
            "categories": {"location": "Berlin", "allLocations": ["Berlin", "Remote"], "commitment": "Intern", "team": "Platform"},
            "descriptionPlain": "Join us.", "lists": [{"text": "Requirements", "content": "<li>Linux</li>"}],
            "additionalPlain": "We hire widely."}]})
        j = lever("acme", get).fetch()[0]
        self.assertEqual((j.workplace_type, j.employment_type, j.remote), ("remote", "Intern", True))
        self.assertIn("Linux", j.description)
        self.assertIn("We hire widely.", j.description)

    def test_ashby_description_and_remote(self):
        get = self.fake_get({"https://api.ashbyhq.com/posting-api/job-board/acme": {"jobs": [{
            "id": "1", "title": "Software Engineer Intern", "jobUrl": "https://jobs.ashbyhq.com/acme/1", "location": "Remote",
            "isRemote": True, "workplaceType": "Remote", "employmentType": "Intern", "descriptionHtml": "<p>Python</p>",
            "secondaryLocations": [{"location": "Skopje"}]}]}})
        j = ashby("acme", get).fetch()[0]
        self.assertEqual((j.workplace_type, j.employment_type, j.description), ("remote", "Intern", "Python"))
        self.assertIn("Skopje", j.location)

    def test_remote_boards(self):
        rss = (b"<rss><channel><item><title>Acme: Junior DevOps</title><link>https://wwr/1</link><region>Anywhere in the World</region>"
               b"<description>&lt;p&gt;Linux&lt;/p&gt;</description><guid>g1</guid></item></channel></rss>")
        wwr = weworkremotely(self.fake_get({"https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss": rss})).fetch()[0]
        self.assertEqual((wwr.company, wwr.title, wwr.location, wwr.description), ("Acme", "Junior DevOps", "Anywhere in the World", "Linux"))
        get = self.fake_get({"https://remotive.com/api/remote-jobs?search=devops": {"jobs": [{
            "id": 5, "url": "https://remotive.com/5", "title": "Cloud Intern", "company_name": "Zed",
            "candidate_required_location": "Europe", "description": "<p>AWS</p>", "job_type": "internship"}]}})
        rem = remotive("devops", get).fetch()[0]
        self.assertEqual((rem.location, rem.description, rem.employment_type), ("Europe", "AWS", "internship"))

    def test_missing_optional_fields_do_not_crash(self):
        get = self.fake_get({"https://api.lever.co/v0/postings/bare?mode=json": [{"id": "1", "text": "Dev", "hostedUrl": "https://x/1"}]})
        j = lever("bare", get).fetch()[0]
        self.assertEqual((j.location, j.description), ("", None))


if __name__ == "__main__":
    unittest.main()
