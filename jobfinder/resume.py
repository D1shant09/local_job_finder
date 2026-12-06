"""Load the candidate resume from a text, Markdown, PDF or DOCX file."""

from __future__ import annotations

from pathlib import Path

from .normalize import truncate

DEFAULT_CANDIDATES = ("resume.pdf", "resume.txt", "resume.md", "resume.docx")
SUPPORTED_SUFFIXES = {".pdf", ".txt", ".md", ".markdown", ".docx"}


class ResumeError(RuntimeError):
    pass


def discover_resume(root: Path) -> Path | None:
    """Return the first conventional resume file found in ``root``."""
    for name in DEFAULT_CANDIDATES:
        candidate = Path(root) / name
        if candidate.is_file():
            return candidate
    return None


def _read_pdf(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise ResumeError(
            "PDF resumes require pypdf. Install it with: pip install pypdf"
        ) from exc
    reader = PdfReader(str(path))
    pages = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except Exception:
            continue
    return "\n".join(pages)


def _read_docx(path: Path) -> str:
    try:
        from docx import Document
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise ResumeError(
            "DOCX resumes require python-docx. Install it with: pip install python-docx"
        ) from exc
    document = Document(str(path))
    return "\n".join(paragraph.text for paragraph in document.paragraphs)


def load_resume_text(path: str | Path, max_chars: int = 12000) -> str:
    """Extract plain text from a resume file.

    Raises :class:`ResumeError` when the file is missing, unsupported or has no
    extractable text.
    """
    path = Path(path)
    if not path.is_file():
        raise ResumeError(f"Resume file not found: {path}")

    suffix = path.suffix.lower()
    if suffix == ".pdf":
        text = _read_pdf(path)
    elif suffix == ".docx":
        text = _read_docx(path)
    elif suffix in {".txt", ".md", ".markdown", ""}:
        text = path.read_text(encoding="utf-8", errors="replace")
    else:
        raise ResumeError(
            f"Unsupported resume format {suffix!r}. Use PDF, TXT, MD or DOCX."
        )

    text = text.replace("\x00", "").strip()
    if not text:
        raise ResumeError(f"Resume {path} contains no extractable text")
    return truncate(text, max_chars)
