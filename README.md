# C2C Recruitment & Outreach Automation System

A modular Python CLI application that automates US Corp-to-Corp (C2C) recruitment outreach on behalf of registered IT candidates: LinkedIn session management, US/C2C post discovery and strict filtering, AI-powered style-preserving resume customization, personalized Gmail outreach (TEST & LIVE modes), read-only IMAP reply detection, threaded follow-ups, and dark-themed HTML analytics reporting.

---

## Architecture & Modules

| File / Directory | Responsibility |
| --- | --- |
| `main.py` | Interactive Rich CLI (Options 1–12), input validation, and confirmation gates |
| `client_config.py` | Candidate profiles (`CLIENTS`), role mappings (`CANDIDATE_ROLES`), C2C/US/domain filters, and `JD_KEYWORDS` |
| `settings.py` | Environment configuration loader (`.env`) and runtime validation |
| `logger_util.py` | Rotating file logger (`scratch/app.log`) with automatic secret/API-key redaction |
| `db_manager.py` | Safe CSV persistence, schema validation/migration, and per-candidate deduplication (`recruiters.csv`, `email_sent_history.csv`) |
| `lock_util.py` | Thread- and process-safe file mutex (`word_com_lock`) for Windows Microsoft Word COM operations |
| `linkedin_login.py` | Visible Chromium manual authentication and `session.json` persistence/validation |
| `linkedin_scraper.py` | `JobOpportunityProvider` interface, `PlaywrightLinkedInProvider`, email extraction, and strict US/C2C/domain filtering |
| `ai_client.py` | Unified LLM client with ordered fallback: **Gemini** (primary) → **Groq** (fallback) → **OpenRouter** (secondary fallback) |
| `resume_customizer.py` | DOCX/PDF parsing, non-fabrication AI tailoring, style-preserving XML run-by-run rewrite, and Word COM PDF compilation |
| `customizers/` | Optional client-specific resume customizer hooks |
| `gmail_sender.py` | Dynamic JD keyword hooks, MIME composition, SMTP `587` STARTTLS / `465` SSL fallback, TEST & LIVE modes |
| `imap_reply_detector.py` | Read-only Gmail IMAP (`993` SSL) inbox scan updating `replied=1` |
| `followup_sender.py` | Threaded follow-ups (`In-Reply-To` / `References`, `Re:` subject) with AI value propositions |
| `analytics.py` | Aggregates outreach metrics and exports `analytics_report.html` |
| `pipeline.py` | Multi-candidate batch orchestrator (`Option 8`) |

---

## Requirements

- **Operating System:** Windows (required for Microsoft Word COM automation via `docx2pdf`)
- **Python:** 3.10+
- **External Application:** Microsoft Word installed and licensed (for `.docx` → `.pdf` compilation)

---

## Installation

1. Create and activate a virtual environment:
   ```powershell
   python -m venv .venv
   .venv\Scripts\activate
   ```
2. Install Python dependencies:
   ```powershell
   pip install -r requirements.txt
   ```
3. Install Playwright Chromium binaries:
   ```powershell
   playwright install chromium
   ```
4. Create your local `.env` from `.env.example`:
   ```powershell
   Copy-Item .env.example .env
   ```
   Fill in:
   - `GMAIL_EMAIL` and `GMAIL_APP_PASSWORD` (Google Account 2-Step Verification App Password)
   - At least one AI key: `GEMINI_API_KEY`, `GROQ_API_KEY`, or `OPENROUTER_API_KEY`
   - Optional `TEAM_LEAD_EMAIL`, `ADMIN_BCC_EMAIL`, `DAILY_EMAIL_LIMIT`, `FOLLOWUP_DAYS`
   - Optional human-pacing LinkedIn delays: `LINKEDIN_MIN_DELAY_SECONDS` (`1.2`), `LINKEDIN_MAX_DELAY_SECONDS` (`3.2`), `LINKEDIN_ROLE_COOLDOWN_SECONDS` (`6.0`)

---

## Usage

Launch the interactive CLI:

```powershell
python main.py
```

### Menu Options
1. **Manage Candidate Profiles** — Add, view, update, or delete candidates in `clients/candidates.json`.
2. **Setup/Test LinkedIn Session** — Opens visible Chromium for manual login/verification and saves `session.json`.
3. **Search LinkedIn Opportunities** — Searches US 48h C2C posts with human-paced delays until no more results load, filters out bench-marketing/non-US/mismatched roles, and saves pending contacts to `recruiters.csv`.
4. **View Extracted Recruiters** — Inspect scraped records filtered by status.
5. **Customize Candidate Resume** — Tailor a `.docx` or `.pdf` resume to a job description using AI without fabricating experience.
6. **Preview Outreach Emails (TEST Mode)** — Inspect recipients, subjects, bodies, and attachment filenames without sending emails. Outreach includes the LinkedIn post description and candidate contact signature; live email highlights matched JD keywords in HTML.
7. **Send Approved Emails (LIVE Mode)** — Displays pending recipients and requires typing `SEND` before dispatching via Gmail SMTP.
8. **Run Full Pipeline** — Automated multi-candidate batch run (supports `TEST` or `LIVE` mode with global daily limit).
9. **Send Follow-up Emails** — Sends threaded follow-ups (`In-Reply-To` / `References`) for unanswered outreach `>= FOLLOWUP_DAYS` old (requires typing `SEND`).
10. **Check Recruiter Replies** — Scans Gmail `INBOX` in read-only mode (`BODY.PEEK[HEADER]`) and marks `replied=1`.
11. **Generate Analytics Report** — Exports a dark-themed dashboard to `analytics_report.html`.
12. **Exit** — Quit the application.

---

## Testing

Run the full automated unit & integration test suite:

```powershell
.venv\Scripts\python.exe -m pytest -v
```

---

## Security & Compliance

- `.env`, `session.json`, `recruiters.csv`, `email_sent_history.csv`, `analytics_report.html`, `clients/*`, and `scratch/*` are excluded via `.gitignore`.
- Never commit API keys, Gmail App Passwords, session cookies, or candidate resumes.
- LinkedIn authentication is performed manually by the operator; the application never bypasses CAPTCHAs, MFA, or platform access controls.
