"""Interactive Rich CLI entry point for the C2C Recruitment & Outreach Automation System."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, IntPrompt, Prompt
from rich.table import Table

from analytics import generate_analytics_report
from client_config import (
    CANDIDATE_ROLES,
    CLIENTS,
    DEFAULT_EXCLUSION_KEYWORDS,
    delete_candidate,
    get_candidate,
    normalize_candidate_key,
    reload_candidates,
    resolve_resume_path,
    upsert_candidate,
)
from db_manager import init_databases, load_email_history, load_recruiters
from followup_sender import preview_followups, send_followups
from gmail_sender import preview_outreach, send_approved_outreach
from imap_reply_detector import check_replies
from linkedin_login import interactive_login, validate_session
from linkedin_scraper import (
    PlaywrightLinkedInProvider,
    ScraperAccessError,
    scrape_candidate_opportunities,
)
from logger_util import get_logger, setup_logging
from pipeline import run_full_pipeline
from resume_customizer import customize_resume
from settings import AppSettings

console = Console()
logger = get_logger("main")


def _print_banner(settings: AppSettings) -> None:
    ai_list = ", ".join(settings.configured_ai_providers()) or "None configured"
    gmail_ok = "Configured" if not settings.validate_gmail() else "Missing .env config"
    session_ok = "Present" if settings.session_file.exists() else "Not initialized"

    body = (
        "[bold cyan]C2C Recruitment & Outreach Automation System[/bold cyan]\n"
        f"[dim]Candidates:[/dim] {len(CLIENTS)}   "
        f"[dim]Gmail:[/dim] {gmail_ok}   "
        f"[dim]AI Providers:[/dim] {ai_list}   "
        f"[dim]LinkedIn Session:[/dim] {session_ok}"
    )
    console.print(Panel(body, border_style="cyan", expand=False))


def _print_menu() -> None:
    table = Table(title="Main Menu", show_header=True, header_style="bold magenta")
    table.add_column("Option", justify="right", style="cyan", no_wrap=True)
    table.add_column("Action", style="white")
    table.add_column("Module / Status", style="dim")

    items = [
        ("1", "Manage Candidate Profiles", "client_config.py"),
        ("2", "Setup/Test LinkedIn Session", "linkedin_login.py"),
        ("3", "Search LinkedIn Opportunities", "linkedin_scraper.py"),
        ("4", "View Extracted Recruiters", "db_manager.py"),
        ("5", "Customize Candidate Resume", "resume_customizer.py"),
        ("6", "Preview Outreach Emails", "gmail_sender.py (TEST Mode)"),
        ("7", "Send Approved Emails", "gmail_sender.py (LIVE Mode)"),
        ("8", "Run Full Pipeline", "pipeline.py (Batch Mode)"),
        ("9", "Send Follow-up Emails", "followup_sender.py"),
        ("10", "Check Recruiter Replies", "imap_reply_detector.py"),
        ("11", "Generate Analytics Report", "analytics.py"),
        ("12", "Exit", "Quit application"),
    ]
    for opt, label, mod in items:
        table.add_row(opt, label, mod)
    console.print(table)


def _display_candidates() -> None:
    reload_candidates()
    if not CLIENTS:
        console.print("[yellow]No candidates configured yet.[/yellow]")
        return

    table = Table(title="Registered Candidates", header_style="bold green")
    table.add_column("Key", style="cyan")
    table.add_column("Name", style="white")
    table.add_column("Primary Role", style="magenta")
    table.add_column("Location")
    table.add_column("Work Auth")
    table.add_column("Resume Status")

    for key, profile in CLIENTS.items():
        role_cfg = CANDIDATE_ROLES.get(key, {})
        resolved = resolve_resume_path(profile)
        resume_status = (
            f"[green]{resolved.name}[/green]"
            if resolved
            else f"[yellow]Missing ({', '.join(profile.get('resume_candidates', []))})[/yellow]"
        )
        table.add_row(
            key,
            profile.get("name", ""),
            role_cfg.get("primary_role", ""),
            profile.get("location", ""),
            profile.get("work_auth", ""),
            resume_status,
        )
    console.print(table)


def _prompt_csv_list(label: str, default_items: list[str] | None = None) -> list[str]:
    default_str = ", ".join(default_items or [])
    raw = Prompt.ask(label, default=default_str)
    return [item.strip() for item in raw.split(",") if item.strip()]


def handle_manage_candidates(_: AppSettings) -> None:
    """Interactive sub-menu for viewing, adding, editing, and deleting candidate profiles."""
    while True:
        _display_candidates()
        console.print(
            "\n[bold]Candidate Actions:[/bold] "
            "[cyan][A][/cyan]dd/Update  [cyan][V][/cyan]iew Details  "
            "[cyan][D][/cyan]elete  [cyan][B][/cyan]ack"
        )
        choice = Prompt.ask("Select action", default="B").strip().lower()

        if choice == "b":
            return

        if choice == "v":
            key = Prompt.ask("Enter candidate key to inspect").strip()
            found = get_candidate(key)
            if not found:
                console.print(f"[red]Candidate '{key}' not found.[/red]")
                continue
            profile, role_cfg = found
            detail = Table(title=f"Candidate: {key}", show_header=False)
            detail.add_column("Field", style="cyan")
            detail.add_column("Value")
            for k, v in profile.items():
                detail.add_row(k, ", ".join(v) if isinstance(v, list) else str(v))
            for k, v in role_cfg.items():
                detail.add_row(k, ", ".join(v) if isinstance(v, list) else str(v))
            console.print(detail)

        elif choice == "a":
            raw_key = Prompt.ask("Candidate key (e.g., john_smith)")
            key = normalize_candidate_key(raw_key)
            existing = get_candidate(key)
            prev_p = existing[0] if existing else {}
            prev_r = existing[1] if existing else {}

            profile = {
                "name": Prompt.ask("Full Name", default=prev_p.get("name", "")),
                "email": Prompt.ask("Email", default=prev_p.get("email", "")),
                "phone": Prompt.ask("Phone", default=prev_p.get("phone", "")),
                "linkedin": Prompt.ask("LinkedIn URL", default=prev_p.get("linkedin", "")),
                "location": Prompt.ask("Location (City, ST)", default=prev_p.get("location", "")),
                "relocation": Prompt.ask("Relocation (Yes/No)", default=prev_p.get("relocation", "Yes")),
                "work_auth": Prompt.ask("Work Authorization", default=prev_p.get("work_auth", "")),
                "availability": Prompt.ask("Availability", default=prev_p.get("availability", "Immediate")),
                "experience": Prompt.ask("Experience", default=prev_p.get("experience", "")),
                "resume_candidates": _prompt_csv_list(
                    "Resume file paths (comma-separated)",
                    prev_p.get("resume_candidates", [f"clients/{key}_resume.docx"]),
                ),
                "customizer": Prompt.ask(
                    "Custom parser hook name (optional)",
                    default=prev_p.get("customizer", ""),
                ),
            }
            primary_role = Prompt.ask("Primary Target Role", default=prev_r.get("primary_role", ""))
            search_roles = _prompt_csv_list(
                "Search roles (comma-separated)",
                prev_r.get("search_roles", [primary_role] if primary_role else []),
            )
            exclusions = _prompt_csv_list(
                "Exclusion keywords (comma-separated)",
                prev_r.get("exclusion_keywords", list(DEFAULT_EXCLUSION_KEYWORDS)),
            )
            role_cfg = {
                "primary_role": primary_role,
                "search_roles": search_roles,
                "exclusion_keywords": exclusions,
            }

            errors, warnings = upsert_candidate(key, profile, role_cfg)
            if errors:
                for err in errors:
                    console.print(f"[red]Error:[/red] {err}")
            else:
                console.print(f"[green]Saved candidate '{key}'.[/green]")
                for warn in warnings:
                    console.print(f"[yellow]Warning:[/yellow] {warn}")

        elif choice == "d":
            key = Prompt.ask("Enter candidate key to delete").strip()
            if key not in CLIENTS:
                console.print(f"[red]Candidate '{key}' not found.[/red]")
                continue
            if Confirm.ask(f"Permanently delete candidate '{key}'?", default=False):
                delete_candidate(key)
                console.print(f"[green]Deleted candidate '{key}'.[/green]")
        else:
            console.print("[yellow]Invalid selection.[/yellow]")


def handle_view_recruiters(settings: AppSettings) -> None:
    """Display extracted recruiter records from recruiters.csv with optional status filter."""
    df = load_recruiters(settings.recruiters_csv)
    if df.empty:
        console.print("[yellow]recruiters.csv is currently empty.[/yellow]")
        return

    status_filter = Prompt.ask(
        "Filter by status (all / pending / sent / failed / mismatched_role)",
        default="all",
    ).strip().lower()

    filtered = df if status_filter == "all" else df[
        df["email_sent_status"].str.strip().str.lower() == status_filter
    ]

    if filtered.empty:
        console.print(f"[yellow]No recruiter records with status '{status_filter}'.[/yellow]")
        return

    table = Table(title=f"Extracted Recruiters ({len(filtered)} records)", header_style="bold blue")
    table.add_column("Recruiter", max_width=22)
    table.add_column("Email", style="cyan", max_width=28)
    table.add_column("Role", max_width=22)
    table.add_column("Status")
    table.add_column("Timestamp", max_width=19)
    table.add_column("Post URL", max_width=35)

    for _, row in filtered.head(50).iterrows():
        status = row["email_sent_status"]
        color = {
            "pending": "yellow",
            "sent": "green",
            "failed": "red",
            "mismatched_role": "dim",
        }.get(status, "white")
        table.add_row(
            row["recruiter_name"] or "-",
            row["recruiter_email"],
            row["role"],
            f"[{color}]{status}[/{color}]",
            row["timestamp"],
            row["post_url"] or "-",
        )
    console.print(table)
    if len(filtered) > 50:
        console.print(f"[dim]Showing first 50 of {len(filtered)} rows.[/dim]")


def handle_linkedin_session(settings: AppSettings) -> None:
    """Option 2: Validate existing session.json or run visible browser manual login."""
    if settings.session_file.exists():
        console.print("[cyan]Checking existing LinkedIn session...[/cyan]")
        status = validate_session(settings.session_file, headless=True)
        if status.valid:
            console.print(f"[green]{status.reason}[/green]")
            if not Confirm.ask("Do you want to re-authenticate manually anyway?", default=False):
                return
        else:
            console.print(f"[yellow]{status.reason}[/yellow]")
            if not Confirm.ask("Launch visible Chromium window for manual login?", default=True):
                return
    else:
        console.print("[yellow]No session.json found. Launching visible Chromium for manual login.[/yellow]")

    console.print(
        "[dim]Complete LinkedIn login and any verification prompts in the browser window. "
        "The window will save session.json and close automatically once the feed loads.[/dim]"
    )
    login_status = interactive_login(settings.session_file)
    if login_status.valid:
        console.print(f"[green]{login_status.reason}[/green]")
    else:
        console.print(f"[red]{login_status.reason}[/red]")


def handle_search_linkedin(settings: AppSettings) -> None:
    """Option 3: Search LinkedIn C2C opportunities for selected or all candidates."""
    reload_candidates()
    if not CLIENTS:
        console.print("[yellow]No candidates configured. Add a candidate in Option 1 first.[/yellow]")
        return

    if not settings.session_file.exists():
        console.print("[red]LinkedIn session.json not found. Run Option 2 first.[/red]")
        return

    _display_candidates()
    selection = Prompt.ask(
        "Enter candidate key to search (or 'all' for every candidate)",
        default="all",
    ).strip()

    keys = list(CLIENTS.keys()) if selection.lower() == "all" else [selection]
    for key in keys:
        if key not in CLIENTS:
            console.print(f"[red]Unknown candidate key: '{key}'.[/red]")
            return

    headless = not Confirm.ask("Show browser window while searching?", default=False)
    max_posts = IntPrompt.ask(
        "Max posts to visit this session (recommended 15-25)",
        default=settings.linkedin_max_posts_per_run,
    )
    if max_posts > 25:
        console.print(
            "[yellow]Note: Visiting more than 25 posts per session increases LinkedIn rate-limit risk.[/yellow]"
        )

    provider = PlaywrightLinkedInProvider(
        session_path=settings.session_file,
        headless=headless,
        max_posts_per_session=max(max_posts, 1),
        min_delay_seconds=settings.linkedin_min_delay_seconds,
        max_delay_seconds=settings.linkedin_max_delay_seconds,
        role_cooldown_seconds=settings.linkedin_role_cooldown_seconds,
    )

    summary_table = Table(title="LinkedIn Search Summary", header_style="bold cyan")
    summary_table.add_column("Candidate")
    summary_table.add_column("Role")
    summary_table.add_column("Cards", justify="right")
    summary_table.add_column("Emails", justify="right")
    summary_table.add_column("Accepted", justify="right")
    summary_table.add_column("Inserted", justify="right", style="green")
    summary_table.add_column("Dup Skipped", justify="right")
    summary_table.add_column("Filtered", justify="right", style="yellow")

    remaining_roles = sum(
        len([r for r in CANDIDATE_ROLES.get(k, {}).get("search_roles", []) if r.strip()])
        for k in keys
    )

    with provider:
        for key in keys:
            role_cfg = CANDIDATE_ROLES.get(key, {})
            search_roles = [r for r in role_cfg.get("search_roles", []) if r.strip()]
            exclusions = role_cfg.get("exclusion_keywords", DEFAULT_EXCLUSION_KEYWORDS)
            if not search_roles:
                console.print(f"[yellow]Skipping '{key}': no search_roles configured.[/yellow]")
                continue

            if provider.remaining_post_budget() <= 0:
                console.print(
                    f"[yellow]Reached session post cap ({provider.max_posts_per_session}); "
                    f"skipping remaining candidates.[/yellow]"
                )
                break

            try:
                results = scrape_candidate_opportunities(
                    provider=provider,
                    search_roles=search_roles,
                    exclusion_keywords=exclusions,
                    recruiters_path=settings.recruiters_csv,
                    remaining_session_roles=remaining_roles,
                )
            except ScraperAccessError as exc:
                console.print(f"[red]Access/session error:[/red] {exc}")
                return
            finally:
                remaining_roles = max(remaining_roles - len(search_roles), 0)

            for res in results:
                filtered_total = (
                    res.filtered_non_usa
                    + res.filtered_bench
                    + res.filtered_domain_mismatch
                    + res.filtered_irrelevant
                    + res.filtered_too_old
                )
                summary_table.add_row(
                    CLIENTS[key].get("name", key),
                    res.role,
                    str(res.cards_scanned),
                    str(res.emails_extracted),
                    str(res.accepted_count),
                    str(res.inserted_count),
                    str(res.duplicates_skipped),
                    str(filtered_total),
                )
                for warn in res.warnings:
                    console.print(f"[yellow]Warning ({res.role}):[/yellow] {warn}")
                if res.blocked_reason:
                    console.print(f"[red]Error ({res.role}):[/red] {res.blocked_reason}")

    console.print(summary_table)


def handle_customize_resume(settings: AppSettings) -> None:
    """Option 5: Customize a candidate's resume against a job description using AI."""
    reload_candidates()
    if not CLIENTS:
        console.print("[yellow]No candidates configured. Add a candidate in Option 1 first.[/yellow]")
        return

    if not settings.configured_ai_providers():
        console.print(
            "[red]No AI API keys configured.[/red] Set GEMINI_API_KEY, GROQ_API_KEY, or "
            "OPENROUTER_API_KEY in .env."
        )
        return

    _display_candidates()
    key = Prompt.ask("Enter candidate key to customize").strip()
    found = get_candidate(key)
    if not found:
        console.print(f"[red]Candidate '{key}' not found.[/red]")
        return

    profile, role_cfg = found
    resume_path = resolve_resume_path(profile)
    if resume_path is None:
        console.print(
            f"[red]No existing resume file found for '{key}' ({profile.get('resume_candidates', [])}).[/red]"
        )
        return

    jd_text = ""
    pending_df = load_recruiters(settings.recruiters_csv)
    if not pending_df.empty and Confirm.ask("Pick a job description from recruiters.csv?", default=True):
        preview_df = pending_df.head(15)
        jd_table = Table(title="Recent Scraped Job Descriptions", header_style="bold cyan")
        jd_table.add_column("#", justify="right")
        jd_table.add_column("Recruiter Email")
        jd_table.add_column("Role")
        jd_table.add_column("Excerpt", max_width=50)
        for idx, row in preview_df.iterrows():
            excerpt = " ".join(str(row["job_description"]).split())[:80]
            jd_table.add_row(str(idx), row["recruiter_email"], row["role"], excerpt)
        console.print(jd_table)
        row_idx = IntPrompt.ask("Select row #", default=0)
        if 0 <= row_idx < len(preview_df):
            jd_text = str(preview_df.iloc[row_idx]["job_description"])

    if not jd_text.strip():
        jd_text = Prompt.ask("Paste or enter target Job Description").strip()
    if not jd_text:
        console.print("[yellow]Job description cannot be empty.[/yellow]")
        return

    convert_pdf = Confirm.ask("Compile customized DOCX to PDF via Microsoft Word COM?", default=True)
    with console.status("[cyan]Tailoring resume via AI...[/cyan]"):
        result = customize_resume(
            source_resume_path=resume_path,
            job_description=jd_text,
            candidate_profile=profile,
            settings=settings,
            candidate_role=role_cfg.get("primary_role", ""),
            convert_pdf=convert_pdf,
        )

    console.print(
        Panel(
            f"[green]Resume customized successfully[/green]\n"
            f"[dim]AI Provider:[/dim] {result.ai_provider} ({result.ai_model})\n"
            f"[dim]Matched JD Keywords:[/dim] {', '.join(result.matched_jd_keywords) or 'None'}\n"
            f"[dim]DOCX Output:[/dim] {result.customized_docx_path}\n"
            f"[dim]PDF Output:[/dim] {result.customized_pdf_path or 'Skipped'}",
            border_style="green",
        )
    )


