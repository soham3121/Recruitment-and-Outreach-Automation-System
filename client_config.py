"""Candidate profiles, target role mappings, C2C filters, and keyword definitions."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from logger_util import get_logger

logger = get_logger("client_config")

BASE_DIR = Path(__file__).resolve().parent
CANDIDATES_JSON_PATH = BASE_DIR / "clients" / "candidates.json"

_EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")

# Default search query exclusions matching the PDF specification
DEFAULT_EXCLUSION_KEYWORDS: list[str] = [
    "hotlist",
    "fulltime",
    "available consultants",
    "Bench",
]

# Non-USA locations to reject during post filtering
NON_USA_INDICATORS: tuple[str, ...] = (
    "india",
    "pune",
    "noida",
    "bangalore",
    "bengaluru",
    "hyderabad",
    "chennai",
    "mumbai",
    "delhi",
    "gurgaon",
    "gurugram",
    "kolkata",
    "ahmedabad",
    "canada",
    "toronto",
    "vancouver",
    "montreal",
    "ottawa",
    "calgary",
    "uk",
    "united kingdom",
    "london",
    "manchester",
    "germany",
    "berlin",
    "australia",
    "sydney",
    "melbourne",
    "singapore",
    "dubai",
    "uae",
    "philippines",
    "mexico",
    "europe",
    "apac",
    "emea",
)

# Explicit US indicators, states, and major tech hubs
US_LOCATION_TERMS: tuple[str, ...] = (
    "usa",
    "u.s.a",
    "u.s.",
    "united states",
    "us only",
    "remote us",
    "us remote",
    "est",
    "cst",
    "mst",
    "pst",
    "w2",
    "c2c",
    "corp to corp",
    "corp-to-corp",
    "1099",
    "usc",
    "gc",
    "h1b",
    "opt",
    "ead",
    "new york",
    "nyc",
    "dallas",
    "austin",
    "houston",
    "san francisco",
    "san jose",
    "seattle",
    "chicago",
    "atlanta",
    "boston",
    "charlotte",
    "phoenix",
    "denver",
    "raleigh",
    "miami",
    "tampa",
    "orlando",
    "irving",
    "plano",
    "reston",
    "herndon",
    "jersey city",
    "iselin",
    "edison",
    "minneapolis",
    "columbus",
    "detroit",
    "los angeles",
    "san diego",
    "sacramento",
)

US_STATE_CODES: tuple[str, ...] = (
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
    "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
    "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
    "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
    "DC",
)

# Bench marketing & non-hiring spam phrases
BENCH_EXCLUSION_PHRASES: tuple[str, ...] = (
    "on my bench",
    "on our bench",
    "bench sales",
    "bench recruiter",
    "bench consultant",
    "candidate available",
    "consultants available",
    "available consultants",
    "available on bench",
    "hotlist",
    "hot list",
    "marketing my consultant",
    "marketing our consultant",
    "looking for c2c requirements for my",
    "share your direct client requirements for my consultant",
)

# Common domain keywords used to detect job-domain mismatches against candidate roles
DOMAIN_MISMATCH_KEYWORDS: dict[str, tuple[str, ...]] = {
    "qa": ("qa engineer", "quality assurance", "sdet", "qa tester", "manual testing", "selenium qa"),
    "devops": ("devops", "site reliability", "sre", "platform engineer", "kubernetes admin"),
    "salesforce": ("salesforce", "sfdc", "apex developer", "salesforce admin"),
    "sap": ("sap ", "sap abap", "sap fico", "sap hana", "sap basis", "s/4hana"),
    "servicenow": ("servicenow", "snow developer"),
    "workday": ("workday",),
    "oracle_erp": ("oracle fusion", "oracle ebs", "peoplesoft"),
    "mainframe": ("mainframe", "cobol", "jcl", "cics"),
    "networking": ("network engineer", "cisco", "ccna", "ccnp", "firewall engineer"),
    "cybersecurity": ("cybersecurity", "soc analyst", "penetration tester", "iam engineer"),
    "dotnet": (".net developer", "c# developer", "asp.net"),
    "java": ("java developer", "java full stack", "j2ee", "spring boot developer"),
    "python": ("python developer", "django developer", "fastapi developer"),
    "frontend": ("react developer", "angular developer", "frontend engineer", "ui developer"),
    "data": ("data scientist", "machine learning", "ml engineer", "data engineer", "etl developer"),
}

# Technology & domain keywords used for dynamic email hooking, JD matching, and strict skill filtering
JD_KEYWORDS: tuple[str, ...] = (
    "Java", "Spring Boot", "Microservices", "REST API", "GraphQL",
    "Python", "Django", "FastAPI", "Flask", "Pandas", "NumPy", "Scikit-learn",
    "React", "TypeScript", "JavaScript", "Angular", "Next.js", "Node.js", "React Native",
    "HTML5", "CSS3", "Tailwind CSS", "Redux", "Palantir Foundry", "Palantir AIP",
    "AWS", "Azure", "GCP", "EC2", "S3", "Lambda", "EKS", "AKS",
    "Docker", "Kubernetes", "Terraform", "Ansible", "Jenkins", "GitHub Actions", "CI/CD",
    "PostgreSQL", "MySQL", "Oracle", "PL/SQL", "SQL Server", "MongoDB", "Redis", "Cassandra", "DynamoDB",
    "Kafka", "RabbitMQ", "Spark", "PySpark", "Airflow", "Snowflake", "Databricks", "dbt",
    "Microsoft Fabric", "OneLake", "Informatica", "Talend", "Power BI", "Tableau", "ETL", "ELT",
    "TensorFlow", "PyTorch", "NLP", "Deep Learning", "Machine Learning", "LLM", "LangChain", "LangGraph", "RAG", "GenAI",
    "SIEM", "Splunk", "QRadar", "Microsoft Sentinel", "SOAR", "CrowdStrike", "IAM", "Okta",
    "DevSecOps", "Incident Response", "Threat Hunting", "Vulnerability Management", "Nessus", "Qualys",
    "Palo Alto", "NIST", "ISO 27001", "SOC",
    "Salesforce", "Apex", "ServiceNow", "Workday", "SAP", "SAP ABAP", "SAP FICO", "SAP HANA",
    "Hibernate", "JPA", "Maven", "Gradle", "JUnit", "Mockito",
    "Golang", "C#", ".NET Core", "ASP.NET", "SQL", "NoSQL", "Linux", "Git", "Agile", "Scrum",
)

_SKILL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (
        kw,
        re.compile(
            rf"(?<![A-Za-z0-9_]){re.escape(kw)}(?![A-Za-z0-9_])",
            0 if kw == "Go" else re.IGNORECASE,
        ),
    )
    for kw in JD_KEYWORDS
)

_RESUME_TEXT_CACHE: dict[tuple[str, float], str] = {}

# Default sample candidate configuration (matches PDF Section 8.1)
DEFAULT_CANDIDATE_ROLES: dict[str, dict[str, Any]] = {
    "jane_doe": {
        "primary_role": "React Developer",
        "search_roles": ["React Developer", "Frontend Engineer", "UI Developer"],
        "exclusion_keywords": ["hotlist", "fulltime", "available consultants", "Bench"],
    }
}

DEFAULT_CLIENTS: dict[str, dict[str, Any]] = {
    "jane_doe": {
        "name": "Jane Doe",
        "email": "janedoe@example.com",
        "phone": "555-019-2834",
        "linkedin": "https://www.linkedin.com/in/janedoe",
        "location": "Dallas, TX",
        "relocation": "Yes",
        "work_auth": "H1B",
        "availability": "Immediate",
        "experience": "5+ Years",
        "resume_candidates": ["clients/jane_doe_resume.docx"],
        "customizer": "",
    }
}

CANDIDATE_ROLES: dict[str, dict[str, Any]] = {}
CLIENTS: dict[str, dict[str, Any]] = {}


def _clone_defaults() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    roles = json.loads(json.dumps(DEFAULT_CANDIDATE_ROLES))
    clients = json.loads(json.dumps(DEFAULT_CLIENTS))
    return roles, clients


def reload_candidates(config_path: Path | None = None) -> None:
    """Load CANDIDATE_ROLES and CLIENTS from JSON store or fall back to defaults."""
    target = config_path or CANDIDATES_JSON_PATH
    CANDIDATE_ROLES.clear()
    CLIENTS.clear()

    if target.exists():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            roles = raw.get("candidate_roles", {})
            clients = raw.get("clients", {})
            if isinstance(roles, dict) and isinstance(clients, dict):
                CANDIDATE_ROLES.update(roles)
                CLIENTS.update(clients)
                return
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to read %s (%s); using default templates.", target, exc)

    default_roles, default_clients = _clone_defaults()
    CANDIDATE_ROLES.update(default_roles)
    CLIENTS.update(default_clients)


def save_candidates(config_path: Path | None = None) -> Path:
    """Persist current CANDIDATE_ROLES and CLIENTS to clients/candidates.json."""
    target = config_path or CANDIDATES_JSON_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "candidate_roles": CANDIDATE_ROLES,
        "clients": CLIENTS,
    }
    tmp_path = target.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp_path.replace(target)
    return target


def normalize_candidate_key(raw_key: str) -> str:
    """Normalize a candidate identifier into a lowercase snake_case key."""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", raw_key.strip().lower()).strip("_")
    return cleaned


def validate_candidate_profile(
    candidate_key: str,
    profile: dict[str, Any],
    role_config: dict[str, Any],
    base_dir: Path | None = None,
) -> tuple[list[str], list[str]]:
    """Validate a candidate profile and return (errors, warnings)."""
    errors: list[str] = []
    warnings: list[str] = []
    root = base_dir or BASE_DIR

    if not candidate_key or not re.match(r"^[a-z0-9_]+$", candidate_key):
        errors.append("Candidate key must be non-empty alphanumeric/underscore lowercase.")

    required_text_fields = (
        "name",
        "email",
        "phone",
        "linkedin",
        "location",
        "relocation",
        "work_auth",
        "availability",
        "experience",
    )
    for field in required_text_fields:
        if not str(profile.get(field, "")).strip():
            errors.append(f"Missing required profile field: '{field}'.")

    email = str(profile.get("email", "")).strip()
    if email and not _EMAIL_RE.match(email):
        errors.append(f"Invalid candidate email format: '{email}'.")

    resumes = profile.get("resume_candidates", [])
    if not isinstance(resumes, list) or not [r for r in resumes if str(r).strip()]:
        errors.append("At least one resume path must be listed in 'resume_candidates'.")
    else:
        for rel_or_abs in resumes:
            candidate_path = Path(str(rel_or_abs))
            resolved = candidate_path if candidate_path.is_absolute() else (root / candidate_path)
            if not resolved.exists():
                warnings.append(f"Resume file not found on disk yet: {rel_or_abs}")

    if not str(role_config.get("primary_role", "")).strip():
        errors.append("Missing required role field: 'primary_role'.")

    search_roles = role_config.get("search_roles", [])
    if not isinstance(search_roles, list) or not [r for r in search_roles if str(r).strip()]:
        errors.append("At least one target role must be specified in 'search_roles'.")

    return errors, warnings


def get_candidate(candidate_key: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Return (profile, role_config) for a candidate key, or None if missing."""
    if candidate_key not in CLIENTS:
        return None
    profile = CLIENTS[candidate_key]
    role_config = CANDIDATE_ROLES.get(
        candidate_key,
        {
            "primary_role": "",
            "search_roles": [],
            "exclusion_keywords": list(DEFAULT_EXCLUSION_KEYWORDS),
        },
    )
    return profile, role_config


