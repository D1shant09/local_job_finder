import os
import tempfile
import unittest
from pathlib import Path

from jobfinder.resume import ResumeError, discover_resume, load_resume_text


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_load_txt(self):
        path = self.root / "resume.txt"
        path.write_text("Jane Doe\nPython backend engineer\n", encoding="utf-8")
        text = load_resume_text(path)
        self.assertIn("Jane Doe", text)
        self.assertIn("Python backend engineer", text)

    def test_load_markdown(self):
        path = self.root / "resume.md"
        path.write_text("# Jane Doe\n\n- Python\n- SQL\n", encoding="utf-8")
        self.assertIn("SQL", load_resume_text(path))

    def test_missing_file_raises(self):
        with self.assertRaises(ResumeError):
            load_resume_text(self.root / "nope.pdf")

    def test_empty_file_raises(self):
        path = self.root / "resume.txt"
        path.write_text("   \n", encoding="utf-8")
        with self.assertRaises(ResumeError):
            load_resume_text(path)

    def test_unsupported_format_raises(self):
        path = self.root / "resume.rtf"
        path.write_text("hello", encoding="utf-8")
        with self.assertRaises(ResumeError):
            load_resume_text(path)

    def test_truncates_long_resume(self):
        path = self.root / "resume.txt"
        path.write_text("x" * 5000, encoding="utf-8")
        self.assertLessEqual(len(load_resume_text(path, max_chars=100)), 100)

    def test_discover_prefers_pdf(self):
        (self.root / "resume.txt").write_text("txt", encoding="utf-8")
        (self.root / "resume.pdf").write_bytes(b"%PDF-1.4 fake")
        self.assertEqual(discover_resume(self.root).suffix, ".pdf")

    def test_discover_returns_none_when_absent(self):
        self.assertIsNone(discover_resume(self.root))


if __name__ == "__main__":
    unittest.main()