def _select_candidate_keys() -> list[str]:
    reload_candidates()
    if not CLIENTS:
        console.print("[yellow]No candidates configured. Add a candidate in Option 1 first.[/yellow]")
        return []
    _display_candidates()
    selection = Prompt.ask(
        "Select candidate key (or 'all' for every candidate)",
        default="all",
    ).strip()
    keys = list(CLIENTS.keys()) if selection.lower() == "all" else [selection]
    valid_keys = [k for k in keys if k in CLIENTS]
    for k in keys:
        if k not in CLIENTS:
            console.print(f"[red]Unknown candidate key: '{k}'.[/red]")
            return []
    return valid_keys


def handle_preview_outreach(settings: AppSettings) -> None:
    """Option 6 (TEST MODE): Preview personalized outreach emails without sending."""
    keys = _select_candidate_keys()
    if not keys:
        return

    limit = IntPrompt.ask(
        "Max previews per candidate",
        default=settings.daily_email_limit,
    )
    for key in keys:
        found = get_candidate(key)
        if not found:
            continue
        profile, role_cfg = found
        summary = preview_outreach(
            candidate_key=key,
            candidate_profile=profile,
            target_roles=role_cfg.get("search_roles", []),
            settings=settings,
            limit=limit,
        )
        console.print(
            f"\n[bold cyan]TEST MODE Preview — {summary.candidate_name}[/bold cyan] "
            f"(Eligible: {summary.eligible_count}, Previewed: {len(summary.previews)}, "
            f"Skipped by limit: {summary.skipped_limit_count})"
        )
        if not summary.previews:
            console.print("[yellow]No pending uncontacted recruiters found.[/yellow]")
            continue

        for idx, p in enumerate(summary.previews, start=1):
            console.print(
                Panel(
                    f"[bold]To:[/bold] {p.to_addr}\n"
                    f"[bold]Cc:[/bold] {', '.join(p.cc_addrs) or '-'}\n"
                    f"[bold]Bcc:[/bold] {', '.join(p.bcc_addrs) or '-'}\n"
                    f"[bold]Subject:[/bold] {p.subject}\n"
                    f"[bold]Attachment:[/bold] {p.attachment_filename}\n"
                    f"[bold]Keywords:[/bold] {', '.join(p.matched_keywords) or 'None'}\n\n"
                    f"{p.body}",
                    title=f"Preview #{idx} ({p.role})",
                    border_style="blue",
                )
            )


