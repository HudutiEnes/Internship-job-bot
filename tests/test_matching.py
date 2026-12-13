import unittest

from matching import (ACCEPTED, DEFERRED, ELIGIBLE, FAIL, INELIGIBLE, MANUAL, MANUAL_REVIEW, PASS, REJECTED_LEVEL,
                      REJECTED_LOCATION, REJECTED_ROLE, REVIEW, UNKNOWN, evaluate_job, evaluate_level, evaluate_location,
                      evaluate_role, location_label, years_required)
from models import Job

FILLER = "We build reliable software for customers around the world. " * 4  # > 150 characters


def loc(location, remote=None, workplace_type=None, description=None, title=None):
    return evaluate_location(location, remote, workplace_type, description, title)


def make_job(title, location="", description=None, remote=None, workplace_type=None, employment_type=None):
    return Job("t", "company", "1", "https://example.com/jobs/1", title, location, remote, workplace_type, description,
               None, employment_type)


class LocationTests(unittest.TestCase):
    def check(self, expected, *args, code=None, **kwargs):
        verdict = loc(*args, **kwargs)
        self.assertEqual(location_label(verdict), expected, f"{args} {kwargs} -> {verdict.code}: {verdict.reason}")
        if code:
            self.assertEqual(verdict.code, code)

    def test_tetovo_accepts_every_arrangement(self):
        for text in ("Tetovo, North Macedonia", "Tetovo (Hybrid)", "Tetovo, On-site", "Tetovo (Remote)", "Tetova"):
            self.check(ELIGIBLE, text)
        self.check(ELIGIBLE, "Tetovo", workplace_type="onsite")

    def test_skopje_and_prishtina_need_hybrid_or_remote(self):
        for city in ("Skopje", "Prishtina", "Pristina", "Prishtinë", "Скопје"):
            self.check(ELIGIBLE, f"{city} (Hybrid)")
            self.check(ELIGIBLE, f"{city}, Remote")
            self.check(INELIGIBLE, f"{city}, On-site", code="LOC_LOCAL_ONSITE")
        self.check(ELIGIBLE, "Skopje", workplace_type="hybrid")
        self.check(INELIGIBLE, "Prishtina", workplace_type="onsite")

    def test_unknown_arrangement_in_skopje_is_manual_review_not_rejected(self):
        self.check(MANUAL_REVIEW, "Skopje, North Macedonia", code="LOC_LOCAL_ARRANGEMENT_UNKNOWN")

    def test_other_cities_are_rejected_unless_remote(self):
        for text in ("London", "Berlin (Hybrid)", "Dublin, On-site", "New York, NY", "Gjilan, Kosovo (On-site)"):
            self.check(INELIGIBLE, text)

    def test_remote_restricted_to_other_regions_is_ineligible(self):
        for text in ("Remote - US", "United States (Remote)", "Remote - Germany", "Remote, Canada", "Home based - Americas",
                     "Remote (UK)", "Remote - APAC"):
            self.check(INELIGIBLE, text)
        self.check(INELIGIBLE, "Berlin", workplace_type="remote")  # Lever style: city + remote flag

    def test_worldwide_remote_is_eligible(self):
        for text in ("Remote - Worldwide", "Home based - Worldwide", "Remote - Anywhere", "Anywhere (Remote)"):
            self.check(ELIGIBLE, text)

    def test_kosovo_or_macedonia_remote_is_eligible(self):
        self.check(ELIGIBLE, "Remote - Kosovo")
        self.check(ELIGIBLE, "North Macedonia (Remote)")

    def test_kosovo_without_arrangement_is_manual_review(self):
        self.check(MANUAL_REVIEW, "Kosovo")

    def test_plain_remote_depends_on_the_description(self):
        self.assertEqual(loc("Remote").status, UNKNOWN)                       # description not fetched yet
        self.assertEqual(loc("Remote", description="").status, REVIEW)         # source has no description
        self.check(MANUAL_REVIEW, "Remote", description=FILLER, code="LOC_REMOTE_REGION_UNSTATED")
        self.check(ELIGIBLE, "Remote", description=FILLER + "Candidates from Kosovo are welcome to apply.")
        self.check(ELIGIBLE, "Remote", description=FILLER + "We hire anywhere in the world.")
        self.check(INELIGIBLE, "Remote", description=FILLER + "You must be based in the US.")
        self.check(INELIGIBLE, "Remote", description=FILLER + "Applicants must be authorized to work in the United States.")
        self.check(INELIGIBLE, "Remote", description=FILLER + "You must be based in Berlin.")
        self.check(INELIGIBLE, "Remote", description=FILLER + "US citizens only. Security clearance required.")

    def test_negated_mention_of_kosovo_does_not_count_as_allowing_it(self):
        self.check(MANUAL_REVIEW, "Remote", description=FILLER + "We cannot hire in Kosovo at this time.")

    def test_europe_and_emea_are_never_assumed_eligible(self):
        self.assertEqual(loc("Remote - EMEA").status, UNKNOWN)
        self.check(MANUAL_REVIEW, "Remote - EMEA", description=FILLER, code="LOC_EUROPE_REMOTE_UNVERIFIED")
        self.check(MANUAL_REVIEW, "Remote - Europe", description=FILLER)
        self.check(INELIGIBLE, "Remote - EMEA", description=FILLER + "You must reside in the EU or UK.")
        self.check(INELIGIBLE, "Remote - Europe", description=FILLER + "You need the right to work in the EU.")
        self.check(ELIGIBLE, "Remote - EMEA", description=FILLER + "We support employees in North Macedonia.")

    def test_eu_only_remote_is_ineligible_unless_description_allows_it(self):
        self.check(INELIGIBLE, "Remote - EU", code="LOC_REMOTE_EU_ONLY")
        self.check(ELIGIBLE, "Remote - EU", description=FILLER + "Contractors in Kosovo are also considered.")

    def test_multiple_locations_use_the_best_one(self):
        self.check(ELIGIBLE, "London; Skopje (Hybrid)")
        self.check(ELIGIBLE, "London | Remote - Worldwide")
        self.check(INELIGIBLE, "London | Berlin")
        self.check(INELIGIBLE, "New York; Remote - US")

    def test_missing_location_is_manual_review(self):
        self.check(MANUAL_REVIEW, "", code="LOC_UNKNOWN")

    def test_remote_hint_in_the_title(self):
        self.assertEqual(loc("", title="Backend Developer (Remote)").status, UNKNOWN)

    def test_international_location_alone_is_not_a_reason_to_reject_a_remote_global_job(self):
        self.check(ELIGIBLE, "Remote - Worldwide", description=FILLER)


