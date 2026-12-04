"""Unit tests for Phase 4 AI fallback client and resume customization engine."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import requests
from docx import Document
from docx.shared import Pt, RGBColor

import resume_customizer
from ai_client import AIClient, AIProviderError
from settings import AppSettings


def _make_settings(tmp_path: Path, **env_overrides: str) -> AppSettings:
    env_file = tmp_path / ".env"
    lines = [
        f"GEMINI_API_KEY={env_overrides.get('GEMINI_API_KEY', 'AIzaSyTestKey1234567890abcd')}",
        f"GROQ_API_KEY={env_overrides.get('GROQ_API_KEY', 'gsk_testkey1234567890abcdef')}",
        f"OPENROUTER_API_KEY={env_overrides.get('OPENROUTER_API_KEY', 'sk-or-v1-testkey1234567890')}",
    ]
    env_file.write_text("\n".join(lines), encoding="utf-8")
    # Build via clean environment override
    cfg = AppSettings.from_env(env_file)
    return AppSettings(
        gmail_email=cfg.gmail_email,
        gmail_app_password=cfg.gmail_app_password,
        team_lead_email=cfg.team_lead_email,
        admin_bcc_email=cfg.admin_bcc_email,
        cc_candidate_on_outreach=cfg.cc_candidate_on_outreach,
        gemini_api_key=env_overrides.get("GEMINI_API_KEY", "AIzaSyTestKey1234567890abcd"),
        gemini_model=cfg.gemini_model,
        groq_api_key=env_overrides.get("GROQ_API_KEY", "gsk_testkey1234567890abcdef"),
        groq_model=cfg.groq_model,
        openrouter_api_key=env_overrides.get("OPENROUTER_API_KEY", "sk-or-v1-testkey1234567890"),
        openrouter_model=cfg.openrouter_model,
        daily_email_limit=cfg.daily_email_limit,
        email_send_delay_seconds=cfg.email_send_delay_seconds,
        followup_days=cfg.followup_days,
        followup_max_count=cfg.followup_max_count,
        imap_default_lookback_days=cfg.imap_default_lookback_days,
        log_level=cfg.log_level,
        session_file=tmp_path / "session.json",
        recruiters_csv=tmp_path / "recruiters.csv",
        email_history_csv=tmp_path / "email_sent_history.csv",
        clients_dir=tmp_path / "clients",
        scratch_dir=tmp_path / "scratch",
        analytics_report_html=tmp_path / "analytics_report.html",
    )


def _create_styled_resume_docx(path: Path) -> Path:
    doc = Document()

    title = doc.add_paragraph()
    r_title = title.add_run("Jane Doe")
    r_title.bold = True
    r_title.font.name = "Calibri"
    r_title.font.size = Pt(16)

    doc.add_heading("PROFESSIONAL SUMMARY", level=1)
    p_sum = doc.add_paragraph()
    r_sum = p_sum.add_run("Frontend engineer with 5 years of React and TypeScript UI development.")
    r_sum.font.name = "Georgia"
    r_sum.font.size = Pt(10.5)
    r_sum.font.color.rgb = RGBColor(0x22, 0x33, 0x44)

    doc.add_heading("EXPERIENCE", level=1)
    p_job = doc.add_paragraph()
    r_job = p_job.add_run("Acme FinTech | Senior React Developer | Jan 2021 - Present")
    r_job.bold = True

    p_bullet = doc.add_paragraph(style="List Bullet")
    r_b = p_bullet.add_run("Built React dashboards and REST API integrations.")
    r_b.font.name = "Georgia"
    r_b.font.size = Pt(10)

    doc.add_heading("TECHNICAL SKILLS", level=1)
    tbl = doc.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Frontend:"
    p_cell = tbl.cell(0, 1).paragraphs[0]
    r_cell = p_cell.add_run("React, TypeScript, Redux")
    r_cell.italic = True
    tbl.cell(1, 0).text = "Cloud:"
    tbl.cell(1, 1).text = "AWS, Docker"

    doc.add_heading("EDUCATION", level=1)
    doc.add_paragraph("B.S. in Computer Science, University of Texas at Dallas")

    doc.save(str(path))
    return path


class _FakeResp:
    def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeSession:
    def __init__(self, responder) -> None:
        self._responder = responder
        self.calls: list[str] = []

    def post(self, url: str, **kwargs: Any) -> _FakeResp:
        self.calls.append(url)
        return self._responder(url, kwargs)


def test_ai_client_fallback_chain_and_error_handling(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path)

    def responder(url: str, _kwargs: Any) -> _FakeResp:
        if "generativelanguage.googleapis.com" in url:
            return _FakeResp(429, {"error": "rate limit"})
        if "api.groq.com" in url:
            return _FakeResp(
                200,
                {
                    "choices": [
                        {
                            "message": {
                                "content": '```json\n{"rewritten_summary": ["S"], "rewritten_paragraphs": ["P"], "rewritten_skills": ["K"]}\n```'
                            }
                        }
                    ]
                },
            )
        raise AssertionError(f"Unexpected call to {url}")

    session = _FakeSession(responder)
    client = AIClient(cfg, session=session)  # type: ignore[arg-type]
    res = client.generate_json(
        system_prompt="sys",
        user_prompt="usr",
        required_keys=("rewritten_summary", "rewritten_paragraphs", "rewritten_skills"),
    )
    assert res.provider == "groq"
    assert res.parsed_json["rewritten_summary"] == ["S"]
    assert len(session.calls) == 2

    # When all providers fail, raise AIProviderError
    fail_session = _FakeSession(lambda _u, _k: _FakeResp(500, {}))
    fail_client = AIClient(cfg, session=fail_session)  # type: ignore[arg-type]
    with pytest.raises(AIProviderError):
        fail_client.generate_json("sys", "usr", required_keys=("rewritten_summary",))


def test_jd_keyword_extraction_precision() -> None:
    jd = "Looking for a React and TypeScript developer going forward with JavaScript, AWS, and Docker."
    kws = resume_customizer.extract_jd_keywords(jd)
    assert "React" in kws
    assert "TypeScript" in kws
    assert "JavaScript" in kws
    assert "AWS" in kws
    assert "Docker" in kws
    assert "Go" not in kws
    assert "Java" not in kws


def test_resume_structure_and_style_preserving_customization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_docx = _create_styled_resume_docx(tmp_path / "jane_resume.docx")
    cfg = _make_settings(tmp_path)

    structure = resume_customizer.extract_resume_structure(src_docx)
    assert len(structure.summary_texts) == 1
    assert structure.experience_texts == ["Built React dashboards and REST API integrations."]
    assert len(structure.skills_texts) == 2

    def responder(url: str, _kwargs: Any) -> _FakeResp:
        payload = {
            "rewritten_summary": [
                "Senior Frontend Engineer with 5 years building React, TypeScript, and AWS applications."
            ],
            "rewritten_paragraphs": [
                "Architected responsive React and TypeScript dashboards integrated with AWS-backed REST APIs."
            ],
            "rewritten_skills": [
                "React, TypeScript, Redux, REST API",
                "AWS, Docker",
            ],
        }
        return _FakeResp(
            200,
            {"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
        )

    fake_ai = AIClient(cfg, session=_FakeSession(responder))  # type: ignore[arg-type]

    # Mock PDF compilation so unit test verifies lock-protected call without requiring interactive Word
    def fake_convert(docx_path: Path, pdf_path: Path, lock_timeout_seconds: float = 120.0) -> Path:
        pdf_path.write_bytes(b"%PDF-1.4 mock")
        return pdf_path

    monkeypatch.setattr(resume_customizer, "convert_docx_to_pdf", fake_convert)

    result = resume_customizer.customize_resume(
        source_resume_path=src_docx,
        job_description="Need React, TypeScript, AWS C2C developer.",
        candidate_profile={"name": "Jane Doe — US"},
        settings=cfg,
        candidate_role="React Developer",
        ai_client=fake_ai,
        convert_pdf=True,
    )

    assert result.ai_provider == "gemini"
    assert result.customized_docx_path.exists()
    assert result.customized_pdf_path is not None and result.customized_pdf_path.exists()
    assert "Jane_Doe_US_Resume_" in result.customized_pdf_path.name

    out_doc = Document(str(result.customized_docx_path))
    all_text = "\n".join(p.text for p in out_doc.paragraphs)
    # Employment header & education remain untouched
    assert "Acme FinTech | Senior React Developer | Jan 2021 - Present" in all_text
    assert "B.S. in Computer Science, University of Texas at Dallas" in all_text

    # Style preservation check on rewritten summary paragraph
    summary_para = next(p for p in out_doc.paragraphs if "Senior Frontend Engineer" in p.text)
    assert summary_para.runs[0].font.name == "Georgia"
    assert summary_para.runs[0].font.size == Pt(10.5)
    assert summary_para.runs[0].font.color.rgb == RGBColor(0x22, 0x33, 0x44)

    # Table italic style preserved
    assert out_doc.tables[0].cell(0, 1).paragraphs[0].runs[0].italic is True


def test_malformed_documents_raise_resume_parse_error(tmp_path: Path) -> None:
    bad_txt = tmp_path / "resume.txt"
    bad_txt.write_text("hello", encoding="utf-8")
    with pytest.raises(resume_customizer.ResumeParseError):
        resume_customizer.load_source_docx(bad_txt, tmp_path / "scratch")

    corrupt_pdf = tmp_path / "corrupt.pdf"
    corrupt_pdf.write_bytes(b"not a real pdf")
    with pytest.raises(resume_customizer.ResumeParseError):
        resume_customizer.load_source_docx(corrupt_pdf, tmp_path / "scratch")

    corrupt_docx = tmp_path / "corrupt.docx"
    corrupt_docx.write_bytes(b"not a zip archive")
    with pytest.raises(resume_customizer.ResumeParseError):
        resume_customizer.extract_resume_structure(corrupt_docx)