def handle_send_outreach(settings: AppSettings) -> None:
    """Option 7 (LIVE MODE): Preview recipients and require typing 'SEND' before dispatch."""
    gmail_errors = settings.validate_gmail()
    if gmail_errors:
        for err in gmail_errors:
            console.print(f"[red]Config Error:[/red] {err}")
        return

    keys = _select_candidate_keys()
    if not keys:
        return

    limit = IntPrompt.ask(
        "Max emails to send for this run",
        default=settings.daily_email_limit,
    )
    customize_ai = Confirm.ask(
        "Customize resume per job description using AI before attaching?",
        default=bool(settings.configured_ai_providers()),
    )

    all_previews = []
    for key in keys:
        found = get_candidate(key)
        if not found:
            continue
        profile, role_cfg = found
        preview_summary = preview_outreach(
            candidate_key=key,
            candidate_profile=profile,
            target_roles=role_cfg.get("search_roles", []),
            settings=settings,
            limit=limit,
        )
        all_previews.extend(preview_summary.previews)

    if not all_previews:
        console.print("[yellow]No eligible pending recruiters to email.[/yellow]")
        return

    table = Table(title=f"Pending Live Outreach ({len(all_previews)} emails)", header_style="bold red")
    table.add_column("Candidate")
    table.add_column("Recruiter Email", style="cyan")
    table.add_column("Role")
    table.add_column("Subject", max_width=45)
    for p in all_previews:
        table.add_row(p.candidate_name, p.to_addr, p.role, p.subject)
    console.print(table)

    confirmation = Prompt.ask(
        'Type [bold red]SEND[/bold red] to authorize live email dispatch (anything else cancels)'
    ).strip()
    if confirmation != "SEND":
        console.print("[yellow]Live outreach cancelled by operator.[/yellow]")
        return

    for key in keys:
        found = get_candidate(key)
        if not found:
            continue
        profile, role_cfg = found
        summary = send_approved_outreach(
            candidate_key=key,
            candidate_profile=profile,
            target_roles=role_cfg.get("search_roles", []),
            settings=settings,
            operator_approved=True,
            limit=limit,
            customize_with_ai=customize_ai,
        )
        console.print(
            f"[green]{summary.candidate_name}:[/green] Sent={summary.sent_count}, "
            f"Failed={summary.failed_count}, Skipped(limit)={summary.skipped_limit_count}"
        )
        for err in summary.errors:
            console.print(f"[red]Dispatch Error:[/red] {err}")