def upsert_candidate(
    candidate_key: str,
    profile: dict[str, Any],
    role_config: dict[str, Any],
    config_path: Path | None = None,
) -> tuple[list[str], list[str]]:
    """Validate and save a candidate profile + role config."""
    key = normalize_candidate_key(candidate_key)
    errors, warnings = validate_candidate_profile(key, profile, role_config)
    if errors:
        return errors, warnings

    CLIENTS[key] = {
        "name": str(profile["name"]).strip(),
        "email": str(profile["email"]).strip(),
        "phone": str(profile["phone"]).strip(),
        "linkedin": str(profile["linkedin"]).strip(),
        "location": str(profile["location"]).strip(),
        "relocation": str(profile["relocation"]).strip(),
        "work_auth": str(profile["work_auth"]).strip(),
        "availability": str(profile["availability"]).strip(),
        "experience": str(profile["experience"]).strip(),
        "resume_candidates": [str(p).strip() for p in profile["resume_candidates"] if str(p).strip()],
        "customizer": str(profile.get("customizer", "")).strip(),
    }
    exclusions = role_config.get("exclusion_keywords") or list(DEFAULT_EXCLUSION_KEYWORDS)
    role_entry: dict[str, Any] = {
        "primary_role": str(role_config["primary_role"]).strip(),
        "search_roles": [str(r).strip() for r in role_config["search_roles"] if str(r).strip()],
        "exclusion_keywords": [str(k).strip() for k in exclusions if str(k).strip()],
    }
    if isinstance(role_config.get("skills"), list):
        role_entry["skills"] = [str(s).strip() for s in role_config["skills"] if str(s).strip()]
    CANDIDATE_ROLES[key] = role_entry
    save_candidates(config_path)
    return [], warnings


