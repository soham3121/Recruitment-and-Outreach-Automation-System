"""Whitespace formatting for job descriptions."""


def normalize_job_spacing(text: str) -> str:
    """Format a description as continuous text with single spaces."""
    cleaned = (text or "").translate({0x200B: None, 0xFEFF: None, 0x2060: None})
    return " ".join(cleaned.split())