def handle_check_replies(settings: AppSettings) -> None:
    """Option 10: Scan Gmail INBOX in read-only mode to detect recruiter replies."""
    gmail_errors = settings.validate_gmail()
    if gmail_errors:
        for err in gmail_errors:
            console.print(f"[red]Config Error:[/red] {err}")
        return

    with console.status("[cyan]Scanning Gmail INBOX (read-only) for replies...[/cyan]"):
        summary = check_replies(settings)

    console.print(
        Panel(
            f"[green]IMAP Reply Sync Complete[/green]\n"
            f"[dim]Search Window:[/dim] SINCE {summary.since_date}\n"
            f"[dim]Messages Scanned:[/dim] {summary.messages_scanned}\n"
            f"[dim]Unique Senders Found:[/dim] {summary.unique_senders_found}\n"
            f"[dim]Matched Recruiters:[/dim] {', '.join(summary.matched_emails) or 'None'}\n"
            f"[dim]Database Rows Updated (replied=1):[/dim] {summary.records_updated}",
            border_style="green",
        )
    )


def handle_send_followups(settings: AppSettings) -> None:
    """Option 9: Preview and optionally send threaded follow-ups after confirmation."""
    days = IntPrompt.ask("Follow-up eligibility age (days)", default=settings.followup_days)
    preview_res = preview_followups(settings, followup_days=days)
    if preview_res.eligible_count == 0:
        console.print(f"[yellow]No unanswered outreach emails >= {days} day(s) old.[/yellow]")
        return

    table = Table(title=f"Follow-Up Eligible ({preview_res.eligible_count})", header_style="bold cyan")
    table.add_column("Candidate")
    table.add_column("Recruiter Email", style="cyan")
    table.add_column("Role")
    table.add_column("Subject", max_width=40)
    table.add_column("Sent At")
    for p in preview_res.previews:
        table.add_row(p.candidate_name, p.recruiter_email, p.role, p.subject, p.original_timestamp)
    console.print(table)

    if Confirm.ask("Show full follow-up message previews?", default=False):
        for idx, p in enumerate(preview_res.previews, start=1):
            console.print(
                Panel(
                    f"[bold]To:[/bold] {p.recruiter_email}\n"
                    f"[bold]Subject:[/bold] {p.subject}\n"
                    f"[bold]In-Reply-To:[/bold] {p.in_reply_to}\n"
                    f"[bold]Attachment:[/bold] {p.attachment_filename}\n\n"
                    f"{p.body}",
                    title=f"Follow-up Preview #{idx}",
                    border_style="blue",
                )
            )

    gmail_errors = settings.validate_gmail()
    if gmail_errors:
        for err in gmail_errors:
            console.print(f"[yellow]Live Send Unavailable:[/yellow] {err}")
        return

    confirmation = Prompt.ask(
        'Type [bold red]SEND[/bold red] to dispatch threaded follow-ups (anything else cancels)'
    ).strip()
    if confirmation != "SEND":
        console.print("[yellow]Follow-up dispatch cancelled.[/yellow]")
        return

    live_res = send_followups(settings, operator_approved=True, followup_days=days)
    console.print(
        f"[green]Follow-up Dispatch Complete:[/green] Sent={live_res.sent_count}, "
        f"Failed={live_res.failed_count}"
    )
    for err in live_res.errors:
        console.print(f"[red]Follow-up Error:[/red] {err}")