class LevelTests(unittest.TestCase):
    def status(self, title, description=None, employment_type=None):
        return evaluate_level(title, description, employment_type)

    def test_senior_titles_fail(self):
        for title in ("Senior Backend Engineer", "Staff SRE", "Principal Engineer", "Software Engineer II",
                      "Engineering Manager", "Tech Lead", "Head of Platform", "Sr. DevOps Engineer", "Cloud Architect"):
            self.assertEqual(self.status(title).status, FAIL, title)

    def test_entry_titles_pass(self):
        for title in ("Junior DevOps Engineer", "Software Engineer Intern", "Graduate Software Engineer", "Trainee Developer",
                      "Associate Software Engineer", "Werkstudent Backend", "Early Career Engineer", "Apprentice SRE",
                      "Software Engineer I"):
            self.assertEqual(self.status(title).status, PASS, title)

    def test_structured_employment_type_marks_internships(self):
        self.assertEqual(self.status("Engineer", employment_type="Intern").status, PASS)

    def test_years_of_experience_are_parsed(self):
        cases = {"5+ years of professional experience": 5, "minimum of five years experience": 5,
                 "1-3 years of experience": 1, "2 years' experience with Python": 2,
                 "3 to 5 years working experience": 3}
        for text, expected in cases.items():
            self.assertEqual(years_required(FILLER + text)[0], expected, text)
        self.assertIsNone(years_required("The company was founded 10 years ago and has a great culture.")[0])
        self.assertIsNone(years_required("Graduated within the last 2 years with a degree.")[0])

    def test_substantial_experience_fails_even_without_a_senior_title(self):
        self.assertEqual(self.status("Backend Engineer", FILLER + "5+ years of experience building services").code, "LEVEL_YEARS_REQUIRED")
        self.assertEqual(self.status("Software Engineer", FILLER + "3 years of experience").status, FAIL)
        self.assertEqual(self.status("Backend Engineer", FILLER + "You bring extensive professional experience.").status, FAIL)

    def test_low_requirements_pass_or_get_reviewed(self):
        self.assertEqual(self.status("Software Engineer", FILLER + "0-1 years of experience").status, PASS)
        self.assertEqual(self.status("Software Engineer", FILLER + "2+ years of experience").status, REVIEW)
        self.assertEqual(self.status("Junior Software Engineer", FILLER + "2 years of experience").status, PASS)

    def test_description_can_show_it_is_beginner_friendly(self):
        self.assertEqual(self.status("Software Engineer", FILLER + "Recent graduates are welcome.").code, "LEVEL_ENTRY_DESCRIPTION")

    def test_internship_ignores_requirement_wording(self):
        self.assertEqual(self.status("Software Engineering Intern", FILLER + "3 years of coursework in CS").status, PASS)

    def test_unknown_until_description_is_read_then_unspecified_is_manual_review(self):
        self.assertEqual(self.status("Backend Engineer").status, UNKNOWN)
        self.assertEqual(self.status("Backend Engineer", FILLER).status, REVIEW)
        self.assertEqual(self.status("Backend Engineer", "").status, REVIEW)


