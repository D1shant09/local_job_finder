import unittest

from jobfinder.normalize import (
    fingerprint,
    normalize_url,
    parse_date,
    strip_html,
)


class NormalizeTests(unittest.TestCase):
    def test_normalize_url_strips_tracking_and_fragment(self):
        dirty = (
            "HTTPS://Example.COM/Jobs/Backend-Engineer/?utm_source=rss&utm_medium=feed"
            "&fbclid=abc&job=42#apply"
        )
        self.assertEqual(
            normalize_url(dirty), "https://example.com/Jobs/Backend-Engineer?job=42"
        )

    def test_normalize_url_is_idempotent(self):
        url = "https://example.com/a?b=2&a=1"
        self.assertEqual(normalize_url(normalize_url(url)), normalize_url(url))

    def test_fingerprint_survives_url_changes(self):
        a = fingerprint("Backend Engineer", "Acme", "Remote", "https://a.example/1")
        b = fingerprint("backend engineer", "ACME", "remote", "https://b.example/2")
        self.assertEqual(a, b)

    def test_fingerprint_distinguishes_jobs(self):
        a = fingerprint("Backend Engineer", "Acme", "Remote", "https://a/1")
        b = fingerprint("Frontend Engineer", "Acme", "Remote", "https://a/1")
        self.assertNotEqual(a, b)

    def test_strip_html(self):
        raw = "<div><p>Hello&nbsp;<b>world</b></p><script>x()</script><br/>Next</div>"
        text = strip_html(raw)
        self.assertIn("Hello", text)
        self.assertIn("world", text)
        self.assertIn("Next", text)
        self.assertNotIn("<", text)
        self.assertNotIn("x()", text)

    def test_parse_date_variants(self):
        self.assertEqual(parse_date("2026-12-06"), "2026-12-06")
        self.assertEqual(parse_date("Sat, 05 Dec 2026 15:00:35 GMT"), "2026-12-05")
        self.assertIsNone(parse_date(""))
        self.assertIsNone(parse_date("not a date"))


if __name__ == "__main__":
    unittest.main()
