"""AI-powered resume parser, style-preserving DOCX customizer, and COM PDF compiler."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from docx import Document
from docx.text.paragraph import Paragraph
from pypdf import PdfReader

from ai_client import AIClient, DEFAULT_PROVIDER_ORDER, translate_to_english_if_needed
from client_config import JD_KEYWORDS
from customizers import load_customizer_module
from lock_util import word_com_lock
from logger_util import get_logger
from settings import AppSettings

logger = get_logger("resume_customizer")

_SUMMARY_HEADERS = {
    "professional summary",
    "summary",
    "executive summary",
    "career summary",
    "profile summary",
    "profile",
    "objective",
}

_EXPERIENCE_HEADERS = {
    "experience",
    "work experience",
    "professional experience",
    "project experience",
    "projects",
    "key projects",
    "employment history",
}

_SKILLS_HEADERS = {
    "technical skills",
    "skills",
    "core competencies",
    "technical competencies",
    "technologies",
    "skills & tools",
}

_LOCKED_HEADERS = {
    "education",
    "academic background",
    "certifications",
    "licenses",
    "licenses & certifications",
    "awards",
    "publications",
    "references",
}

_DATE_OR_COMPANY_HEADER_RE = re.compile(
    r"(?:\b(?:19|20)\d{2}\b.*\b(?:19|20)\d{2}|present|current\b)",
    re.IGNORECASE,
)


class ResumeParseError(RuntimeError):
    """Raised when an input resume (.docx or .pdf) cannot be parsed."""


class PdfConversionError(RuntimeError):
    """Raised when Word COM DOCX-to-PDF compilation fails."""


@dataclass
class ResumeStructure:
    """Extracted modifiable paragraph references and plain text from a resume."""

    document: Document
    summary_paragraphs: list[Paragraph] = field(default_factory=list)
    experience_paragraphs: list[Paragraph] = field(default_factory=list)
    skills_paragraphs: list[Paragraph] = field(default_factory=list)

    @property
    def summary_texts(self) -> list[str]:
        return [p.text.strip() for p in self.summary_paragraphs]

    @property
    def experience_texts(self) -> list[str]:
        return [p.text.strip() for p in self.experience_paragraphs]

    @property
    def skills_texts(self) -> list[str]:
        return [p.text.strip() for p in self.skills_paragraphs]


@dataclass(frozen=True)
class CustomizationResult:
    """Output metadata from a resume customization run."""

    source_path: Path
    customized_docx_path: Path
    customized_pdf_path: Path | None
    ai_provider: str
    ai_model: str
    matched_jd_keywords: list[str]
    rewritten_summary_count: int
    rewritten_experience_count: int
    rewritten_skills_count: int


def sanitize_ascii_filename(raw_name: str, fallback: str = "Candidate") -> str:
    """Sanitize a candidate name into an ASCII-safe filename component."""
    ascii_only = raw_name.encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", ascii_only).strip("_")
    return cleaned or fallback


def build_customized_filenames(candidate_name: str, scratch_dir: Path) -> tuple[Path, Path]:
    """Generate unique timestamped ASCII-safe DOCX and PDF paths inside scratch/."""
    scratch_dir.mkdir(parents=True, exist_ok=True)
    safe_name = sanitize_ascii_filename(candidate_name)
    stamp = int(time.time() * 1000)
    docx_path = scratch_dir / f"{safe_name}_Resume_{stamp}.docx"
    pdf_path = scratch_dir / f"{safe_name}_Resume_{stamp}.pdf"
    return docx_path, pdf_path


def extract_jd_keywords(job_description: str, max_keywords: int = 12) -> list[str]:
    """Extract matching technology keywords from a job description without substring false positives."""
    text = job_description or ""
    if not text.strip():
        return []

    matches: list[str] = []
    for kw in JD_KEYWORDS:
        escaped = re.escape(kw)
        # Require non-alphanumeric boundaries so e.g. 'Go' != 'going' and 'Java' != 'JavaScript'
        pattern = re.compile(rf"(?<![A-Za-z0-9_.+#]){escaped}(?![A-Za-z0-9+#])", re.IGNORECASE)
        if pattern.search(text):
            matches.append(kw)
            if len(matches) >= max_keywords:
                break
    return matches


def _normalize_heading_text(text: str) -> str:
    cleaned = re.sub(r"[:\-–—|_]+", " ", (text or "").strip().lower())
    return " ".join(cleaned.split())


def _classify_heading(text: str) -> str | None:
    """Return section key if text matches a resume section heading, else None."""
    stripped = (text or "").strip()
    if not stripped or len(stripped) > 60:
        return None

    normalized = _normalize_heading_text(stripped)
    if normalized in _SUMMARY_HEADERS:
        return "summary"
    if normalized in _EXPERIENCE_HEADERS:
        return "experience"
    if normalized in _SKILLS_HEADERS:
        return "skills"
    if normalized in _LOCKED_HEADERS:
        return "locked"
    return None


def _is_employment_header_line(paragraph: Paragraph) -> bool:
    """Detect short job-title/company/date lines so employment history is preserved verbatim."""
    text = paragraph.text.strip()
    if not text:
        return False
    if len(text) <= 120 and _DATE_OR_COMPANY_HEADER_RE.search(text):
        return True
    # Short single-line bold headings without punctuation-heavy sentences
    if len(text) <= 85 and paragraph.runs and all(r.bold for r in paragraph.runs if r.text.strip()):
        if not text.endswith(".") and "," not in text:
            return True
    return False


def convert_pdf_to_docx(pdf_path: Path, output_docx_path: Path) -> Path:
    """Validate PDF readability and convert it into an editable DOCX using pdf2docx."""
    if not pdf_path.exists():
        raise ResumeParseError(f"Resume PDF not found: {pdf_path}")

    try:
        reader = PdfReader(str(pdf_path))
        if reader.is_encrypted:
            raise ResumeParseError(f"Resume PDF is encrypted and cannot be parsed: {pdf_path.name}")
        if len(reader.pages) == 0:
            raise ResumeParseError(f"Resume PDF contains zero pages: {pdf_path.name}")
        extracted_text = "".join((page.extract_text() or "") for page in reader.pages).strip()
        if not extracted_text:
            raise ResumeParseError(
                f"Resume PDF '{pdf_path.name}' contains no extractable text (possibly scanned image)."
            )
    except ResumeParseError:
        raise
    except Exception as exc:
        raise ResumeParseError(f"Failed reading PDF '{pdf_path.name}': {exc}") from exc

    output_docx_path.parent.mkdir(parents=True, exist_ok=True)
    converter = None
    try:
        from pdf2docx import Converter as Pdf2DocxConverter

        converter = Pdf2DocxConverter(str(pdf_path))
        converter.convert(str(output_docx_path))
    except Exception as exc:
        raise ResumeParseError(f"pdf2docx failed converting '{pdf_path.name}': {exc}") from exc
    finally:
        if converter is not None:
            try:
                converter.close()
            except Exception:
                pass

    if not output_docx_path.exists() or output_docx_path.stat().st_size == 0:
        raise ResumeParseError(f"Converted DOCX was empty for '{pdf_path.name}'.")
    return output_docx_path


def load_source_docx(source_path: Path, scratch_dir: Path) -> Path:
    """Return a valid DOCX path for customization (converting PDF if necessary)."""
    if not source_path.exists() or not source_path.is_file():
        raise ResumeParseError(f"Resume file does not exist: {source_path}")

    ext = source_path.suffix.lower()
    if ext == ".docx":
        return source_path
    if ext == ".pdf":
        temp_docx = scratch_dir / f"_converted_{sanitize_ascii_filename(source_path.stem)}_{int(time.time())}.docx"
        return convert_pdf_to_docx(source_path, temp_docx)

    raise ResumeParseError(f"Unsupported resume format '{ext}'. Expected .docx or .pdf.")


def extract_resume_structure(docx_path: Path) -> ResumeStructure:
    """Parse a DOCX resume and identify Summary, Project Experience, and Technical Skills nodes."""
    try:
        doc = Document(str(docx_path))
    except Exception as exc:
        raise ResumeParseError(f"Failed to open DOCX '{docx_path.name}': {exc}") from exc

    structure = ResumeStructure(document=doc)
    current_section: str | None = None

    for para in doc.paragraphs:
        text = para.text.strip()
        if not text:
            continue

        detected = _classify_heading(text)
        if detected is not None:
            current_section = detected
            continue

        if current_section == "summary":
            structure.summary_paragraphs.append(para)
        elif current_section == "experience":
            if not _is_employment_header_line(para):
                structure.experience_paragraphs.append(para)
        elif current_section == "skills":
            structure.skills_paragraphs.append(para)
        elif current_section == "locked":
            continue

    # Detect skills stored inside Word tables (either headed by Technical Skills or label-value rows)
    seen_para_ids = {id(p._element) for p in structure.skills_paragraphs}
    for table in doc.tables:
        table_in_skills = False
        for row in table.rows:
            row_texts = [cell.text.strip() for cell in row.cells]
            if not any(row_texts):
                continue

            first_norm = _normalize_heading_text(row_texts[0])
            if first_norm in _SKILLS_HEADERS:
                table_in_skills = True
                continue
            if first_norm in _LOCKED_HEADERS or first_norm in _EXPERIENCE_HEADERS:
                table_in_skills = False
                continue

            # Two-column skill tables often look like "Languages | Java, Python"
            is_skill_row = table_in_skills or (
                len(row.cells) >= 2
                and len(row_texts[0]) <= 35
                and any(
                    hint in first_norm
                    for hint in (
                        "skill",
                        "language",
                        "framework",
                        "cloud",
                        "database",
                        "tool",
                        "devops",
                        "frontend",
                        "backend",
                        "testing",
                        "technolog",
                    )
                )
            )
            if not is_skill_row:
                continue

            target_cells = row.cells[1:] if len(row.cells) >= 2 and row_texts[0] else row.cells
            for cell in target_cells:
                for p in cell.paragraphs:
                    if p.text.strip() and id(p._element) not in seen_para_ids:
                        structure.skills_paragraphs.append(p)
                        seen_para_ids.add(id(p._element))

    return structure


def _rewrite_paragraph_preserving_style(paragraph: Paragraph, new_text: str) -> None:
    """Overwrite paragraph text run-by-run while preserving original font/style properties."""
    cleaned = " ".join((new_text or "").split())
    if not cleaned:
        return

    runs = paragraph.runs
    if not runs:
        paragraph.text = cleaned
        return

    # Preserve bold category prefix if run[0] is a short label like "Cloud:" or "Summary:"
    if len(runs) >= 2:
        first_text = runs[0].text
        if first_text and len(first_text) <= 40 and ":" in first_text:
            prefix = first_text.strip()
            if cleaned.lower().startswith(prefix.lower()):
                remainder = cleaned[len(prefix) :].lstrip()
                runs[0].text = first_text if first_text.endswith(" ") else f"{prefix} "
                runs[1].text = remainder
                for extra in runs[2:]:
                    extra.text = ""
                return

    runs[0].text = cleaned
    for extra in runs[1:]:
        extra.text = ""


def _clean_consecutive_blank_paragraphs(paragraphs: Sequence[Paragraph]) -> None:
    """Remove text from redundant consecutive empty paragraphs without deleting structure."""
    previous_blank = False
    for para in paragraphs:
        is_blank = not para.text.strip()
        if is_blank and previous_blank:
            # Collapse excess empty spacing paragraph cleanly
            p_elem = para._element
            parent = p_elem.getparent()
            if parent is not None:
                parent.remove(p_elem)
            continue
        previous_blank = is_blank


def _align_rewritten_items(originals: list[str], rewritten: Any) -> list[str]:
    """Ensure AI-returned list matches original paragraph count safely."""
    if not originals:
        return []
    if isinstance(rewritten, str):
        candidates = [line.strip() for line in rewritten.splitlines() if line.strip()]
    elif isinstance(rewritten, list):
        candidates = [str(item).strip() for item in rewritten if str(item).strip()]
    else:
        return list(originals)

    if not candidates:
        return list(originals)

    aligned: list[str] = []
    for idx, orig in enumerate(originals):
        if idx < len(candidates) and candidates[idx]:
            aligned.append(candidates[idx])
        else:
            aligned.append(orig)
    return aligned


def apply_rewritten_sections(
    structure: ResumeStructure,
    rewritten_summary: list[str],
    rewritten_paragraphs: list[str],
    rewritten_skills: list[str],
) -> tuple[int, int, int]:
    """Apply rewritten texts into the DOCX run-by-run and return modified counts."""
    summary_aligned = _align_rewritten_items(structure.summary_texts, rewritten_summary)
    exp_aligned = _align_rewritten_items(structure.experience_texts, rewritten_paragraphs)
    skills_aligned = _align_rewritten_items(structure.skills_texts, rewritten_skills)

    for para, text in zip(structure.summary_paragraphs, summary_aligned):
        _rewrite_paragraph_preserving_style(para, text)

    for para, text in zip(structure.experience_paragraphs, exp_aligned):
        _rewrite_paragraph_preserving_style(para, text)

    for para, text in zip(structure.skills_paragraphs, skills_aligned):
        _rewrite_paragraph_preserving_style(para, text)

    _clean_consecutive_blank_paragraphs(structure.document.paragraphs)
    return len(summary_aligned), len(exp_aligned), len(skills_aligned)


def convert_docx_to_pdf(
    docx_path: Path,
    pdf_path: Path,
    lock_timeout_seconds: float = 120.0,
) -> Path:
    """Compile a DOCX into PDF using docx2pdf under the serialized Word COM mutex lock."""
    if os.name != "nt":
        raise PdfConversionError("Microsoft Word COM PDF conversion requires Windows.")

    if not docx_path.exists():
        raise PdfConversionError(f"DOCX file missing for PDF conversion: {docx_path}")

    pdf_path.parent.mkdir(parents=True, exist_ok=True)

    with word_com_lock(timeout_seconds=lock_timeout_seconds):
        pythoncom_mod = None
        co_initialized = False
        try:
            import pythoncom  # type: ignore

            pythoncom_mod = pythoncom
            pythoncom_mod.CoInitialize()
            co_initialized = True
        except Exception:
            pass

        try:
            from docx2pdf import convert as docx2pdf_convert

            docx2pdf_convert(str(docx_path.resolve()), str(pdf_path.resolve()))
        except Exception as exc:
            raise PdfConversionError(
                f"Microsoft Word COM conversion failed for '{docx_path.name}'. "
                f"Ensure Microsoft Word is installed and licensed. Details: {exc}"
            ) from exc
        finally:
            if co_initialized and pythoncom_mod is not None:
                try:
                    pythoncom_mod.CoUninitialize()
                except Exception:
                    pass

    if not pdf_path.exists() or pdf_path.stat().st_size == 0:
        raise PdfConversionError(f"PDF output was not generated at {pdf_path}")
    return pdf_path


def _build_tailoring_prompts(
    structure: ResumeStructure,
    job_description: str,
    candidate_role: str,
    matched_keywords: list[str],
) -> tuple[str, str]:
    system_prompt = (
        "You are an expert technical resume editor for US C2C IT consultants. "
        "CRITICAL INTEGRITY RULES:\n"
        "1. NEVER invent candidate experience, companies, job titles, dates, or projects.\n"
        "2. NEVER fabricate technical skills the candidate does not already possess or cannot "
        "truthfully support from their existing text.\n"
        "3. NEVER modify educational qualifications or employment history.\n"
        "4. Only improve clarity, impact, and alignment of existing bullets/paragraphs, naturally "
        "weaving relevant JD keywords (2-3 relevant mentions per project block where truthful).\n"
        "5. Return ONLY a valid JSON object with exact keys: "
        '"rewritten_summary" (array of strings), '
        '"rewritten_paragraphs" (array of strings), '
        '"rewritten_skills" (array of strings). '
        "Each array MUST preserve the exact same item count and order as its input array."
    )

    payload = {
        "target_role": candidate_role,
        "matched_jd_keywords": matched_keywords,
        "job_description": job_description[:3500],
        "summary_paragraphs": structure.summary_texts,
        "experience_paragraphs": structure.experience_texts,
        "skills_items": structure.skills_texts,
    }
    user_prompt = (
        "Tailor the candidate resume sections below to the job description while preserving "
        "all factual history and exact array lengths.\n\n"
        + json.dumps(payload, indent=2)
    )
    return system_prompt, user_prompt


def customize_resume(
    source_resume_path: Path,
    job_description: str,
    candidate_profile: dict[str, Any],
    settings: AppSettings,
    candidate_role: str = "",
    ai_client: AIClient | None = None,
    convert_pdf: bool = True,
    provider_order: Sequence[str] = DEFAULT_PROVIDER_ORDER,
) -> CustomizationResult:
    """Customize a candidate resume (.docx or .pdf) for a JD and optionally compile to PDF."""
    customizer_name = str(candidate_profile.get("customizer", "")).strip()
    if customizer_name:
        custom_mod = load_customizer_module(customizer_name)
        if custom_mod is not None and hasattr(custom_mod, "customize_document"):
            client = ai_client or AIClient(settings)
            return custom_mod.customize_document(
                source_path=source_resume_path,
                job_description=job_description,
                candidate_profile=candidate_profile,
                ai_client=client,
                scratch_dir=settings.scratch_dir,
                convert_pdf=convert_pdf,
            )

    working_docx_source = load_source_docx(source_resume_path, settings.scratch_dir)
    structure = extract_resume_structure(working_docx_source)

    if (
        not structure.summary_paragraphs
        and not structure.experience_paragraphs
        and not structure.skills_paragraphs
    ):
        raise ResumeParseError(
            f"Could not detect Summary, Experience, or Technical Skills sections in '{source_resume_path.name}'."
        )

    client = ai_client or AIClient(settings)
    job_description, _ = translate_to_english_if_needed(
        job_description, settings=settings, ai_client=client
    )
    matched_keywords = extract_jd_keywords(job_description)
    system_prompt, user_prompt = _build_tailoring_prompts(
        structure=structure,
        job_description=job_description,
        candidate_role=candidate_role,
        matched_keywords=matched_keywords,
    )
    ai_resp = client.generate_json(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        required_keys=("rewritten_summary", "rewritten_paragraphs", "rewritten_skills"),
        provider_order=provider_order,
    )
    assert ai_resp.parsed_json is not None

    sum_cnt, exp_cnt, skill_cnt = apply_rewritten_sections(
        structure=structure,
        rewritten_summary=ai_resp.parsed_json["rewritten_summary"],
        rewritten_paragraphs=ai_resp.parsed_json["rewritten_paragraphs"],
        rewritten_skills=ai_resp.parsed_json["rewritten_skills"],
    )

    candidate_name = str(candidate_profile.get("name", "Candidate"))
    out_docx, out_pdf = build_customized_filenames(candidate_name, settings.scratch_dir)
    structure.document.save(str(out_docx))
    logger.info("Saved customized DOCX to %s", out_docx.name)

    final_pdf: Path | None = None
    if convert_pdf:
        final_pdf = convert_docx_to_pdf(out_docx, out_pdf)
        logger.info("Compiled customized PDF to %s", final_pdf.name)

    return CustomizationResult(
        source_path=source_resume_path,
        customized_docx_path=out_docx,
        customized_pdf_path=final_pdf,
        ai_provider=ai_resp.provider,
        ai_model=ai_resp.model,
        matched_jd_keywords=matched_keywords,
        rewritten_summary_count=sum_cnt,
        rewritten_experience_count=exp_cnt,
        rewritten_skills_count=skill_cnt,
    )