def delete_candidate(candidate_key: str, config_path: Path | None = None) -> bool:
    """Delete a candidate profile and its role mapping if present."""
    existed = candidate_key in CLIENTS or candidate_key in CANDIDATE_ROLES
    CLIENTS.pop(candidate_key, None)
    CANDIDATE_ROLES.pop(candidate_key, None)
    if existed:
        save_candidates(config_path)
    return existed


def resolve_resume_path(profile: dict[str, Any], base_dir: Path | None = None) -> Path | None:
    """Return the first existing resume file path for a candidate profile."""
    root = base_dir or BASE_DIR
    for item in profile.get("resume_candidates", []):
        p = Path(str(item))
        resolved = p if p.is_absolute() else (root / p)
        if resolved.exists() and resolved.is_file():
            return resolved
    return None


def extract_skills_from_text(text: str) -> set[str]:
    """Extract normalized skill names from text using boundary-aware matching."""
    if not text or not text.strip():
        return set()
    return {kw for kw, pattern in _SKILL_PATTERNS if pattern.search(text)}


def _read_resume_plain_text(resume_path: Path) -> str:
    """Extract plain text from a candidate's .docx or .pdf resume (mtime-cached)."""
    try:
        mtime = resume_path.stat().st_mtime
    except OSError:
        return ""

    cache_key = (str(resume_path.resolve()), mtime)
    if cache_key in _RESUME_TEXT_CACHE:
        return _RESUME_TEXT_CACHE[cache_key]

    text = ""
    suffix = resume_path.suffix.lower()
    try:
        if suffix == ".docx":
            from docx import Document

            doc = Document(str(resume_path))
            parts: list[str] = [p.text for p in doc.paragraphs if p.text.strip()]
            for table in doc.tables:
                for row in table.rows:
                    for cell in row.cells:
                        if cell.text.strip():
                            parts.append(cell.text)
            text = "\n".join(parts)
        elif suffix == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(str(resume_path))
            text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception as exc:
        logger.warning("Could not extract skills from resume %s: %s", resume_path.name, exc)
        text = ""

    _RESUME_TEXT_CACHE[cache_key] = text
    return text


def get_candidate_skills(
    profile: dict[str, Any],
    role_config: dict[str, Any] | None = None,
    base_dir: Path | None = None,
) -> set[str]:
    """Collect a candidate's skill set from explicit config, target roles, and resume text."""
    skills: set[str] = set()

    for source in (profile.get("skills"), (role_config or {}).get("skills")):
        if isinstance(source, (list, tuple, set)):
            for item in source:
                cleaned = str(item).strip()
                if cleaned:
                    matched = extract_skills_from_text(cleaned)
                    skills.update(matched or {cleaned})

    role_blob_parts = [str((role_config or {}).get("primary_role", ""))]
    role_blob_parts.extend(str(r) for r in (role_config or {}).get("search_roles", []))
    skills.update(extract_skills_from_text(" ".join(role_blob_parts)))

    resume_path = resolve_resume_path(profile, base_dir=base_dir)
    if resume_path is not None:
        skills.update(extract_skills_from_text(_read_resume_plain_text(resume_path)))

    return skills


reload_candidates()
