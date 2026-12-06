import unittest
from datetime import date, timedelta

from jobfinder.eligibility import evaluate, required_years
from jobfinder.models import Job


def settings(**overrides):
    base = dict(
        blocked_companies=["BadCorp"],
        title_blocklist=["senior", "sr.", "staff", "principal", "lead", "director", "manager"],
        max_years_experience=2,
        max_age_days=30,
        allowed_locations=["remote", "india"],
    )
    base.update(overrides)
    return type("S", (), base)()


def job(**overrides):
    base = dict(
        title="Junior Backend Engineer",
        url="https://example.com/job",
        company="GoodCo",
        location="Remote",
        description="Python and SQL. 0-2 years experience.",
        posted_at=date.today().isoformat(),
    )
    base.update(overrides)
    return Job(**base)


class EligibilityTests(unittest.TestCase):
    def test_junior_remote_passes(self):
        decision = evaluate(job(), settings())
        self.assertTrue(decision.eligible, decision.reasons)

    def test_senior_rejected(self):
        decision = evaluate(job(title="Senior Backend Engineer"), settings())
        self.assertFalse(decision.eligible)
        self.assertIn("seniority", decision.reason_text)

    def test_senior_associate_not_rescued_by_entry_word(self):
        decision = evaluate(job(title="Senior Associate Engineer"), settings())
        self.assertFalse(decision.eligible)

    def test_too_much_experience_rejected(self):
        decision = evaluate(
            job(title="Backend Engineer", description="Requires 5+ years of experience."),
            settings(),
        )
        self.assertFalse(decision.eligible)
        self.assertIn("5+", decision.reason_text)

    def test_range_uses_lower_bound(self):
        self.assertEqual(required_years("0-2 years of experience"), 0)
        self.assertEqual(required_years("3-5 years experience"), 3)

    def test_company_history_years_do_not_count_as_experience(self):
        decision = evaluate(
            job(description="Our company has 5-10 years of history. Entry level role."),
            settings(),
        )
        self.assertTrue(decision.eligible, decision.reasons)

    def test_two_plus_years_allowed(self):
        decision = evaluate(
            job(description="2+ years of professional experience with Python."),
            settings(),
        )
        self.assertTrue(decision.eligible, decision.reasons)

    def test_stale_job_rejected(self):
        old = (date.today() - timedelta(days=90)).isoformat()
        decision = evaluate(job(posted_at=old), settings())
        self.assertFalse(decision.eligible)
        self.assertIn("older", decision.reason_text)

    def test_disallowed_location_rejected(self):
        decision = evaluate(job(location="New York, USA"), settings())
        self.assertFalse(decision.eligible)
        self.assertIn("location", decision.reason_text)

    def test_empty_location_is_permissive(self):
        decision = evaluate(job(location=""), settings())
        self.assertTrue(decision.eligible, decision.reasons)

    def test_blocked_company_rejected(self):
        decision = evaluate(job(company="BadCorp Inc"), settings())
        self.assertFalse(decision.eligible)
        self.assertIn("blocked company", decision.reason_text)

    def test_grade_blind_member_of_technical_staff_not_blocked_by_staff(self):
        decision = evaluate(
            job(title="Member of Technical Staff - New Grad"),
            settings(),
        )
        self.assertTrue(decision.eligible, decision.reasons)

    def test_foreign_country_remote_is_rejected(self):
        for title, loc, desc in (
            ("Backend Engineer", "London (Remote)", "Python 0-2 years."),
            ("Product Designer", "United States (Remote)", "0-2 years."),
            (
                "Mission Catalyst – Remote, U.S. Various Locations",
                "Remote",
                "Location: Remote, U. S. -based. 0-2 years.",
            ),
        ):
            decision = evaluate(job(title=title, location=loc, description=desc), settings())
            self.assertFalse(decision.eligible, f"{title} / {loc} should be rejected")
            self.assertIn("location not allowed", decision.reason_text)

    def test_strict_location_gates_blank_and_unspecified_remote(self):
        strict = settings(strict_location=True)

        # Blank location rejected unless text names allowed location/global
        blank_bad = evaluate(job(location="", description="Python role."), strict)
        self.assertFalse(blank_bad.eligible)
        self.assertIn("missing location", blank_bad.reason_text)

        blank_india = evaluate(
            job(location="", description="Based in Bengaluru, India. 0-2 years."),
            strict,
        )
        self.assertTrue(blank_india.eligible, blank_india.reasons)

        # Bare "Remote" with no India/Worldwide rejected in strict mode
        bare_remote = evaluate(job(location="Remote", description="Python 0-2 years."), strict)
        self.assertFalse(bare_remote.eligible)
        self.assertIn("strict mode", bare_remote.reason_text)

        # Explicit India, Worldwide, and HQ-in-Berlin-role-in-India pass
        self.assertTrue(evaluate(job(location="Remote - India"), strict).eligible)
        self.assertTrue(evaluate(job(location="Anywhere in the World"), strict).eligible)
        hq_elsewhere = evaluate(
            job(
                location="Bengaluru, India",
                description="Our HQ is in Berlin, Germany. Role in Bengaluru.",
            ),
            strict,
        )
        self.assertTrue(hq_elsewhere.eligible, hq_elsewhere.reasons)


if __name__ == "__main__":
    unittest.main()