def handle_run_full_pipeline(settings: AppSettings) -> None:
    """Option 8: Run Full Pipeline for all registered candidates (TEST or LIVE)."""
    mode = Prompt.ask("Select sending mode (TEST / LIVE)", default="TEST").strip().upper()
    if mode not in {"TEST", "LIVE"}:
        console.print("[red]Invalid mode. Choose TEST or LIVE.[/red]")
        return

    global_limit = IntPrompt.ask(
        "Global daily email limit",
        default=settings.daily_email_limit,
    )
    run_scraper = Confirm.ask("Run LinkedIn scraper for all candidates first?", default=True)
    customize_ai = False
    operator_approved = False

    if mode == "LIVE":
        gmail_errors = settings.validate_gmail()
        if gmail_errors:
            for err in gmail_errors:
                console.print(f"[red]Config Error:[/red] {err}")
            return
        customize_ai = Confirm.ask(
            "Customize resume per job description using AI before attaching?",
            default=bool(settings.configured_ai_providers()),
        )
        confirmation = Prompt.ask(
            'Type [bold red]SEND[/bold red] to authorize LIVE batch pipeline (anything else cancels)'
        ).strip()
        if confirmation != "SEND":
            console.print("[yellow]Full pipeline LIVE dispatch cancelled.[/yellow]")
            return
        operator_approved = True

    result = run_full_pipeline(
        settings=settings,
        mode=mode,
        global_daily_limit=global_limit,
        run_scraper=run_scraper,
        customize_with_ai=customize_ai,
        operator_approved=operator_approved,
    )

    if result.session_error:
        console.print(f"[red]LinkedIn Session Error:[/red] {result.session_error}")
        return

    table = Table(title=f"Full Pipeline Summary ({result.mode} Mode)", header_style="bold cyan")
    table.add_column("Candidate")
    table.add_column("Scraped", justify="right")
    table.add_column("Eligible", justify="right")
    table.add_column("Previewed" if result.mode == "TEST" else "Sent", justify="right", style="green")
    table.add_column("Failed", justify="right", style="red")
    table.add_column("Notes", max_width=40)

    for c in result.candidate_results:
        notes = c.skipped_reason or ("; ".join(c.errors[:2]) if c.errors else "OK")
        table.add_row(
            c.candidate_name,
            str(c.scraped_inserted),
            str(c.eligible_pending),
            str(c.emails_previewed if result.mode == "TEST" else c.emails_sent),
            str(c.emails_failed),
            notes,
        )
    console.print(table)