class RoleTests(unittest.TestCase):
    def test_target_roles_by_title(self):
        for title in ("Junior DevOps Engineer", "Software Engineering Intern", "Backend Developer", "Cloud Engineer",
                      "Infrastructure Engineer", "Site Reliability Engineer", "Platform Engineer", "Full Stack Developer",
                      "Systems Administrator", "Release Engineer", "Software Engineer, Sales Platform"):
            self.assertEqual(evaluate_role(title).status, PASS, title)

    def test_non_technical_titles_fail(self):
        for title in ("Sales Engineer", "Marketing Intern", "Account Executive", "Product Designer", "Recruiter",
                      "Data Scientist", "Customer Success Manager", "Business Analyst", "Marketing Technology Engineer"):
            self.assertEqual(evaluate_role(title).status, FAIL, title)

    def test_generic_titles_need_the_description(self):
        self.assertEqual(evaluate_role("Engineer").status, UNKNOWN)
        self.assertEqual(evaluate_role("Program Intern").status, UNKNOWN)
        self.assertEqual(evaluate_role("Engineer", "").status, REVIEW)  # nothing to read: flag, do not drop

    def test_description_rescues_a_generic_title(self):
        technical = FILLER + "You will work with Kubernetes, Docker, Terraform, Python and AWS."
        self.assertEqual(evaluate_role("Engineer", technical).code, "ROLE_DESCRIPTION_MATCH")
        self.assertEqual(evaluate_role("Member of Technical Staff", technical).status, PASS)

    def test_description_can_reject_a_generic_title(self):
        self.assertEqual(evaluate_role("Engineer", FILLER + "You will manage vendor contracts and budgets.").code, "ROLE_NO_TECH_SIGNAL")

    def test_titles_without_any_signal_are_rejected_without_downloading_anything(self):
        self.assertEqual(evaluate_role("Office Coordinator").code, "ROLE_TITLE_ONLY")

    def test_strongly_technical_description_can_override_an_odd_title(self):
        text = FILLER + "kubernetes docker terraform python linux aws ci/cd"
        self.assertEqual(evaluate_role("Associate", text).code, "ROLE_DESCRIPTION_ONLY")


class EvaluateJobTests(unittest.TestCase):
    def test_accepted(self):
        e = evaluate_job(make_job("Junior DevOps Engineer", "Skopje, North Macedonia (Hybrid)"))
        self.assertEqual(e.outcome, ACCEPTED)
        self.assertEqual(e.failed_stages, [])

    def test_each_job_gets_exactly_one_outcome_even_if_every_check_fails(self):
        e = evaluate_job(make_job("Senior Sales Manager", "London"))
        self.assertEqual(e.failed_stages, ["role", "level", "location"])
        self.assertEqual(e.outcome, REJECTED_ROLE)  # first failing check in role -> level -> location

    def test_attribution_order(self):
        self.assertEqual(evaluate_job(make_job("Senior Backend Engineer", "London")).outcome, REJECTED_LEVEL)
        self.assertEqual(evaluate_job(make_job("Junior Backend Engineer", "London")).outcome, REJECTED_LOCATION)

    def test_definite_rejection_does_not_wait_for_a_description(self):
        e = evaluate_job(make_job("Senior Backend Engineer", "Remote - Europe"))
        self.assertEqual(e.outcome, REJECTED_LEVEL)
        self.assertFalse(e.needs_description)

    def test_deferred_until_description_is_available(self):
        e = evaluate_job(make_job("Backend Engineer", "Tetovo"))
        self.assertEqual(e.outcome, DEFERRED)
        self.assertTrue(e.needs_description)
        again = evaluate_job(make_job("Backend Engineer", "Tetovo", FILLER + "Recent graduates welcome. Python."))
        self.assertEqual(again.outcome, ACCEPTED)

    def test_uncertain_jobs_become_manual_review_not_rejections(self):
        e = evaluate_job(make_job("Software Engineer Intern", "Remote - EMEA", FILLER + "Python and Docker."))
        self.assertEqual(e.outcome, MANUAL)
        self.assertIn("EMEA", e.primary_reason)
        e2 = evaluate_job(make_job("Software Engineer Intern", "Skopje"))
        self.assertEqual(e2.outcome, MANUAL)

    def test_international_job_is_not_rejected_just_for_being_international(self):
        e = evaluate_job(make_job("Software Engineering Intern", "Remote - Worldwide", FILLER + "Python."))
        self.assertEqual(e.outcome, ACCEPTED)

    def test_role_level_location_are_independent(self):
        # same role/level, different location -> only the location verdict changes
        ok = evaluate_job(make_job("Junior Backend Developer", "Skopje (Hybrid)"))
        bad = evaluate_job(make_job("Junior Backend Developer", "Skopje (On-site)"))
        self.assertEqual((ok.role.status, ok.level.status), (bad.role.status, bad.level.status))
        self.assertNotEqual(ok.location.status, bad.location.status)

    def test_summary_is_json_serialisable_and_explains_itself(self):
        import json
        s = evaluate_job(make_job("Junior Backend Developer", "London")).summary()
        json.dumps(s)
        self.assertTrue(s["primary_reason"])
        self.assertEqual(s["location"][0], FAIL)


if __name__ == "__main__":
    unittest.main()