def handle_generate_analytics(settings: AppSettings) -> None:
    """Option 11: Compute outreach statistics and export analytics_report.html."""
    metrics, report_path = generate_analytics_report(settings)
    console.print(
        Panel(
            f"[green]Analytics Report Generated[/green]\n"
            f"[dim]Output File:[/dim] {report_path}\n"
            f"[dim]Recruiters Discovered:[/dim] {metrics.total_recruiters_discovered} "
            f"(Relevant Posts: {metrics.total_relevant_posts})\n"
            f"[dim]Emails Sent:[/dim] {metrics.total_emails_sent}   "
            f"[dim]Pending:[/dim] {metrics.pending_emails}   "
            f"[dim]Failed:[/dim] {metrics.failed_emails}\n"
            f"[dim]Replies:[/dim] {metrics.recruiter_replies} ({metrics.reply_rate_pct:.1f}%)   "
            f"[dim]Follow-Ups Sent:[/dim] {metrics.total_followups_sent}",
            border_style="green",
        )
    )


def main() -> int:
    """Application CLI loop."""
    settings = AppSettings.from_env()
    setup_logging(level=settings.log_level)
    init_databases(settings.recruiters_csv, settings.email_history_csv)
    load_email_history(settings.email_history_csv)

    handlers: dict[int, Callable[[AppSettings], None]] = {
        1: handle_manage_candidates,
        2: handle_linkedin_session,
        3: handle_search_linkedin,
        4: handle_view_recruiters,
        5: handle_customize_resume,
        6: handle_preview_outreach,
        7: handle_send_outreach,
        8: handle_run_full_pipeline,
        9: handle_send_followups,
        10: handle_check_replies,
        11: handle_generate_analytics,
    }

    while True:
        _print_banner(settings)
        _print_menu()
        try:
            choice = IntPrompt.ask("Select option (1-12)")
        except (KeyboardInterrupt, EOFError):
            console.print("\n[cyan]Exiting application.[/cyan]")
            return 0

        if choice == 12:
            console.print("[cyan]Goodbye.[/cyan]")
            return 0

        handler = handlers.get(choice)
        if not handler:
            console.print("[red]Invalid option. Please choose a number between 1 and 12.[/red]")
            continue

        try:
            handler(settings)
        except Exception as exc:
            logger.exception("Unhandled error in menu option %s", choice)
            console.print(f"[red]Operation failed:[/red] {exc}")


if __name__ == "__main__":
    sys.exit(main())
