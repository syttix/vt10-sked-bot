import os
import sys
import io
import csv
import re
import html
import json
import hashlib
import hmac
import smtplib
from difflib import SequenceMatcher
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from email.message import EmailMessage
import urllib3
import requests
import pymupdf as fitz  # PyMuPDF (the old `import fitz` name is deprecated)

# Suppress warnings when bypassing DoD SSL certificate verification
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Configuration
DEFAULT_LAST_NAME = os.getenv("STUDENT_LAST_NAME", "Hagemaster")
DEFAULT_FIRST_NAME = os.getenv("STUDENT_FIRST_NAME", "Cameron")
GMAIL_USER = os.environ["GMAIL_USER"].strip()
GMAIL_APP_PASSWORD = os.environ["GMAIL_APP_PASSWORD"].strip()
ROSTER_CSV_URL = os.getenv("ROSTER_CSV_URL", "").strip()
SIGNUP_FORM_URL = os.getenv("SIGNUP_FORM_URL", "").strip()
GITHUB_REPO_URL = "https://github.com/syttix/vt10-sked-bot"
# Secret key for anonymizing per-student data in the public state.json. A plain hash of a
# name could be reversed by hashing every name on the (public) CNATRA PDF, so a keyed HMAC
# is used instead. Defaults to the Gmail app password; set STATE_HMAC_KEY to decouple them.
# Never falls back to an empty or short key (a missing GitHub secret arrives as ""): with a
# guessable key the hashes are reversible, so the bot refuses to run instead.
_state_hmac_key = os.getenv("STATE_HMAC_KEY", "").strip() or GMAIL_APP_PASSWORD
if len(_state_hmac_key) < 16:
    sys.exit(
        "ERROR: no usable key for anonymizing state.json (STATE_HMAC_KEY and GMAIL_APP_PASSWORD "
        "are both missing or under 16 characters). Refusing to run, since state.json is public "
        "and could be de-anonymized with a guessable key."
    )
STATE_HMAC_KEY = _state_hmac_key.encode("utf-8")

STATE_FILE = "state.json"
QOD_BANK_FILE = "qod_bank.json"
TZ = ZoneInfo("America/Chicago")
# How long to hold a weekend-off student's Saturday email waiting for Sunday's PDF
# (CNATRA has posted Sunday up to ~20 min after Saturday), to send one combined email.
WEEKEND_HOLD_MINUTES = 90
# Runs in a row that re-check an already-processed PDF because some student's email failed
# (or the run died mid-roster). Capped so a dead address doesn't retry all night.
MAX_SEND_ATTEMPTS = 4

RANKS = r"(?:CIV|ENS|LTJG|LT|LCDR|CDR|CAPT|Capt|Maj|LtCol|Col|1stLt|2ndLt|2LT|CWO\d|ctr)"
NAME_PATTERN = rf"[A-Za-z'\-]+,\s*[A-Za-z\.]+,\s*{RANKS}"
SIM_KEYWORDS = ("UTD", "OFT", "IFT", "VTD", "SIM", "MCS", "2B47", "2F198", "ACA")
# Handling markings that mean the PDF must not be auto-emailed to personal inboxes
CONTROL_MARKING_RES = (
    re.compile(r"\bCUI\b"),
    re.compile(r"\bFOUO\b"),
    re.compile(r"\bFOR\s+OFFICIAL\s+USE\s+ONLY\b", re.IGNORECASE),
    re.compile(r"\bCONTROLLED\s+UNCLASSIFIED\b", re.IGNORECASE),
)
WATCH_KEYWORDS_REGEX = r"\b(ASDO|AFDO|SDO|CDO|ODO|FDO|Duty\s+Officer|SUPER|WHEELS\s+WATCH|DUTY\s+DRIVER|Watches|STANDBY|STDBY|STBY|ADMIN\s+HOLD)\b"


def get_target_dates(now: datetime) -> list[datetime]:
    test_date = os.getenv("TEST_DATE", "").strip()
    if test_date:
        return [datetime.strptime(test_date, "%Y-%m-%d").replace(tzinfo=TZ)]

    if now.hour < 6:
        now = now - timedelta(hours=6)

    weekday = now.weekday()
    if weekday == 4:  # Friday
        return [now + timedelta(days=i) for i in (1, 2, 3)]
    elif weekday == 5:  # Saturday
        return [now + timedelta(days=i) for i in (1, 2)]
    else:  # Mon-Thu (or Sunday)
        return [now + timedelta(days=1)]


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError:
            return {}
    return {}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)


def get_date_state(state: dict, date_str: str) -> tuple[str | None, dict]:
    """
    Returns (pdf_hash, student_fingerprints) for a date.
    Handles the legacy format where the value was just the PDF hash string
    (no per-student fingerprints -> everyone is treated as changed).
    """
    entry = state.get(date_str)
    if isinstance(entry, str):
        return entry, {}
    if isinstance(entry, dict):
        return entry.get("pdf_hash"), dict(entry.get("students", {}))
    return None, {}


def _keyed_hash(kind: str, value: str) -> str:
    return hmac.new(STATE_HMAC_KEY, f"{kind}:{value}".encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def student_state_key(last_name: str, first_name: str) -> str:
    """Anonymized per-student key (state.json is committed to a public repo)."""
    raw = f"{last_name.strip().lower()}_{(first_name or '').strip().lower()}"
    return _keyed_hash("student", raw)


def student_schedule_fingerprint(parsed: dict) -> str:
    """
    Hash of only the student-specific parts of the schedule. Questions of the day
    are excluded since they are shared by everyone and not 'their' information.
    """
    relevant = {
        k: parsed[k]
        for k in ("flights_and_sims", "ground_events", "watches", "duties_and_notes", "leave_tad")
    }
    # For unscheduled students the phone-muster note decides their status, so it counts as theirs
    if not any(relevant.values()):
        relevant["phone_muster_required"] = parsed.get("phone_muster_required", False)
        # Added only when present, so days without such lines keep their old fingerprints
        if parsed.get("unscheduled_tasking"):
            relevant["unscheduled_tasking"] = parsed["unscheduled_tasking"]
    blob = json.dumps(relevant, sort_keys=True, ensure_ascii=False)
    # Keyed so the public value can't be matched against fingerprints computed from the PDF
    return _keyed_hash("schedule", blob)


def load_qod_bank() -> dict:
    if os.path.exists(QOD_BANK_FILE):
        try:
            with open(QOD_BANK_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError as e:
            print(f"Warning: Failed to parse {QOD_BANK_FILE}: {e}")
    return {}


def load_roster(is_manual_test: bool) -> tuple[list[dict], dict]:
    """
    Loads students from the live Google Sheet CSV (ROSTER_CSV_URL).
    Stores full first_name and derived first_initial for multi-squadron compatibility.
    TEST SAFETY LOCK: If is_manual_test is True, routes ONLY to GMAIL_USER (the SkedBot email).
    """
    diag = {
        "csv_configured": bool(ROSTER_CSV_URL),
        "csv_fetch_ok": False,
        "raw_rows_processed": 0,
        "unsubscribed_count": 0,
        "active_count": 0,
        "error": None,
    }

    if is_manual_test:
        test_student = os.getenv("TEST_STUDENT", "").strip() or DEFAULT_LAST_NAME
        print("[TEST MODE ACTIVE] Routing test schedule strictly to SkedBot inbox.")
        test_roster = [{
            "last_name": test_student,
            "first_name": "",
            "first_initial": "",
            "email": GMAIL_USER,
            "is_admin": True,
        }]
        diag["active_count"] = 1
        return test_roster, diag

    roster_by_key: dict[str, dict] = {}

    if ROSTER_CSV_URL:
        try:
            resp = requests.get(ROSTER_CSV_URL, timeout=15)
            resp.raise_for_status()
            reader = csv.DictReader(io.StringIO(resp.text))
            headers = [h.strip().lower() for h in (reader.fieldnames or [])]
            # A 200 that isn't the sheet (e.g. a Google sign-in page) has no name/email columns
            if not any("last" in h for h in headers) or not any("mail" in h for h in headers):
                raise ValueError("roster CSV is missing its last name / email columns")
            diag["csv_fetch_ok"] = True
            for row in reader:
                diag["raw_rows_processed"] += 1
                norm_row = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
                last_name = next((v for k, v in norm_row.items() if "last" in k), "")
                first_name = next(
                    (v for k, v in norm_row.items() if "first" in k or "initial" in k), ""
                )
                email = next(
                    (v for k, v in norm_row.items() if "email" in k or "mail" in k), ""
                )
                action = next(
                    (v for k, v in norm_row.items() if "action" in k or "status" in k),
                    "subscribe",
                )

                if not last_name or not email:
                    continue

                first_name_clean = first_name.strip()
                first_init = first_name_clean[:1].upper()
                key = f"{last_name.lower()}_{first_name_clean.lower()}"

                if "unsub" in action.lower() or "stop" in action.lower():
                    # Match on name OR email, so a sign-up as "Cameron" can be undone as "C"
                    gone = [
                        k for k, v in roster_by_key.items()
                        if k == key or v["email"].lower() == email.lower()
                    ]
                    for k in gone:
                        roster_by_key.pop(k, None)
                    diag["unsubscribed_count"] += len(gone)
                else:
                    roster_by_key[key] = {
                        "last_name": last_name,
                        "first_name": first_name_clean,
                        "first_initial": first_init,
                        "email": email,
                        "is_admin": last_name.lower() == DEFAULT_LAST_NAME.lower(),
                    }
        except Exception as e:
            diag["error"] = str(e)
            # Only the exception type: the message can contain the (secret) sheet URL
            print(f"ERROR: Failed to load the roster CSV: {type(e).__name__}")
            # No fallback: emailing only the admin would mark the PDF as handled and the
            # rest of the roster would never get it. The caller aborts the run instead.
            return [], diag

    roster = list(roster_by_key.values())

    if not roster and not ROSTER_CSV_URL:
        roster = [{
            "last_name": DEFAULT_LAST_NAME,
            "first_name": DEFAULT_FIRST_NAME,
            "first_initial": DEFAULT_FIRST_NAME[:1].upper(),
            "email": GMAIL_USER,
            "is_admin": True,
        }]

    diag["active_count"] = len(roster)
    return roster, diag


def normalize_q_text(text: str) -> str:
    t = text.upper()
    t = re.sub(r"\((?:COMTRAWINGSIX|TRARONTEN|CNAF|FAR|PG).*?\)", " ", t)
    t = re.sub(r"_+", " ", t)
    t = re.sub(r"[^A-Z0-9\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


QOD_STOPWORDS = frozenset(
    "A AN THE OF IS ARE AND OR FOR WITH AT BY BE WHAT WHEN WHICH HOW WHO WHERE "
    "SHALL MUST MAY CAN DOES DO IF THIS THAT AS IT ITS FROM".split()
)  # TO / ON / IN are kept: "FLAPS TO", "PMU ON" mean something
# Different spellings of the same word, so "PMU FAILURE" finds "PMU FAIL" and "MIN FUEL"
# finds "MINIMUM FUEL". Only exact same-meaning forms belong here.
QOD_WORD_FORMS = {
    "FAILURE": "FAIL", "FAILURES": "FAIL", "FAILED": "FAIL",
    "MINIMUM": "MIN", "MAXIMUM": "MAX",
}
# Phrases with no meaning of their own ("WEATHER REQUIREMENTS WITH REGARD TO FILING")
QOD_FILLER_PHRASES_RE = re.compile(r"\b(?:WITH|IN) REGARDS? TO\b|\bREGARDING\b")
# Words that flip a question's meaning; never allowed to be the one differing word
QOD_CRITICAL_WORDS = frozenset(
    "NOT NO NEVER MIN MAX ABOVE BELOW BEFORE AFTER PRIOR DURING LEFT RIGHT "
    "ON OFF IN OUT TO FAIL EMERGENCY LOW HIGH".split()
)
# Near-match: long questions may differ by one ordinary word (a bank entry worded slightly
# differently from the PDF). Tested leave-one-out over the bank with zero wrong answers.
QOD_NEAR_MATCH_MIN_WORDS = 5
# Publication names in a question ("OPNAVINST 3710", "CNAF M 3710.7"), not part of what's asked
QOD_PUB_WORD_RE = re.compile(r"^(?:\w*INST|OPNAV\w*|CNAF|NATOPS|FTI)$")
# Trailing reference tags: "(TRARONTENINST 3710.1)", "(APPROACH PLATE LEGEND)". Parentheticals
# that change the question, like "(SUFFICIENT RUNWAY REMAINING STRAIGHT AHEAD)", are kept.
QOD_REF_TAG_RE = re.compile(r"\s*\((?=[^()]*(?:INST|NATOPS|FTI|OPNAV|CNAF|LEGEND|PLATE|\d))[^()]*\)\s*$", re.IGNORECASE)


def qod_content_words(text: str) -> list[str]:
    t = text.strip()
    while QOD_REF_TAG_RE.search(t):
        t = QOD_REF_TAG_RE.sub("", t)
    t = normalize_q_text(t)
    t = QOD_FILLER_PHRASES_RE.sub(" ", t)
    words = []
    skip_numbers = False
    for w in t.split():
        w = QOD_WORD_FORMS.get(w, w)
        if QOD_PUB_WORD_RE.match(w):
            skip_numbers = True
            continue
        if skip_numbers and w.isdigit():
            continue
        skip_numbers = False
        if w not in QOD_STOPWORDS:
            words.append(w)
    return words


def _qod_words_match(a: str, b: str) -> bool:
    # Tolerates a typo in a longer word, never in short ones/acronyms (MRA vs MSA)
    return a == b or (len(a) > 3 and len(b) > 3 and SequenceMatcher(None, a, b).ratio() >= 0.8)


def lookup_qod_answer(category: str, question_text: str, qod_bank: dict) -> str | None:
    """
    Finds the bank answer for a Question of the Day, searching only the same category.
    No answer beats a wrong one, so:
    - Exact: every meaningful word of the question appears in the bank question and vice
      versa (ignoring filler words, punctuation, reference tags and small typos in longer
      words, and treating FAIL/FAILURE, MIN/MINIMUM, MAX/MAXIMUM as the same word).
      TIRE vs ENGINE FAILURE DURING TAKEOFF never borrow each other's answer.
    - Alternate title: the question matches one whole part of a "PART A/PART B" bank title.
    - Near: a question of 5+ meaningful words may differ by ONE ordinary word on each side,
      never a meaning-flipping word (NOT, MINIMUM, ON/OFF, ...) or a number, and only if
      exactly one bank question qualifies.
    """
    if not question_text or question_text.upper() in ("N/A", "NONE", "-"):
        return None
    q_words = qod_content_words(question_text)
    if not q_words:
        return None

    def all_words_match(c_words):
        return (all(any(_qod_words_match(w, c) for c in c_words) for w in q_words)
                and all(any(_qod_words_match(w, c) for w in q_words) for c in c_words))

    # Exact first, across every bank question, so a full match always beats a half match
    for item in qod_bank.get(category, []):
        c_words = qod_content_words(item["q"])
        if c_words and all_words_match(c_words):
            return item["a"]
    # A bank title with alternate names, "RAPID DECOMPRESSION/COCKPIT PRESSURE ALTITUDE
    # EXCEEDS 18,000 FEET", also matches the PDF printing just one of them. Only when every
    # part is 2+ meaningful words ("LOSS OF ICS/AUDIO" and "T/F" are not split), and only if
    # exactly one bank question matches this way.
    halves = set()
    for item in qod_bank.get(category, []):
        parts = [qod_content_words(p) for p in item["q"].split("/")]
        if len(parts) > 1 and all(len(p) >= 2 for p in parts) and any(all_words_match(p) for p in parts):
            halves.add(item["a"])
    if len(halves) == 1:
        return halves.pop()

    near = []
    for item in qod_bank.get(category, []):
        c_words = qod_content_words(item["q"])
        if not c_words:
            continue
        q_unmatched = [w for w in q_words if not any(_qod_words_match(w, c) for c in c_words)]
        c_unmatched = [c for c in c_words if not any(_qod_words_match(w, c) for w in q_words)]
        if (
            min(len(q_words), len(c_words)) >= QOD_NEAR_MATCH_MIN_WORDS
            and len(q_unmatched) <= 1 and len(c_unmatched) <= 1
            and not any(w in QOD_CRITICAL_WORDS or any(ch.isdigit() for ch in w)
                        for w in q_unmatched + c_unmatched)
        ):
            near.append(item["a"])
    return near[0] if len(set(near)) == 1 else None


def closest_bank_question(category: str, question_text: str, qod_bank: dict) -> str | None:
    """For the diagnostic recap only: the most similar bank question, as a hint for the bank."""
    norm_q = normalize_q_text(question_text or "")
    scored = [
        (SequenceMatcher(None, norm_q, normalize_q_text(i["q"])).ratio(), i["q"])
        for i in qod_bank.get(category, [])
    ]
    score, q = max(scored, default=(0.0, None))
    return q if score >= 0.5 else None


def is_simulator_event(device: str, event_code: str) -> bool:
    dev_upper = device.upper()
    evt_upper = event_code.upper()
    if any(k in dev_upper for k in SIM_KEYWORDS):
        return True
    if re.search(r"[A-Z]+\d{4}", evt_upper) and len(evt_upper) >= 7:
        digit_part = re.search(r"\d{4}", evt_upper).group(0)
        if digit_part.startswith(("1", "2", "3")):
            return True
    return False


def fetch_valid_pdf(date_str: str) -> bytes | None:
    url = f"https://www.cnatra.navy.mil/scheds/TW6/SQ-VT-10/!{date_str}!VT-10!Frontpage.pdf"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
        ),
        "Accept": "application/pdf,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }

    try:
        resp = requests.get(url, headers=headers, timeout=25, verify=False)
    except requests.RequestException as e:
        print(f"[{date_str}] Network error reaching CNATRA: {e}")
        return None

    if resp.status_code != 200:
        print(f"[{date_str}] HTTP {resp.status_code} - Not posted yet.")
        return None

    if b"%PDF-" not in resp.content[:1024] or len(resp.content) < 2000:
        snippet = resp.text[:120].replace("\n", " ").strip()
        print(f"[{date_str}] Not a PDF yet (Server returned: {snippet!r})")
        return None

    try:
        doc = fitz.open(stream=resp.content, filetype="pdf")
        if doc.page_count == 0:
            return None
        first_page_text = doc[0].get_text("text")
        if "CNATRA website error" in first_page_text or "VT-10" not in first_page_text:
            print(f"[{date_str}] PDF failed VT-10 content verification.")
            return None
    except Exception as e:
        print(f"[{date_str}] Invalid PDF stream: {e}")
        return None

    return resp.content


def find_control_markings(pdf_bytes: bytes) -> list[str]:
    """
    Returns any CUI / FOUO handling markings found in the PDF's text or metadata.
    A marked PDF must not be auto-emailed to personal inboxes.
    """
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    text = " ".join(page.get_text("text") for page in doc)
    text += " " + " ".join(str(v) for v in (doc.metadata or {}).values() if v)
    text = re.sub(r"\s+", " ", text)
    found = []
    for pattern in CONTROL_MARKING_RES:
        m = pattern.search(text)
        if m:
            found.append(re.sub(r"\s+", " ", m.group(0)).upper())
    return found


def build_marking_alert_email(slot_str: str, markings: list[str]) -> EmailMessage:
    """Alert to the SkedBot inbox only. The marked PDF is deliberately NOT attached."""
    subject = f"[ACTION NEEDED] SkedBot held the {slot_str} schedule: {', '.join(markings)} marking found"
    plain = (
        f"The VT-10 front page PDF for {slot_str} contains a handling marking: {', '.join(markings)}.\n\n"
        "SkedBot did NOT email it to anyone, and did not attach it here.\n"
        "Students on the roster got nothing for this PDF. If CNATRA posts a revised, unmarked PDF, "
        "SkedBot will send that one normally.\n\n"
        f"Review it on CNATRA: {cnatra_pdf_url(slot_str)}\n\n"
        "If CUI markings are going to be routine, SkedBot should stay off until its handling is "
        "approved: disable the workflow in GitHub Actions."
    )
    html_body = (
        "<div style='font-family:Arial,sans-serif; font-size:14px; color:#0f172a;'>"
        + "".join(f"<p>{html.escape(p)}</p>" for p in plain.split("\n\n"))
        + "</div>"
    )
    return build_email_message(GMAIL_USER, subject, plain, html_body)


SCHEDULE_DATE_RE = re.compile(
    r"\b(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),\s*(\d{1,2})-([A-Za-z]{3})-(\d{4})\b"
)


def extract_schedule_date(pdf_bytes: bytes) -> datetime | None:
    """
    Reads the date printed in the schedule header (e.g. "Thursday, 15-Oct-2026").
    Returns None if it can't be found or is internally inconsistent (weekday doesn't
    match the date), in which case callers fall back to the URL slot date.
    """
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        first_page_text = doc[0].get_text("text") if doc.page_count else ""
    except Exception:
        return None
    m = SCHEDULE_DATE_RE.search(first_page_text)
    if not m:
        return None
    weekday_name, day, mon, year = m.groups()
    try:
        dt = datetime.strptime(f"{day}-{mon.title()}-{year}", "%d-%b-%Y").replace(tzinfo=TZ)
    except ValueError:
        return None
    if dt.strftime("%A") != weekday_name:
        return None
    return dt


def parse_questions_of_the_day(page1_text: str) -> dict:
    questions = {"EOD": "N/A", "IOD": "N/A", "QOD": "N/A", "SOP": "N/A", "WOD": "N/A"}

    block_match = re.search(
        r"Questions:(.*?)(?:DUTY/WATCH|AC IN REPORTING|TIME\s+EVENT)",
        page1_text,
        re.DOTALL | re.IGNORECASE,
    )
    search_area = block_match.group(1) if block_match else page1_text
    normalized = re.sub(r"\s+", " ", search_area)

    patterns = {
        "EOD": r"EOD:\s*(.*?)(?=\s+(?:IOD|QOD|SOP|WOD):|$)",
        "IOD": r"IOD:\s*(.*?)(?=\s+(?:QOD|SOP|WOD):|$)",
        "QOD": r"QOD:\s*(.*?)(?=\s+(?:SOP|WOD):|$)",
        "SOP": r"SOP:\s*(.*?)(?=\s+(?:WOD):|$)",
        "WOD": r"WOD:\s*(.*?)(?=$)",
    }
    for key, pat in patterns.items():
        m = re.search(pat, normalized, re.IGNORECASE)
        if m:
            questions[key] = m.group(1).strip()

    return questions


def parse_flight_or_sim_line(line: str, last_name: str) -> dict:
    m = re.match(r"^(\d{4})\s+(\d{4})\s+(\d{4})\s+(.*)", line)
    if not m:
        return {"raw": line, "is_sim": False}

    brief, to_time, land, rest = m.groups()
    names = list(re.finditer(NAME_PATTERN, rest))
    device = "N/A"
    instructor = "N/A"
    student = last_name
    tail = rest

    if len(names) >= 2:
        device = rest[: names[0].start()].strip()
        instructor = names[0].group(0).strip()
        student = names[1].group(0).strip()
        tail = rest[names[1].end() :].strip()
    elif len(names) == 1:
        device = rest[: names[0].start()].strip()
        matched_name = names[0].group(0).strip()
        if re.search(rf"\b{surname_regex(last_name)}\b", matched_name, re.IGNORECASE):
            student = matched_name
            instructor = "Solo / None"
        else:
            instructor = matched_name
        tail = rest[names[0].end() :].strip()

    tail_match = re.match(r"^(\S+)\s+(\d+\.\d+)\s*(.*)", tail)
    if tail_match:
        event_code, hours, remarks = tail_match.groups()
    else:
        parts = tail.split(maxsplit=1)
        event_code = parts[0] if parts else "EVENT"
        hours = "N/A"
        remarks = parts[1] if len(parts) > 1 else ""

    clean_device = device or "Aircraft / Sim"
    is_sim = is_simulator_event(clean_device, event_code)

    return {
        "brief": brief,
        "to": to_time,
        "land": land,
        "device": clean_device,
        "instructor": instructor,
        "student": student,
        "event": event_code,
        "hours": hours,
        "remarks": remarks.strip() or "None",
        "is_sim": is_sim,
        "raw": line,
    }


# Ground Events table columns: default left edges (PDF points), refined from the header row
GROUND_COLUMNS = ("time", "event", "location", "person", "instructor", "remarks")
GROUND_HEADER_WORDS = ("Time", "Event", "Location", "Person", "Instructor", "Remarks")
DEFAULT_GROUND_COL_STARTS = (0, 91, 161, 235, 393, 496)
GROUND_SECTION_END_RE = re.compile(r"---|^LEAVE/TAD|SCHEDULES OFFICER|^Build Report by Go's")


def fix_mojibake(text: str) -> str:
    """Repairs UTF-8 text that was decoded as cp1252 (e.g. 'â€“' -> '–') in the CNATRA PDFs."""
    if "â" not in text and "Ã" not in text:
        return text
    try:
        return text.encode("cp1252").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text.replace("â€“", "–").replace("â€”", "—").replace("â€™", "’")


def parse_ground_table(rows: list[list[tuple]]) -> list[dict]:
    """
    Parses the 'Ground Events' table from rows of (x0, text) words. Cells wrap onto
    several rows (student lists, long event titles) and the table can continue onto the
    next page, so each word is placed by its x-position into
    Time | Event | Location | Person | Instructor | Remarks, and wrapped rows are appended
    to the event above. Rows with only a word in the Time column (CAI, Lab, MIL, RIOT,
    Self Study...) are category headings for the events below them.
    """
    col_starts = list(DEFAULT_GROUND_COL_STARTS)
    events = []
    current = None
    category = ""

    for row in rows:
        texts = [t for _, t in row]
        if texts[:1] == ["Time"] and "Person" in texts:
            found = {t: x for x, t in row if t in GROUND_HEADER_WORDS}
            if all(h in found for h in GROUND_HEADER_WORDS[1:]):
                col_starts = [0] + [found[h] - 4 for h in GROUND_HEADER_WORDS[1:]]
            continue

        cells = {c: [] for c in GROUND_COLUMNS}
        for x, t in row:
            col = next(c for c, start in reversed(list(zip(GROUND_COLUMNS, col_starts))) if x >= start)
            cells[col].append(t)
        time_text = " ".join(cells["time"])
        others = any(cells[c] for c in GROUND_COLUMNS[1:])

        if re.fullmatch(r"\d{4}-\d{4}", time_text):
            current = {c: [] for c in GROUND_COLUMNS}
            current["time"] = [time_text]
            current["category"] = category
            events.append(current)
            for c in GROUND_COLUMNS[1:]:
                current[c].extend(cells[c])
        elif time_text and not others:
            category = time_text
            current = None
        elif current is not None:
            for c in GROUND_COLUMNS:
                if c != "time":
                    current[c].extend(cells[c])

    parsed = []
    for e in events:
        time_range = e["time"][0]
        start_t, end_t = time_range.split("-")
        parsed.append({
            "time": time_range,
            "start": start_t,
            "end": end_t,
            "category": e["category"],
            "event": fix_mojibake(" ".join(e["event"])) or "Ground Event",
            "location": fix_mojibake(" ".join(e["location"])) or "See PDF",
            "persons": " ".join(e["person"]),
            "instructor": fix_mojibake(" ".join(e["instructor"])) or "None listed",
            "remarks": fix_mojibake(" ".join(e["remarks"])) or "None",
        })
    return parsed


def is_watch_or_duty_line(line: str) -> bool:
    # Timed notes lines ("0700-1100: FORM BRIEFING LAB ... Hutchinson, Fuller") are not
    # watches unless they name one; they're shown as schedule notes instead.
    return bool(re.search(WATCH_KEYWORDS_REGEX, line, re.IGNORECASE))


def parse_watch_or_duty_line(line: str, last_name: str) -> dict:
    role_match = re.search(WATCH_KEYWORDS_REGEX, line, re.IGNORECASE)
    watch_type = role_match.group(1).upper() if role_match else "DUTY / WATCH"
    if watch_type in ("STBY", "STDBY"):
        watch_type = "STANDBY"

    time_match = re.search(r"(\d{4})\s*-\s*(\d{4})", line)
    if time_match:
        start_t, end_t = time_match.group(1), time_match.group(2)
        time_window = f"{start_t}-{end_t}"
    else:
        two_four_digits = re.findall(r"\b(\d{4})\b", line)
        if len(two_four_digits) >= 2:
            start_t, end_t = two_four_digits[0], two_four_digits[1]
            time_window = f"{start_t}-{end_t}"
        elif len(two_four_digits) == 1:
            start_t = two_four_digits[0]
            end_t = "TBD"
            time_window = start_t
        else:
            start_t = "See PDF"
            end_t = "See PDF"
            time_window = "All Day / See PDF"

    if watch_type == "STANDBY":
        # e.g. "0800-1200: STANDBY (STUDENT READY ROOM) Luong (NAV4101) Dooley, Herman, Laurel, Manzo (FAM4101)"
        # Names are a bare comma-separated last-name list, with event codes in parentheses.
        after = re.split(r"\b(?:STANDBY|STDBY|STBY)\b", line, maxsplit=1, flags=re.IGNORECASE)[-1]
        loc_match = re.match(r"\s*\(([^)]*)\)", after)
        location = loc_match.group(1).strip().title() if loc_match else "Squadron / Ready Room"
        if loc_match:
            after = after[loc_match.end():]
        names = re.findall(r"[A-Za-z'\-]+", re.sub(r"\([^)]*\)", " ", after))
    else:
        names = [m.group(0).strip() for m in re.finditer(NAME_PATTERN, line)]
        location = (
            "Quarterdeck / ASDO Desk"
            if "ASDO" in watch_type or "SDO" in watch_type
            else "Squadron / Ready Room"
        )

    student_entry = last_name
    other_personnel = []
    for n in names:
        if re.match(rf"{surname_regex(last_name)}\b", n, re.IGNORECASE):
            student_entry = n
        else:
            other_personnel.append(n)

    return {
        "watch_type": watch_type,
        "time": time_window,
        "start": start_t,
        "end": end_t,
        "student": student_entry,
        "other_personnel": ", ".join(other_personnel) if other_personnel else "None listed",
        "location": location,
        "raw": line,
    }


def extract_pdf_lines(pdf_bytes: bytes, qod_bank: dict) -> dict:
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    full_text_pages = [page.get_text("text") for page in doc]

    questions = (
        parse_questions_of_the_day(full_text_pages[0]) if full_text_pages else {}
    )
    answers = {
        key: lookup_qod_answer(key, q_text, qod_bank)
        for key, q_text in questions.items()
    }
    # Hint for the diagnostic recap when a question has no answer (never shown to students)
    closest_bank_q = {
        key: closest_bank_question(key, q_text, qod_bank)
        for key, q_text in questions.items()
        if q_text != "N/A" and not answers[key]
    }

    pages_logical_lines = []
    ground_rows = []
    in_ground = False
    for page in doc:
        page_text = page.get_text("text")
        if "Build Report by Go's" in page_text:
            continue

        words = page.get_text("words")
        lines_by_y = {}
        for w in words:
            y_key = round(w[1] / 3.0) * 3
            lines_by_y.setdefault(y_key, []).append(w)

        logical_lines = []
        flight_event_x = None  # x of the event code on the flight/sim row just added
        for y in sorted(lines_by_y.keys()):
            row = [(w[0], w[4]) for w in sorted(lines_by_y[y], key=lambda item: item[0])]
            line = " ".join(t for _, t in row)
            # A flight/sim row's remarks (or event) cell can wrap onto the next row, e.g.
            # "... VR1024 (1120L) A-G, NOTE A," then "TAC D" alone in the remarks column.
            # Rejoin it so the student sees the whole remark.
            if (
                not in_ground and flight_event_x is not None and logical_lines
                and row[0][0] >= flight_event_x - 10
                and not re.match(r"^\d{4}(?:\s+\d{4}|-\d{4})", line)  # never swallow the next row
            ):
                logical_lines[-1] += " " + line
                continue
            flight_event_x = None
            # The Ground Events table is parsed by column (parse_ground_table) and kept out
            # of the line-by-line parsing, which can't tell its wrapped cells apart.
            if line == "Ground Events":
                in_ground = True
                continue
            if in_ground and GROUND_SECTION_END_RE.search(line):
                in_ground = False
            if in_ground:
                ground_rows.append(row)
            else:
                logical_lines.append(line)
                if re.match(r"^\d{4}\s+\d{4}\s+\d{4}\s", line):
                    flight_event_x = next(
                        (x for x, t in row if re.fullmatch(r"[A-Z]{2,4}\d{3,4}", t)), None
                    )
        pages_logical_lines.append(strip_header_and_signature(logical_lines, first_page=not pages_logical_lines))

    # Phone muster is only shown for unscheduled weekday students when the schedule
    # notes actually call for it (some days unscheduled students have other tasking).
    # Expected note: "0700-0800: PHONE MUSTER (ASDO 850-452-4669) ALL UNSCHEDULED STUDENTS"
    muster_lines = [
        line
        for logical_lines in pages_logical_lines
        for line in logical_lines
        if re.search(r"\bPHONE\s+MUSTER\b", line, re.IGNORECASE)
        and re.search(r"\bALL\s+UNSCHEDULED\s+STUDENTS\b", line, re.IGNORECASE)
    ]

    # Other taskings for unscheduled students, e.g.
    # "0800-1000: FOD WALKDOWN (FLIGHT LINE) All unscheduled students"
    unscheduled_tasking = [
        line
        for logical_lines in pages_logical_lines
        for line in logical_lines
        if re.search(r"\bALL\s+UNSCHEDULED\s+STUDENTS\b", line, re.IGNORECASE)
        and line not in muster_lines
    ]

    return {
        "page_count": doc.page_count,
        "questions": questions,
        "answers": answers,
        "pages_lines": pages_logical_lines,
        "ground_events": parse_ground_table(ground_rows),
        "phone_muster_required": bool(muster_lines),
        "muster_lines": muster_lines,
        "unscheduled_tasking": unscheduled_tasking,
        "closest_bank_q": closest_bank_q,
    }


def strip_header_and_signature(lines: list[str], first_page: bool) -> list[str]:
    """
    Drops lines that name people but are never anyone's tasking, so a student who shares
    a surname with them doesn't get a bogus "note" on every schedule:
    - Page 1 header + Questions of the Day, up to the DUTY/WATCH table
      ("A. FORTIER NAS PENSACOLA, FL E. VALDEZ", QOD text like "...THE WING TANKS...")
    - The signature block: "SCHEDULES OFFICER ..." and the names line under it
    """
    if first_page:
        start = next((i for i, l in enumerate(lines) if l.startswith("DUTY/WATCH")), None)
        if start is None:
            start = next((i for i, l in enumerate(lines) if l.startswith("Questions:")), None)
            start = start - 1 if start is not None else None
        if start is not None:
            lines = lines[start + 1:]
    out = []
    skip_next = False
    for line in lines:
        if skip_next:
            skip_next = False
            if re.fullmatch(r"(?:[A-Z]\.\s?[A-Za-z'\-]+\s*)+", line):
                continue
        if line.startswith("SCHEDULES OFFICER"):
            # The names line under it, e.g. "T. MAHAN R. SCHUSTER A. FORTIER" / "J.FITZWATER ..."
            skip_next = True
            continue
        out.append(line)
    return out


def surname_regex(last_name: str) -> str:
    """
    Regex for a surname that ignores spaces, hyphens and apostrophes between its letters,
    so a sign-up of "Fiori Puyu", "FioriPuyu" or "Fiori-Puyu" matches whichever the PDF
    prints (and "OBrien" matches "O'Brien").
    """
    letters = re.sub(r"[^A-Za-z]", "", last_name or "")
    if not letters:
        return re.escape((last_name or "").strip())
    return r"[\s'\-]?".join(letters)


class StudentNameMatcher:
    """
    Wraps a student-name regex so it never matches a name printed in ALL CAPS. CNATRA prints
    instructors in capitals ("FITZWATER", "MAHAN, T, LT") and students in normal case
    ("Hutchinson", "Baylor, S, ENS"); in the past PDFs no student was ever printed in all
    caps. So a student who shares a surname with an instructor isn't handed the instructor's
    lines (bare-name lists like "FORM BRIEFING LAB ... FITZWATER , Hutchinson, Fuller" carry no
    initial to tell them apart otherwise).
    """

    def __init__(self, pattern: re.Pattern):
        self.pattern = pattern

    def search(self, text: str) -> re.Match | None:
        for m in self.pattern.finditer(text):
            surname_letters = re.sub(r"[^A-Za-z]", "", m.group(0).split(",")[0])
            if len(surname_letters) >= 2 and surname_letters.isupper():
                continue  # an instructor
            return m
        return None


def build_student_name_regex(last_name: str, first_name: str = "") -> StudentNameMatcher:
    """
    Matches:
    - "Lastname, Firstname" (VT-2 full first name style, with optional #)
    - "Lastname, F" (VT-10 first initial style)
    - Standalone "Lastname" when NOT followed by a comma and a different initial/name
      (so "DET ASDO Barr" or "LEAVE/TAD: HAGEMASTER" matches, while a sibling/classmate
      with the same last name but different first name/initial is excluded).
    """
    clean_first = re.sub(r"[^A-Za-z]", "", first_name or "")
    if not clean_first:
        return StudentNameMatcher(re.compile(rf"\b{surname_regex(last_name)}\b", re.IGNORECASE))

    first_init = clean_first[0]
    pattern = (
        rf"\b{surname_regex(last_name)}\b"  # \b: "Martin" must not match "Martinez"
        rf"(?:"
        rf",\s*{re.escape(clean_first)}\b"
        rf"|,\s*{re.escape(first_init)}(?:\b|\.)"
        rf"|(?![,\s]+[A-Za-z])"
        rf")"
    )
    return StudentNameMatcher(re.compile(pattern, re.IGNORECASE))


def build_bare_list_name_regex(last_name: str, first_name: str = "") -> StudentNameMatcher:
    """
    Matches a last name inside a bare comma-separated last-name list, e.g.
    "0800-1200: STANDBY (STUDENT READY ROOM) Luong (NAV4101) Dooley, Herman, Laurel, Manzo"
    or "LEAVE/TAD: DONOFRIO, MCCLANAHAN, MORGAN". Here the word after a comma is the next
    student's last name, not a first name, so only a different single-letter initial
    ("Lee, E" when looking for "Lee, C") rules out a match.
    """
    clean_first = re.sub(r"[^A-Za-z]", "", first_name or "")
    if not clean_first:
        return StudentNameMatcher(re.compile(rf"\b{surname_regex(last_name)}\b", re.IGNORECASE))
    first_init = clean_first[0]
    return StudentNameMatcher(re.compile(
        rf"\b{surname_regex(last_name)}\b(?!\s*,\s*(?!{re.escape(first_init)}\b)[A-Za-z]\b)",
        re.IGNORECASE,
    ))


def is_bare_name_list_line(line: str) -> bool:
    return line.startswith("LEAVE/TAD:") or bool(re.match(r"^\d{4}-\d{4}:", line))


UNSCHEDULED_STATUSES = ("WEEKEND OFF", "PHONE MUSTER", "UNSCHEDULED")


def determine_schedule_status(parsed: dict, is_weekend: bool) -> str:
    """
    Returns the primary status tag for the email subject and header badge:
    - Both Flight/Sim/Ground AND Watch -> 'SCHEDULED + WATCH'
    - Only Watch -> 'WATCH'
    - Standby (and no real watch) -> 'STANDBY' / 'SCHEDULED + STANDBY'
    - Flight/Sim/Ground/Note/Leave -> 'SCHEDULED'
    - Unscheduled Weekend -> 'WEEKEND OFF'
    - Unscheduled Weekday, schedule notes mention muster -> 'PHONE MUSTER'
    - Unscheduled Weekday, no muster note -> 'UNSCHEDULED'
    """
    has_watch = bool(parsed["watches"])
    duty_tag = (
        "STANDBY"
        if parsed["watches"] and all(w["watch_type"] == "STANDBY" for w in parsed["watches"])
        else "WATCH"
    )
    has_other_events = any([
        parsed["flights_and_sims"],
        parsed["ground_events"],
        parsed["duties_and_notes"],
        parsed["leave_tad"],
    ])
    if has_watch and has_other_events:
        return f"SCHEDULED + {duty_tag}"
    if has_watch:
        return duty_tag
    if has_other_events:
        return "SCHEDULED"
    if is_weekend:
        return "WEEKEND OFF"
    return "PHONE MUSTER" if parsed.get("phone_muster_required") else "UNSCHEDULED"


def parse_student_schedule(extracted_pdf: dict, last_name: str, first_name: str = "") -> dict:
    parsed = {
        "student_name": last_name,
        "first_name": first_name,
        "questions": extracted_pdf["questions"],
        "answers": extracted_pdf["answers"],
        "flights_and_sims": [],
        "ground_events": [],
        "watches": [],
        "duties_and_notes": [],
        "leave_tad": False,
        "phone_muster_required": extracted_pdf.get("phone_muster_required", False),
        "unscheduled_tasking": list(extracted_pdf.get("unscheduled_tasking", [])),
    }

    name_regex = build_student_name_regex(last_name, first_name)
    list_name_regex = build_bare_list_name_regex(last_name, first_name)

    for logical_lines in extracted_pdf["pages_lines"]:
        for line in logical_lines:
            # LEAVE/TAD lists instructors by bare last name, never students, so it's ignored:
            # matching it only flagged students who share an instructor's last name.
            # ("leave_tad" stays in parsed, always False, so state fingerprints don't change.)
            if line.startswith("LEAVE/TAD:"):
                continue

            line_regex = list_name_regex if is_bare_name_list_line(line) else name_regex
            if line_regex.search(line):
                if re.match(r"^\d{4}\s+\d{4}\s+\d{4}", line):
                    parsed["flights_and_sims"].append(parse_flight_or_sim_line(line, last_name))
                elif is_watch_or_duty_line(line):
                    parsed["watches"].append(parse_watch_or_duty_line(line, last_name))
                elif not line.startswith("LEAVE/TAD:"):
                    parsed["duties_and_notes"].append(line)

    parsed["ground_events"] = sorted(
        (
            {k: v for k, v in g.items() if k != "persons"}
            for g in extracted_pdf.get("ground_events", [])
            if name_regex.search(g["persons"])
        ),
        key=lambda g: g["start"],
    )
    return parsed


def build_checkered_strip_html() -> str:
    num_cols = 16
    row1_cells = []
    row2_cells = []
    for i in range(num_cols):
        c1 = "#005a32" if i % 2 == 0 else "#ffffff"
        c2 = "#ffffff" if i % 2 == 0 else "#005a32"
        row1_cells.append(
            f'<td width="{100/num_cols:.2f}%" height="10" bgcolor="{c1}" '
            f'style="background-color:{c1}; font-size:1px; line-height:1px;">&nbsp;</td>'
        )
        row2_cells.append(
            f'<td width="{100/num_cols:.2f}%" height="10" bgcolor="{c2}" '
            f'style="background-color:{c2}; font-size:1px; line-height:1px;">&nbsp;</td>'
        )
    return f"""
    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:collapse;">
      <tr>{''.join(row1_cells)}</tr>
      <tr>{''.join(row2_cells)}</tr>
    </table>
    """


def cnatra_pdf_url(date_str: str) -> str:
    return f"https://www.cnatra.navy.mil/scheds/TW6/SQ-VT-10/!{date_str}!VT-10!Frontpage.pdf"


def weekend_pdf_filename(dt: datetime) -> str:
    return f"VT-10_{dt.strftime('%Y-%m-%d')}_Frontpage.pdf"


def split_cai_events(ground_events: list[dict]) -> tuple[list[dict], list[dict]]:
    """
    Splits ground events into (classes, CAIs). CAIs (computer-aided instruction) are
    self-paced modules, not classes with a show time, so the emails list them together in
    one compact block instead of a full card each (a student can have 8+ in a day).
    """
    classes, cais = [], []
    for g in ground_events:
        (cais if g.get("category", "").upper() == "CAI" and "event" in g else classes).append(g)
    return classes, cais


def cai_time_span(cais: list[dict]) -> str:
    return f"{min(c['start'] for c in cais)}-{max(c['end'] for c in cais)}"


def build_plain_text_body(
    target_dt: datetime,
    parsed: dict,
    is_update: bool,
    filename: str,
    slot_date_str: str | None = None,
    date_warning: str | None = None,
    weekend_through_dt: datetime | None = None,
) -> str:
    """weekend_through_dt: set for a combined Sat+Sun 'whole weekend off' email."""
    date_str = target_dt.strftime("%A, %b %d, %Y")
    if weekend_through_dt:
        date_str = f"{target_dt.strftime('%A, %b %d')} – {weekend_through_dt.strftime('%A, %b %d, %Y')}"
    pdf_url = (
        f"https://www.cnatra.navy.mil/scheds/TW6/SQ-VT-10/"
        f"!{slot_date_str or target_dt.strftime('%Y-%m-%d')}!VT-10!Frontpage.pdf"
    )
    is_weekend = target_dt.weekday() >= 5
    status_tag = determine_schedule_status(parsed, is_weekend)
    has_events = status_tag not in UNSCHEDULED_STATUSES

    lines = []
    if date_warning:
        lines.append(f"⚠️ DATE CHECK: {date_warning}\n")
    if is_update:
        lines.append("SCHEDULE UPDATE DETECTED (Revised PDF posted — your schedule changed)\n")

    lines.append(f"VT-10 Schedule Summary for {parsed['student_name']} — {date_str}")
    lines.append("=" * 54)

    if not has_events:
        if weekend_through_dt:
            lines.append("\nSTATUS: UNSCHEDULED — Saturday AND Sunday (No phone muster required).")
        elif is_weekend:
            lines.append("\nSTATUS: UNSCHEDULED — Weekend (No phone muster required).")
        elif status_tag == "PHONE MUSTER":
            lines.append("\nSTATUS: UNSCHEDULED — 0700-0800 Phone Muster required (ASDO 850-452-4669).")
        else:
            lines.append("\nSTATUS: UNSCHEDULED — See the schedule notes in the attached PDF.")
        if parsed.get("unscheduled_tasking"):
            lines.append("\nTASKING FOR ALL UNSCHEDULED STUDENTS:")
            lines.extend(f"   • {t}" for t in parsed["unscheduled_tasking"])
    else:
        for f in parsed["flights_and_sims"]:
            icon = "🖥️ SIM" if f.get("is_sim") else "✈️ FLIGHT"
            if "event" in f:
                lines.append(
                    f"\n{icon}: {f['event']} ({f['device']})\n"
                    f"   • Brief:      {f['brief']} | T/O: {f['to']} | Land: {f['land']} ({f['hours']} hrs)\n"
                    f"   • Instructor: {f['instructor']}\n"
                    f"   • Remarks:    {f['remarks']}"
                )
            else:
                lines.append(f"\n{icon}: {f['raw']}")

        for w in parsed["watches"]:
            is_standby = w["watch_type"] == "STANDBY"
            lines.append(
                f"\n🛡️ {'STANDBY' if is_standby else 'WATCH / DUTY: ' + w['watch_type']} ({w['location']})\n"
                f"   • Window:     {w['time']}\n"
                f"   • Assigned:   {w['student']}\n"
                f"   • {'Also on SB:' if is_standby else 'Co-Watch:  '} {w['other_personnel']}\n"
                f"   • Raw Line:   {w['raw']}"
            )

        ground_classes, cais = split_cai_events(parsed["ground_events"])
        for g in ground_classes:
            if "event" in g:
                lines.append(
                    f"\n🎓 GROUND: {g['event']} ({g['location']})\n"
                    + (f"   • Type:       {g['category']}\n" if g.get("category") else "")
                    + f"   • Time:       {g['time']}\n"
                    f"   • Instructor: {g['instructor']}\n"
                    f"   • Remarks:    {g['remarks']}"
                )
            else:
                lines.append(f"\n🎓 {g['raw']}")

        if cais:
            lines.append(
                f"\n💻 CAIs ({len(cais)}) — computer-aided instruction, {cai_time_span(cais)}"
            )
            lines.extend(f"   • {c['event']:<10} {c['time']}  ({c['location']})" for c in cais)

        for d in parsed["duties_and_notes"]:
            lines.append(f"\nNOTE: {d}")

    q = parsed["questions"]
    a = parsed.get("answers", {})
    lines.append("\n" + "-" * 54)
    lines.append("QUESTIONS OF THE DAY (+ STUDY ANSWERS):")
    for key in ("EOD", "IOD", "QOD", "SOP", "WOD"):
        q_val = q.get(key, "N/A")
        if key == "WOD" and q_val == "N/A":
            continue
        ans_val = a.get(key) or "Not in QOD bank yet"
        lines.append(f"\n• {key}: {q_val}\n  ↳ ANS: {ans_val}")

    lines.append("\n" + "=" * 54)
    lines.append(f"Attached: {filename}  |  Open Direct CNATRA Link: {pdf_url}")
    if weekend_through_dt:
        lines.append(
            f"Attached: {weekend_pdf_filename(weekend_through_dt)}  |  "
            f"Open Direct CNATRA Link: {cnatra_pdf_url(weekend_through_dt.strftime('%Y-%m-%d'))}"
        )
    if SIGNUP_FORM_URL:
        lines.append(f"Manage Subscription (Sign Up / Update / Unsubscribe): {SIGNUP_FORM_URL}")
    lines.append(f"Bot Contact: {GMAIL_USER}")
    lines.append(f"Created by ENS Hagemaster  |  GitHub: {GITHUB_REPO_URL}")
    return "\n".join(lines)


def build_html_body(
    target_dt: datetime,
    parsed: dict,
    is_update: bool,
    filename: str,
    slot_date_str: str | None = None,
    date_warning: str | None = None,
    weekend_through_dt: datetime | None = None,
) -> str:
    date_str = target_dt.strftime("%A, %B %d, %Y")
    if weekend_through_dt:
        date_str = f"{target_dt.strftime('%A, %b %d')} – {weekend_through_dt.strftime('%A, %b %d, %Y')}"
    pdf_url = (
        f"https://www.cnatra.navy.mil/scheds/TW6/SQ-VT-10/"
        f"!{slot_date_str or target_dt.strftime('%Y-%m-%d')}!VT-10!Frontpage.pdf"
    )
    is_weekend = target_dt.weekday() >= 5
    status_tag = determine_schedule_status(parsed, is_weekend)
    has_events = status_tag not in UNSCHEDULED_STATUSES

    # Dynamic Header Gradient & Badge Colors based on schedule status
    if status_tag in ("WATCH", "STANDBY"):
        header_bg = "#78350f"
        header_grad = "linear-gradient(135deg, #451a03 0%, #92400e 55%, #b45309 100%)"
        sub_color = "#fde68a"
        badge_bg, badge_fg, badge_text = "#fef3c7", "#78350f", status_tag
    elif has_events:
        header_bg = "#004d2c"
        header_grad = "linear-gradient(135deg, #032b19 0%, #005a32 55%, #0d9488 100%)"
        sub_color = "#a7f3d0"
        badge_bg, badge_fg, badge_text = "#ffffff", "#005a32", status_tag
    elif is_weekend:
        header_bg = "#1e293b"
        header_grad = "linear-gradient(135deg, #063b22 0%, #0f172a 45%, #334155 100%)"
        sub_color = "#cbd5e1"
        badge_bg, badge_fg, badge_text = "#e2e8f0", "#0f172a", "WEEKEND OFF"
    elif status_tag == "UNSCHEDULED":
        header_bg = "#1e293b"
        header_grad = "linear-gradient(135deg, #063b22 0%, #1e293b 50%, #475569 100%)"
        sub_color = "#cbd5e1"
        badge_bg, badge_fg, badge_text = "#e2e8f0", "#1e293b", "UNSCHEDULED"
    else:
        header_bg = "#78350f"
        header_grad = "linear-gradient(135deg, #043921 0%, #78350f 50%, #d97706 100%)"
        sub_color = "#fde68a"
        badge_bg, badge_fg, badge_text = "#fef3c7", "#92400e", "PHONE MUSTER"

    update_banner = ""
    if is_update:
        update_banner = """
        <div style="background-color:#fef2f2; border-left:4px solid #dc2626; padding:12px 16px; margin-bottom:16px; border-radius:6px; color:#991b1b; font-size:14px; font-weight:600;">
          SCHEDULE UPDATE DETECTED — A revised PDF was posted to CNATRA and your schedule changed.
        </div>
        """

    if date_warning:
        update_banner = f"""
        <div style="background-color:#fffbeb; border-left:4px solid #d97706; padding:12px 16px; margin-bottom:16px; border-radius:6px; color:#92400e; font-size:14px; font-weight:600;">
          ⚠️ DATE CHECK — {html.escape(date_warning)}
        </div>
        """ + update_banner

    cards_html = []

    if not has_events:
        if is_weekend:
            cards_html.append(f"""
            <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; padding:20px; text-align:center; color:#334155;">
              <div style="font-size:16px; font-weight:700; margin-bottom:4px;">Unscheduled — {'Whole Weekend' if weekend_through_dt else 'Weekend'}</div>
              <div style="font-size:14px; color:#64748b;">No events found for <b>{html.escape(parsed['student_name'])}</b>{' on Saturday or Sunday' if weekend_through_dt else ''}. Enjoy your weekend!</div>
            </div>
            """)
        elif status_tag == "UNSCHEDULED":
            cards_html.append(f"""
            <div style="background:#f8fafc; border:1px solid #e2e8f0; border-left:5px solid #475569; border-radius:8px; padding:18px; color:#334155;">
              <div style="font-size:16px; font-weight:700; margin-bottom:4px;">Unscheduled</div>
              <div style="font-size:14px; color:#64748b;">No events found for <b>{html.escape(parsed['student_name'])}</b>. See the schedule notes in the attached PDF.</div>
            </div>
            """)
        else:
            cards_html.append("""
            <div style="background:#fffbeb; border:1px solid #fde68a; border-left:5px solid #d97706; border-radius:8px; padding:18px; color:#92400e;">
              <div style="font-size:16px; font-weight:700; margin-bottom:6px;">Unscheduled — Phone Muster Required</div>
              <div style="font-size:14px; line-height:1.5;">
                Muster window: <b>0700–0800</b><br>
                ASDO Phone: <a href="tel:8504524669" style="color:#b45309; font-weight:700; text-decoration:underline;">850-452-4669</a>
              </div>
            </div>
            """)

    if not has_events and parsed.get("unscheduled_tasking"):
        items = "".join(
            f'<li style="margin:4px 0;">{html.escape(t)}</li>' for t in parsed["unscheduled_tasking"]
        )
        cards_html.append(f"""
        <div style="background:#fff7ed; border:1px solid #fed7aa; border-left:5px solid #ea580c; border-radius:8px; padding:14px 18px; margin-top:12px; color:#9a3412;">
          <div style="font-size:15px; font-weight:700; margin-bottom:4px;">Tasking for All Unscheduled Students</div>
          <ul style="margin:0; padding-left:18px; font-size:14px; line-height:1.45;">{items}</ul>
        </div>
        """)

    for f in parsed["flights_and_sims"]:
        if "event" not in f:
            cards_html.append(f"<div style='padding:12px; background:#f1f5f9; border-radius:6px; margin-bottom:12px;'>{html.escape(f['raw'])}</div>")
            continue

        is_sim = f.get("is_sim", False)
        card_icon = "🖥️" if is_sim else "✈️"
        type_label = "SIMULATOR" if is_sim else "FLIGHT"
        card_head_bg = "linear-gradient(135deg, #1e1b4b 0%, #312e81 100%)" if is_sim else "linear-gradient(135deg, #042f1d 0%, #005a32 100%)"
        card_head_fallback = "#1e1b4b" if is_sim else "#005a32"
        pill_bg = "#4f46e5" if is_sim else "#15803d"
        start_label = "Sim Start" if is_sim else "Takeoff"
        end_label = "Sim End" if is_sim else "Land"

        remarks_style = (
            "background:#fef9c3; color:#854d0e; padding:3px 8px; border-radius:4px; font-weight:700; display:inline-block;"
            if f["remarks"] != "None"
            else "color:#64748b;"
        )

        cards_html.append(f"""
        <div style="border:1px solid #cbd5e1; border-radius:10px; overflow:hidden; margin-bottom:16px; background:#ffffff; box-shadow:0 1px 3px rgba(0,0,0,0.04);">
          <div style="background-color:{card_head_fallback}; background-image:{card_head_bg}; color:#ffffff; padding:12px 16px;">
            <table width="100%" cellpadding="0" cellspacing="0" border="0">
              <tr>
                <td style="color:#ffffff; font-size:17px; font-weight:800; letter-spacing:0.3px;">
                  {card_icon} {html.escape(f['event'])}
                  <span style="font-size:10px; font-weight:700; opacity:0.8; margin-left:6px; text-transform:uppercase; letter-spacing:0.6px;">{type_label}</span>
                </td>
                <td align="right">
                  <span style="background:{pill_bg}; color:#ffffff; padding:4px 10px; border-radius:999px; font-size:12px; font-weight:700;">
                    {html.escape(f['device'])}
                  </span>
                </td>
              </tr>
            </table>
          </div>

          <table width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#f1f5f9; border-bottom:1px solid #e2e8f0; text-align:center;">
            <tr>
              <td width="33%" style="padding:10px 4px; border-right:1px solid #e2e8f0;">
                <div style="font-size:10px; font-weight:700; color:#64748b; text-transform:uppercase; letter-spacing:0.5px;">Brief</div>
                <div style="font-size:17px; font-weight:800; color:#0f172a; margin-top:2px;">{html.escape(f['brief'])}</div>
              </td>
              <td width="34%" style="padding:10px 4px; border-right:1px solid #e2e8f0;">
                <div style="font-size:10px; font-weight:700; color:#64748b; text-transform:uppercase; letter-spacing:0.5px;">{start_label}</div>
                <div style="font-size:17px; font-weight:800; color:#0f172a; margin-top:2px;">{html.escape(f['to'])}</div>
              </td>
              <td width="33%" style="padding:10px 4px;">
                <div style="font-size:10px; font-weight:700; color:#64748b; text-transform:uppercase; letter-spacing:0.5px;">{end_label}</div>
                <div style="font-size:17px; font-weight:800; color:#0f172a; margin-top:2px;">{html.escape(f['land'])}</div>
              </td>
            </tr>
          </table>

          <table width="100%" cellpadding="8" cellspacing="0" border="0" style="padding:8px 12px; font-size:14px;">
            <tr>
              <td width="32%" style="color:#64748b; font-weight:600; border-bottom:1px solid #f1f5f9;">Instructor</td>
              <td style="color:#0f172a; font-weight:700; border-bottom:1px solid #f1f5f9;">{html.escape(f['instructor'])}</td>
            </tr>
            <tr>
              <td style="color:#64748b; font-weight:600; border-bottom:1px solid #f1f5f9;">Student</td>
              <td style="color:#334155; border-bottom:1px solid #f1f5f9;">{html.escape(f['student'])}</td>
            </tr>
            <tr>
              <td style="color:#64748b; font-weight:600; border-bottom:1px solid #f1f5f9;">Duration</td>
              <td style="color:#334155; border-bottom:1px solid #f1f5f9;">{html.escape(f['hours'])} hrs</td>
            </tr>
            <tr>
              <td style="color:#64748b; font-weight:600;">Remarks</td>
              <td><span style="{remarks_style}">{html.escape(f['remarks'])}</span></td>
            </tr>
          </table>
        </div>
        """)

    for w in parsed["watches"]:
        is_standby = w["watch_type"] == "STANDBY"
        card_kind = "STANDBY" if is_standby else "DUTY / WATCH"
        type_label = "Standby" if is_standby else "Watch / Duty"
        others_label = "Also on Standby" if is_standby else "Co-Watch / Relief"
        cards_html.append(f"""
        <div style="border:1px solid #fcd34d; border-radius:10px; overflow:hidden; margin-bottom:16px; background:#ffffff; box-shadow:0 1px 3px rgba(0,0,0,0.04);">
          <div style="background-color:#78350f; background-image:linear-gradient(135deg, #451a03 0%, #92400e 60%, #b45309 100%); color:#ffffff; padding:12px 16px;">
            <table width="100%" cellpadding="0" cellspacing="0" border="0">
              <tr>
                <td style="color:#ffffff; font-size:17px; font-weight:800; letter-spacing:0.3px;">
                  🛡️ {html.escape(w['watch_type'])}
                  <span style="font-size:10px; font-weight:700; opacity:0.85; margin-left:6px; text-transform:uppercase; letter-spacing:0.6px;">{card_kind}</span>
                </td>
                <td align="right">
                  <span style="background:#d97706; color:#ffffff; padding:4px 10px; border-radius:999px; font-size:12px; font-weight:700;">
                    {html.escape(w['location'])}
                  </span>
                </td>
              </tr>
            </table>
          </div>

          <table width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#fffbeb; border-bottom:1px solid #fde68a; text-align:center;">
            <tr>
              <td width="50%" style="padding:10px 4px; border-right:1px solid #fde68a;">
                <div style="font-size:10px; font-weight:700; color:#92400e; text-transform:uppercase; letter-spacing:0.5px;">{'Report' if is_standby else 'Report / Start'}</div>
                <div style="font-size:17px; font-weight:800; color:#451a03; margin-top:2px;">{html.escape(w['start'])}</div>
              </td>
              <td width="50%" style="padding:10px 4px;">
                <div style="font-size:10px; font-weight:700; color:#92400e; text-transform:uppercase; letter-spacing:0.5px;">{'Released' if is_standby else 'Relief / End'}</div>
                <div style="font-size:17px; font-weight:800; color:#451a03; margin-top:2px;">{html.escape(w['end'])}</div>
              </td>
            </tr>
          </table>

          <table width="100%" cellpadding="8" cellspacing="0" border="0" style="padding:8px 12px; font-size:14px;">
            <tr>
              <td width="32%" style="color:#64748b; font-weight:600; border-bottom:1px solid #f1f5f9;">{type_label}</td>
              <td style="color:#0f172a; font-weight:800; border-bottom:1px solid #f1f5f9;">{html.escape(w['watch_type'])} ({html.escape(w['time'])})</td>
            </tr>
            <tr>
              <td style="color:#64748b; font-weight:600; border-bottom:1px solid #f1f5f9;">Assigned</td>
              <td style="color:#0f172a; font-weight:700; border-bottom:1px solid #f1f5f9;">{html.escape(w['student'])}</td>
            </tr>
            <tr>
              <td style="color:#64748b; font-weight:600; border-bottom:1px solid #f1f5f9;">{others_label}</td>
              <td style="color:#334155; border-bottom:1px solid #f1f5f9;">{html.escape(w['other_personnel'])}</td>
            </tr>
            <tr>
              <td style="color:#64748b; font-weight:600;">Schedule Line</td>
              <td style="color:#475569; font-size:12.5px; font-family:monospace;">{html.escape(w['raw'])}</td>
            </tr>
          </table>
        </div>
        """)

    ground_classes, cais = split_cai_events(parsed["ground_events"])
    for g in ground_classes:
        if "event" not in g:
            cards_html.append(f"<div style='padding:12px; background:#f1f5f9; border-radius:6px; margin-bottom:12px;'>{html.escape(g['raw'])}</div>")
            continue

        cards_html.append(f"""
        <div style="border:1px solid #cbd5e1; border-radius:10px; overflow:hidden; margin-bottom:16px; background:#ffffff;">
          <div style="background-color:#0f766e; background-image:linear-gradient(135deg, #134e4a 0%, #0f766e 100%); color:#ffffff; padding:12px 16px;">
            <table width="100%" cellpadding="0" cellspacing="0" border="0">
              <tr>
                <td style="color:#ffffff; font-size:17px; font-weight:800;">
                  🎓 {html.escape(g['event'])}
                  <span style="font-size:10px; font-weight:700; opacity:0.8; margin-left:6px; text-transform:uppercase; letter-spacing:0.6px;">GROUND</span>
                </td>
                <td align="right">
                  <span style="background:#0d9488; color:#ffffff; padding:4px 10px; border-radius:999px; font-size:12px; font-weight:700; white-space:nowrap;">
                    {html.escape(g['location'])}
                  </span>
                </td>
              </tr>
            </table>
          </div>
          <table width="100%" cellpadding="8" cellspacing="0" border="0" style="padding:8px 12px; font-size:14px;">
            <tr>
              <td width="32%" style="color:#64748b; font-weight:600; border-bottom:1px solid #f1f5f9;">Time</td>
              <td style="color:#0f172a; font-weight:800; border-bottom:1px solid #f1f5f9;">{html.escape(g['time'])}</td>
            </tr>
            {f"""<tr>
              <td style="color:#64748b; font-weight:600; border-bottom:1px solid #f1f5f9;">Type</td>
              <td style="color:#0f172a; font-weight:700; border-bottom:1px solid #f1f5f9;">{html.escape(g['category'])}</td>
            </tr>""" if g.get("category") else ""}
            <tr>
              <td style="color:#64748b; font-weight:600; border-bottom:1px solid #f1f5f9;">Location</td>
              <td style="color:#0f172a; font-weight:700; border-bottom:1px solid #f1f5f9;">{html.escape(g['location'])}</td>
            </tr>
            <tr>
              <td style="color:#64748b; font-weight:600; border-bottom:1px solid #f1f5f9;">Instructor</td>
              <td style="color:#0f172a; font-weight:700; border-bottom:1px solid #f1f5f9;">{html.escape(g['instructor'])}</td>
            </tr>
            <tr>
              <td style="color:#64748b; font-weight:600;">Remarks</td>
              <td style="color:#334155;">{html.escape(g['remarks'])}</td>
            </tr>
          </table>
        </div>
        """)

    if cais:
        cai_rows = "".join(
            f"""<tr>
              <td style="color:#0f172a; font-weight:700; padding:5px 4px; border-bottom:1px solid #f1f5f9;">{html.escape(c['event'])}</td>
              <td style="color:#334155; padding:5px 4px; border-bottom:1px solid #f1f5f9;">{html.escape(c['time'])}</td>
              <td style="color:#64748b; padding:5px 4px; border-bottom:1px solid #f1f5f9;">{html.escape(c['location'])}</td>
            </tr>"""
            for c in cais
        )
        cards_html.append(f"""
        <div style="border:1px solid #e2e8f0; border-radius:10px; margin-bottom:16px; background:#f8fafc; padding:10px 14px;">
          <div style="font-size:14px; font-weight:800; color:#334155;">
            💻 CAIs ({len(cais)})
            <span style="font-size:12px; font-weight:600; color:#64748b; margin-left:6px;">computer-aided instruction · {html.escape(cai_time_span(cais))}</span>
          </div>
          <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:6px; font-size:13px;">
            {cai_rows}
          </table>
        </div>
        """)

    for d in parsed["duties_and_notes"]:
        cards_html.append(f"""
        <div style="background:#fff7ed; border:1px solid #fed7aa; border-left:4px solid #ea580c; border-radius:8px; padding:12px 16px; margin-bottom:12px; font-size:14px; color:#9a3412;">
          <b>Schedule Note:</b> {html.escape(d)}
        </div>
        """)

    # Questions of the Day + Answers Table
    q = parsed["questions"]
    a = parsed.get("answers", {})
    q_rows = ""
    badge_specs = [
        ("EOD", "#dc2626"),
        ("IOD", "#2563eb"),
        ("QOD", "#7c3aed"),
        ("SOP", "#0d9488"),
        ("WOD", "#475569"),
    ]

    for key, badge_color in badge_specs:
        raw_q = q.get(key, "N/A")
        if key == "WOD" and raw_q == "N/A":
            continue

        val = html.escape(raw_q)
        raw_ans = a.get(key)

        if raw_ans:
            ans_formatted = html.escape(raw_ans).replace("\n", "<br>")
            ans_html = f"""
            <div style="margin-top:6px; padding:8px 10px; background:#ecfdf5; border-left:3px solid #10b981; border-radius:4px; color:#065f46; font-size:12.5px; line-height:1.45;">
              <b>Answer:</b> {ans_formatted}
            </div>
            """
        else:
            ans_html = """
            <div style="margin-top:4px; font-size:11.5px; color:#94a3b8; font-style:italic;">
              Answer not found in qod_bank.json
            </div>
            """

        q_rows += f"""
        <tr>
          <td width="55" valign="top" style="padding:12px 8px 12px 12px; border-bottom:1px solid #e2e8f0;">
            <span style="background:{badge_color}; color:#ffffff; font-size:11px; font-weight:800; padding:3px 7px; border-radius:4px; display:inline-block;">{key}</span>
          </td>
          <td valign="top" style="padding:12px 12px 12px 4px; border-bottom:1px solid #e2e8f0; color:#0f172a; font-size:13px; line-height:1.45;">
            <div style="font-weight:700;">{val}</div>
            {ans_html}
          </td>
        </tr>
        """

    checkerboard_html = build_checkered_strip_html()

    form_links_html = ""
    if SIGNUP_FORM_URL:
        safe_form_url = html.escape(SIGNUP_FORM_URL)
        form_links_html = f"""
        <div style="margin-top:10px; padding-top:10px; border-top:1px dashed #e2e8f0;">
          <a href="{safe_form_url}" style="color:#005a32; text-decoration:underline; font-weight:700;">
            Manage Subscription (Sign Up / Update / Unsubscribe)
          </a>
        </div>
        """

    return f"""
    <!DOCTYPE html>
    <html>
      <body style="margin:0; padding:12px; background-color:#f1f5f9; font-family:-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;">
        <div style="max-width:600px; margin:0 auto; background:#ffffff; border-radius:12px; overflow:hidden; border:1px solid #cbd5e1; box-shadow:0 4px 12px rgba(15,23,42,0.06);">

          <!-- VT-10 Green & White Checkered Top Border -->
          {checkerboard_html}

          <!-- Dynamic Gradient Header Banner -->
          <div style="background-color:{header_bg}; background-image:{header_grad}; padding:20px; color:#ffffff; border-top:2px solid #022c22;">
            <table width="100%" cellpadding="0" cellspacing="0" border="0">
              <tr>
                <td>
                  <div style="font-size:11px; text-transform:uppercase; letter-spacing:1.2px; color:{sub_color}; font-weight:800;">
                    VT-10 Wildcats • {html.escape(parsed['student_name'])}
                  </div>
                  <div style="font-size:20px; font-weight:800; margin-top:4px; color:#ffffff;">
                    {html.escape(date_str)}
                  </div>
                </td>
                <td align="right" valign="top">
                  <span style="background:{badge_bg}; color:{badge_fg}; font-size:11px; font-weight:800; padding:6px 11px; border-radius:6px; display:inline-block; white-space:nowrap; box-shadow:0 1px 2px rgba(0,0,0,0.15);">
                    {badge_text}
                  </span>
                </td>
              </tr>
            </table>
          </div>

          <!-- Main Content -->
          <div style="padding:20px;">
            {update_banner}
            {''.join(cards_html)}

            <!-- Questions of the Day -->
            <div style="margin-top:24px;">
              <div style="font-size:12px; font-weight:800; text-transform:uppercase; letter-spacing:0.8px; color:#475569; margin-bottom:8px;">
                Questions of the Day &amp; Study Answers
              </div>
              <table width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; overflow:hidden;">
                {q_rows}
              </table>
            </div>

            <!-- Footer -->
            <div style="margin-top:22px; padding-top:14px; border-top:1px solid #e2e8f0; font-size:12px; color:#64748b; text-align:center; line-height:1.6;">
              <div>
                Attached: <b>{html.escape(filename)}</b> &nbsp;|&nbsp;
                <a href="{pdf_url}" style="color:#005a32; text-decoration:none; font-weight:700;">Open Direct CNATRA Link ↗</a>
              </div>
              {f"""<div>
                Attached: <b>{html.escape(weekend_pdf_filename(weekend_through_dt))}</b> &nbsp;|&nbsp;
                <a href="{cnatra_pdf_url(weekend_through_dt.strftime('%Y-%m-%d'))}" style="color:#005a32; text-decoration:none; font-weight:700;">Open Direct CNATRA Link ↗</a>
              </div>""" if weekend_through_dt else ""}
              {form_links_html}
              <div style="margin-top:8px; font-size:11.5px; color:#94a3b8;">
                Bot Contact: <a href="mailto:{html.escape(GMAIL_USER)}" style="color:#64748b; text-decoration:none;">{html.escape(GMAIL_USER)}</a>
                &nbsp;&bull;&nbsp;
                Created by <b>ENS Hagemaster</b> (<a href="{GITHUB_REPO_URL}" style="color:#005a32; text-decoration:none; font-weight:600;">GitHub Repo ↗</a>)
              </div>
            </div>
          </div>

        </div>
      </body>
    </html>
    """

def build_diagnostic_recap_email(
    now: datetime,
    target_dt: datetime,
    pdf_hash: str,
    pdf_size_bytes: int,
    page_count: int,
    is_update: bool,
    extracted_pdf: dict,
    roster_diag: dict,
    delivery_results: list[dict],
    date_warning: str | None = None,
) -> tuple[str, str, str]:
    date_code = target_dt.strftime("%Y-%m-%d")
    date_pretty = target_dt.strftime("%a %m/%d/%Y")

    sent_count = sum(1 for r in delivery_results if r["sent"])
    failed_count = sum(1 for r in delivery_results if r["error"])
    skipped_count = sum(1 for r in delivery_results if r.get("skipped_unchanged"))
    held_count = sum(1 for r in delivery_results if r.get("held"))
    unsent_count = len(delivery_results) - sent_count - failed_count - skipped_count - held_count
    scheduled_count = sum(
        1 for r in delivery_results if r["status_tag"] not in UNSCHEDULED_STATUSES
    )

    q = extracted_pdf["questions"]
    a = extracted_pdf["answers"]
    active_q_keys = [k for k in ("EOD", "IOD", "QOD", "SOP", "WOD") if q.get(k, "N/A") != "N/A"]
    matched_q_count = sum(1 for k in active_q_keys if a.get(k))
    missing_q_keys = [k for k in active_q_keys if not a.get(k)]
    muster_lines = extracted_pdf.get("muster_lines", [])
    muster_summary = (
        f"Required — note found: {muster_lines[0]}" if muster_lines
        else "Not mentioned in schedule notes (unscheduled weekday students shown as UNSCHEDULED)"
    )

    subject = (
        f"[DIAGNOSTIC] {'[DATE MISMATCH] ' if date_warning else ''}"
        f"VT-10 SkedBot Recap ({target_dt.strftime('%a %m/%d')}): "
        f"{sent_count}/{len(delivery_results)} Sent"
        f"{f' ({skipped_count} Unchanged)' if skipped_count else ''}"
        f"{f' ({held_count} Held for Sunday)' if held_count else ''}"
        f" | {scheduled_count} Active Events/Watch"
    )

    plain_lines = [
        f"VT-10 SkedBot System Diagnostic & Recap — {date_pretty}",
        "=" * 60,
        f"Run Timestamp:    {now.strftime('%Y-%m-%d %H:%M:%S %Z')}",
        f"Schedule Date:    {date_code} ({'REVISED PDF UPDATE' if is_update else 'Initial Release'})",
        f"PDF SHA-256:      {pdf_hash[:16]}... ({pdf_size_bytes / 1024:.1f} KB, {page_count} pages)",
        f"Roster CSV Sync:  {'OK' if roster_diag['csv_fetch_ok'] else 'FALLBACK/WARNING'} "
        f"({roster_diag['active_count']} active, {roster_diag['unsubscribed_count']} unsubscribed)",
        f"Delivery Totals:  {sent_count} Sent, {skipped_count} Unchanged (skipped), "
        f"{held_count} Held for Sunday, {unsent_count} Unsent, {failed_count} Failed",
        f"QOD Bank Matches: {matched_q_count}/{len(active_q_keys)} matched "
        f"{'(Missing: ' + ', '.join(missing_q_keys) + ')' if missing_q_keys else '(100%)'}",
        *[
            f"  {k} not in bank. Closest bank question (NOT used): {extracted_pdf.get('closest_bank_q', {}).get(k) or 'none similar'}"
            for k in missing_q_keys
        ],
        f"Phone Muster:     {muster_summary}",
        f"Date Check:       {('MISMATCH — ' + date_warning) if date_warning else 'OK (PDF date matches URL slot)'}",
        "\nRECIPIENT BREAKDOWN:",
        "-" * 60,
    ]
    for r in delivery_results:
        display_name = (
            f"{r['last_name']}, {r['first_name']}"
            if r.get("first_name")
            else r["last_name"]
        )
        if r["sent"]:
            smtp_status = "SENT OK" + (f" ({r['note']})" if r.get("note") else "")
        elif r.get("held"):
            smtp_status = "HELD (waiting for Sunday's PDF to send one weekend email)"
        elif r["error"]:
            smtp_status = f"ERROR: {r['error']}"
        elif r.get("skipped_unchanged"):
            smtp_status = "SKIPPED (UNCHANGED FROM PREVIOUS PDF)"
        else:
            smtp_status = "UNSENT (DIAGNOSTIC ONLY)"
            if r.get("unchanged"):
                smtp_status += " — unchanged from previous PDF"

        plain_lines.append(
            f"• {display_name} ({r['email']}): {r['status_tag']} | "
            f"{r['summary']} | {smtp_status}"
        )

    rows_html = ""
    for r in delivery_results:
        if "WATCH" in r["status_tag"] or "STANDBY" in r["status_tag"]:
            status_badge_color = "#b45309"
        elif r["status_tag"] == "SCHEDULED":
            status_badge_color = "#16a34a"
        else:
            status_badge_color = "#64748b"

        if r["sent"]:
            deliv_badge = f'<span style="color:#15803d; font-weight:700;">✓ Sent{html.escape(" (" + r["note"] + ")") if r.get("note") else ""}</span>'
        elif r.get("held"):
            deliv_badge = '<span style="color:#7c3aed; font-weight:700;">⏸ Held for Sunday</span>'
        elif r["error"]:
            deliv_badge = f'<span style="color:#dc2626; font-weight:700;">✗ {html.escape(str(r["error"]))}</span>'
        elif r.get("skipped_unchanged"):
            deliv_badge = '<span style="color:#0369a1; font-weight:700;">= Unchanged (skipped)</span>'
        elif r.get("unchanged"):
            deliv_badge = '<span style="color:#64748b; font-weight:700;">— Unsent (unchanged)</span>'
        else:
            deliv_badge = '<span style="color:#64748b; font-weight:700;">— Unsent</span>'

        display_name = (
            f"{r['last_name']}, {r['first_name']}"
            if r.get("first_name")
            else r["last_name"]
        )
        rows_html += f"""
        <tr>
          <td style="padding:8px 10px; border-bottom:1px solid #e2e8f0; font-weight:700; color:#0f172a;">
            {html.escape(display_name)}
          </td>
          <td style="padding:8px 10px; border-bottom:1px solid #e2e8f0; color:#475569; font-size:12px;">
            {html.escape(r['email'])}
          </td>
          <td style="padding:8px 10px; border-bottom:1px solid #e2e8f0;">
            <span style="background:{status_badge_color}; color:#ffffff; font-size:10px; font-weight:800; padding:2px 6px; border-radius:4px;">
              {html.escape(r['status_tag'])}
            </span>
          </td>
          <td style="padding:8px 10px; border-bottom:1px solid #e2e8f0; color:#334155; font-size:12.5px;">
            {html.escape(r['summary'])}
          </td>
          <td style="padding:8px 10px; border-bottom:1px solid #e2e8f0; font-size:12.5px;">
            {deliv_badge}
          </td>
        </tr>
        """

    q_diag_rows = ""
    for k in active_q_keys:
        matched = bool(a.get(k))
        status_pill = (
            '<span style="color:#15803d; font-weight:700;">✓ Matched</span>'
            if matched
            else '<span style="color:#d97706; font-weight:700;">⚠️ Missing in qod_bank.json</span>'
        )
        closest = None if matched else extracted_pdf.get("closest_bank_q", {}).get(k)
        if closest:
            status_pill += (
                f'<div style="margin-top:4px; color:#64748b; font-size:11px;">Closest bank question '
                f'(not used): {html.escape(closest)}</div>'
            )
        q_diag_rows += f"""
        <tr>
          <td style="padding:6px 10px; border-bottom:1px solid #e2e8f0; font-weight:700; width:50px;">{k}</td>
          <td style="padding:6px 10px; border-bottom:1px solid #e2e8f0; font-size:12px; color:#334155;">{html.escape(q.get(k, ''))}</td>
          <td style="padding:6px 10px; border-bottom:1px solid #e2e8f0; font-size:12px; width:150px;">{status_pill}</td>
        </tr>
        """

    html_body = f"""
    <!DOCTYPE html>
    <html>
      <body style="margin:0; padding:14px; background:#f1f5f9; font-family:-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;">
        <div style="max-width:680px; margin:0 auto; background:#ffffff; border:1px solid #cbd5e1; border-radius:10px; overflow:hidden;">
          <div style="background:#0f172a; color:#ffffff; padding:16px 20px;">
            <div style="font-size:11px; text-transform:uppercase; letter-spacing:1px; color:#38bdf8; font-weight:700;">
              VT-10 SkedBot • System Diagnostic &amp; Daily Recap
            </div>
            <div style="font-size:18px; font-weight:800; margin-top:4px;">
              Schedule Target: {html.escape(date_pretty)} ({'Revised Update' if is_update else 'Initial Release'})
            </div>
          </div>
          {f'<div style="background:#fffbeb; border-bottom:2px solid #d97706; color:#92400e; padding:10px 20px; font-size:13px; font-weight:700;">⚠️ DATE MISMATCH — {html.escape(date_warning)}</div>' if date_warning else ''}

          <div style="padding:18px 20px;">
            <table width="100%" cellpadding="6" cellspacing="0" border="0" style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; font-size:13px; margin-bottom:18px;">
              <tr>
                <td width="30%" style="color:#64748b; font-weight:600;">Run Timestamp</td>
                <td style="color:#0f172a; font-weight:700;">{html.escape(now.strftime('%Y-%m-%d %H:%M:%S %Z'))}</td>
              </tr>
              <tr>
                <td style="color:#64748b; font-weight:600;">PDF Integrity</td>
                <td style="color:#0f172a; font-family:monospace; font-size:12px;">
                  SHA256: {pdf_hash[:20]}... ({pdf_size_bytes / 1024:.1f} KB • {page_count} pages)
                </td>
              </tr>
              <tr>
                <td style="color:#64748b; font-weight:600;">Google Sheet Roster</td>
                <td style="color:#0f172a;">
                  <b>{'✓ Synced' if roster_diag['csv_fetch_ok'] else '⚠️ Fallback/Error'}</b> —
                  {roster_diag['active_count']} active subscribers ({roster_diag['raw_rows_processed']} form rows, {roster_diag['unsubscribed_count']} unsubscribed)
                  {f"<br><span style='color:#dc2626;'>Error: {html.escape(str(roster_diag['error']))}</span>" if roster_diag['error'] else ""}
                </td>
              </tr>
              <tr>
                <td style="color:#64748b; font-weight:600;">Phone Muster</td>
                <td style="color:#0f172a;">{html.escape(muster_summary)}</td>
              </tr>
              <tr>
                <td style="color:#64748b; font-weight:600;">Delivery Totals</td>
                <td style="color:#0f172a;">
                  <b>{sent_count} Sent</b>, {skipped_count} Unchanged (skipped), {held_count} Held, {unsent_count} Unsent, {failed_count} Failed &nbsp;|&nbsp;
                  <b>{scheduled_count} Active Events/Watch</b>, {len(delivery_results) - scheduled_count} Unscheduled
                </td>
              </tr>
            </table>

            <div style="font-size:12px; font-weight:800; text-transform:uppercase; color:#475569; margin-bottom:6px;">
              Recipient Distribution Log ({len(delivery_results)})
            </div>
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border:1px solid #e2e8f0; border-radius:8px; overflow:hidden; margin-bottom:18px;">
              <tr style="background:#f1f5f9; font-size:11px; text-transform:uppercase; color:#475569; text-align:left;">
                <th style="padding:8px 10px;">Student</th>
                <th style="padding:8px 10px;">Email</th>
                <th style="padding:8px 10px;">Status</th>
                <th style="padding:8px 10px;">Parsed Events</th>
                <th style="padding:8px 10px;">SMTP</th>
              </tr>
              {rows_html}
            </table>

            <div style="font-size:12px; font-weight:800; text-transform:uppercase; color:#475569; margin-bottom:6px;">
              QOD / WOD Bank Coverage ({matched_q_count}/{len(active_q_keys)} Matched)
            </div>
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border:1px solid #e2e8f0; border-radius:8px; overflow:hidden;">
              {q_diag_rows}
            </table>
          </div>
        </div>
      </body>
    </html>
    """
    return subject, "\n".join(plain_lines), html_body


def build_email_message(
    recipient_email: str,
    subject: str,
    plain_body: str,
    html_body: str,
    pdf_bytes: bytes | None = None,
    filename: str | None = None,
    extra_attachments: list[tuple[bytes, str]] = (),
) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = GMAIL_USER
    msg["To"] = recipient_email

    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")
    if pdf_bytes and filename:
        msg.add_attachment(
            pdf_bytes,
            maintype="application",
            subtype="pdf",
            filename=filename,
        )
    for extra_bytes, extra_name in extra_attachments:
        msg.add_attachment(extra_bytes, maintype="application", subtype="pdf", filename=extra_name)
    return msg


def summarize_student_events(parsed: dict) -> str:
    parts = []
    for f in parsed["flights_and_sims"]:
        label = "Sim" if f.get("is_sim") else "Flt"
        parts.append(f"{label}:{f.get('event', 'EVT')}")
    for w in parsed["watches"]:
        parts.append(f"Watch:{w.get('watch_type', 'DUTY')}")
    ground_classes, cais = split_cai_events(parsed["ground_events"])
    for g in ground_classes:
        parts.append(f"Gnd:{g.get('event', 'GND')}")
    if cais:
        parts.append(f"CAI x{len(cais)}")
    for _ in parsed["duties_and_notes"]:
        parts.append("Note")
    if parsed["leave_tad"]:
        parts.append("LEAVE/TAD")
    if parts:
        return ", ".join(parts)
    return "Unscheduled + tasking" if parsed.get("unscheduled_tasking") else "Unscheduled"


def main():
    now = datetime.now(TZ)
    state = load_state()
    qod_bank = load_qod_bank()
    state_modified = False

    is_manual_test = bool(os.getenv("TEST_DATE", "").strip())
    force_diagnostic = os.getenv("FORCE_DIAGNOSTIC", "false").strip().lower() in ("true", "1", "yes")

    # Fetch the live Google Sheet CSV whenever in normal mode OR force_diagnostic mode
    roster, roster_diag = load_roster(is_manual_test and not force_diagnostic)
    if roster_diag["error"]:
        # Retry on the next run rather than email a partial roster
        print("Aborting run: roster could not be loaded. Nothing sent, state unchanged.")
        sys.exit(1)
    target_dates = get_target_dates(now)

    print(f"Current Central Time: {now.strftime('%Y-%m-%d %H:%M %Z')}")
    if force_diagnostic:
        print("Mode: FORCE DIAGNOSTIC (Dry-run roster & PDF check -> SkedBot Inbox ONLY)")
    elif is_manual_test:
        print("Mode: TEST MODE (Single student preview -> SkedBot Inbox ONLY)")
    else:
        print("Mode: LIVE NORMAL MODE")

    print(f"Target dates to check: {[d.strftime('%Y-%m-%d') for d in target_dates]}")
    print(f"Active recipients: {len(roster)} subscribed student(s)")

    diagnostic_sent = False
    run_had_errors = False

    # Fetch every slot up front so a misfiled PDF can be checked against the slot it
    # actually belongs in before anything is emailed.
    fetched = []
    slots_with_pdf = set()
    for slot_dt in target_dates:
        slot_str = slot_dt.strftime("%Y-%m-%d")
        pdf_bytes = fetch_valid_pdf(slot_str)
        if pdf_bytes is None:
            continue
        slots_with_pdf.add(slot_str)

        # CUI / FOUO CHECK: a marked PDF is never emailed to students (or attached anywhere).
        # Only the SkedBot inbox gets a text-only alert, once per marked PDF.
        markings = find_control_markings(pdf_bytes)
        if markings:
            pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()
            print(f"[{slot_str}] HOLD: PDF carries a handling marking ({', '.join(markings)}). Not emailing it to anyone.")
            slot_entry = state.get(slot_str)
            slot_entry = dict(slot_entry) if isinstance(slot_entry, dict) else (
                {"pdf_hash": slot_entry, "students": {}} if isinstance(slot_entry, str) else {}
            )
            live = not is_manual_test and not force_diagnostic
            if live and slot_entry.get("marked_hash") == pdf_hash:
                print(f"[{slot_str}] Marked PDF already reported. Skipping.")
                continue
            try:
                with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
                    smtp.login(GMAIL_USER, GMAIL_APP_PASSWORD)
                    smtp.send_message(build_marking_alert_email(slot_str, markings))
                print(f"[{slot_str}] Sent marking alert to SkedBot inbox.")
                diagnostic_sent = True
                if live:
                    slot_entry["marked_hash"] = pdf_hash
                    state[slot_str] = slot_entry
                    state_modified = True
            except Exception as e:
                run_had_errors = True
                print(f"[{slot_str}] ERROR sending marking alert: {type(e).__name__}")
            continue

        fetched.append((slot_dt, pdf_bytes))

    jobs = []
    for slot_dt, pdf_bytes in fetched:
        slot_str = slot_dt.strftime("%Y-%m-%d")
        pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()

        # SANITY CHECK: does the date printed on the schedule match the URL slot it was posted in?
        # Schedulers have uploaded e.g. Monday's schedule into Saturday's slot; in that case the
        # schedule is sent as the day printed on it, with a warning.
        target_dt = slot_dt
        date_warning = None
        printed_dt = extract_schedule_date(pdf_bytes)
        if printed_dt is None:
            print(f"[{slot_str}] WARNING: could not read the schedule date from the PDF; trusting the URL slot.")
        elif printed_dt.date() != slot_dt.date():
            printed_str = printed_dt.strftime("%Y-%m-%d")
            slot_entry = state.get(slot_str)
            if isinstance(slot_entry, dict) and pdf_hash == slot_entry.get("misfiled_hash") \
                    and not is_manual_test and not force_diagnostic:
                print(f"[{slot_str}] Misfiled {printed_str} schedule already handled. Skipping.")
                continue
            print(f"[{slot_str}] DATE MISMATCH: PDF in the {slot_dt.strftime('%a %m/%d')} slot is "
                  f"dated {printed_dt.strftime('%a %m/%d')}.")
            if printed_str in slots_with_pdf:
                # The correct slot has its own PDF this run; that one is authoritative.
                print(f"[{slot_str}] The {printed_str} slot has its own PDF; ignoring the misfiled copy.")
                continue
            if printed_dt.date() < now.date():
                print(f"[{slot_str}] Misfiled schedule is for a past date ({printed_str}); not emailing it.")
                continue
            target_dt = printed_dt
            date_warning = (
                f"This schedule was posted in CNATRA's slot for "
                f"{slot_dt.strftime('%A, %b %d')}, but the PDF itself is dated "
                f"{printed_dt.strftime('%A, %b %d')}. It is being sent as "
                f"{printed_dt.strftime('%A, %b %d')}. The schedule for "
                f"{slot_dt.strftime('%A, %b %d')} may be missing or not yet posted. "
                f"Verify on CNATRA before relying on it."
            )

        date_str = target_dt.strftime("%Y-%m-%d")
        previous_hash, prev_fingerprints = get_date_state(state, date_str)

        date_entry = state.get(date_str)
        held_since = date_entry.get("held_since") if isinstance(date_entry, dict) else None
        reprocess = previous_hash == pdf_hash
        # Failed attempts on THIS pdf; a revised PDF starts the count over
        send_failures = date_entry.get("send_failures", 0) if reprocess and isinstance(date_entry, dict) else 0
        retry_due = 0 < send_failures < MAX_SEND_ATTEMPTS
        if reprocess and not held_since and not retry_due and not is_manual_test and not force_diagnostic:
            print(f"[{date_str}] Already processed and unchanged (hash match). Skipping.")
            continue
        if retry_due:
            print(f"[{date_str}] Retrying students whose email failed (attempt {send_failures + 1}/{MAX_SEND_ATTEMPTS}).")

        try:
            extracted_pdf = extract_pdf_lines(pdf_bytes, qod_bank)
            is_weekend = target_dt.weekday() >= 5
            students = {}
            for student in roster:
                parsed = parse_student_schedule(extracted_pdf, student["last_name"], student.get("first_name", ""))
                skey = student_state_key(student["last_name"], student.get("first_name", ""))
                fingerprint = student_schedule_fingerprint(parsed)
                students[skey] = {
                    "parsed": parsed,
                    "status_tag": determine_schedule_status(parsed, is_weekend),
                    "fingerprint": fingerprint,
                    # No prior fingerprint (new subscriber, failed send, legacy state) -> treated as changed
                    "unchanged": prev_fingerprints.get(skey) == fingerprint,
                }
        except Exception as e:
            # One unparseable PDF shouldn't stop the other dates from going out
            run_had_errors = True
            print(f"[{date_str}] ERROR parsing PDF: {type(e).__name__}: {e}")
            continue
        jobs.append({
            "slot_str": slot_str,
            "target_dt": target_dt,
            "date_str": date_str,
            "pdf_bytes": pdf_bytes,
            "pdf_hash": pdf_hash,
            "extracted_pdf": extracted_pdf,
            "is_update": (previous_hash is not None) and not reprocess,
            "reprocess": reprocess,
            "held_since": held_since,
            "send_failures": send_failures,
            "date_warning": date_warning,
            "filename": f"VT-10_{date_str}_Frontpage.pdf",
            "prev_fingerprints": prev_fingerprints,
            # Carry forward prior fingerprints; only overwritten after a successful send so
            # failed sends / skipped students keep comparing against what they last received.
            "new_fingerprints": dict(prev_fingerprints),
            "students": students,
            "decisions": {},        # skey -> "combine" | "hold" | "combined"
            "combined_sent": set(),  # skeys whose Sunday was delivered in Saturday's combined email
        })

    # WEEKEND COMBINING: a student unscheduled on both Saturday and Sunday gets ONE email
    # covering the whole weekend instead of two. Sunday's PDF is sometimes posted ~20 min
    # after Saturday's, so those students' Saturday email is briefly held to wait for it.
    if not is_manual_test and not force_diagnostic:
        jobs_by_date = {j["date_str"]: j for j in jobs if not j["date_warning"]}
        target_date_strs = {d.strftime("%Y-%m-%d") for d in target_dates}
        for sat_job in [j for j in jobs_by_date.values() if j["target_dt"].weekday() == 5]:
            sun_dt = sat_job["target_dt"] + timedelta(days=1)
            sun_str = sun_dt.strftime("%Y-%m-%d")
            sun_job = jobs_by_date.get(sun_str)
            sat_job["sun_job"] = sun_job
            # Only wait for a Sunday that is still expected and has never been processed
            first_held = (
                datetime.fromisoformat(sat_job["held_since"]) if sat_job["held_since"] else now
            )
            hold_deadline = min(
                first_held + timedelta(minutes=WEEKEND_HOLD_MINUTES),
                sat_job["target_dt"].replace(hour=4, minute=0),  # before Saturday's runs stop fetching it
            )
            can_hold = (
                sun_job is None
                and sun_str in target_date_strs
                and sun_str not in state
                and now < hold_deadline
            )
            for skey, sat_info in sat_job["students"].items():
                if (
                    sat_info["unchanged"] or sat_info["status_tag"] != "WEEKEND OFF"
                    or sat_info["parsed"]["unscheduled_tasking"]
                ):
                    continue
                if sun_job is not None:
                    sun_info = sun_job["students"][skey]
                    if (
                        not sun_info["unchanged"] and sun_info["status_tag"] == "WEEKEND OFF"
                        and not sun_info["parsed"]["unscheduled_tasking"]
                    ):
                        sat_job["decisions"][skey] = "combine"
                        sun_job["decisions"][skey] = "combined"
                elif can_hold:
                    sat_job["decisions"][skey] = "hold"
            if "hold" in sat_job["decisions"].values():
                sat_job["held_since"] = first_held.isoformat()
                print(f"[{sat_job['date_str']}] Holding weekend-off students until Sunday's PDF posts "
                      f"(up to {hold_deadline.strftime('%H:%M')}).")
            else:
                sat_job["held_since"] = None

    for job in jobs:
        slot_str = job["slot_str"]
        target_dt = job["target_dt"]
        date_str = job["date_str"]
        pdf_bytes = job["pdf_bytes"]
        pdf_hash = job["pdf_hash"]
        extracted_pdf = job["extracted_pdf"]
        is_update = job["is_update"]
        date_warning = job["date_warning"]
        filename = job["filename"]
        new_fingerprints = job["new_fingerprints"]
        sun_job = job.get("sun_job")
        delivery_results = []

        # Anything that fails here must NOT prevent state.json from being saved below,
        # otherwise the next run would treat the PDF as new and re-email every student.
        students_loop_completed = False
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
                smtp.login(GMAIL_USER, GMAIL_APP_PASSWORD)

                for idx, student in enumerate(roster, start=1):
                    last_name = student["last_name"]
                    first_name = student.get("first_name", "")
                    first_initial = student.get("first_initial", "")

                    skey = student_state_key(last_name, first_name)
                    info = job["students"][skey]
                    parsed = info["parsed"]
                    status_tag = info["status_tag"]
                    fingerprint = info["fingerprint"]
                    unchanged = info["unchanged"]
                    decision = job["decisions"].get(skey)

                    # Default state is UNSENT (sent: False)
                    result_entry = {
                        "last_name": last_name,
                        "first_name": first_name,
                        "first_initial": first_initial,
                        "email": student["email"],
                        "status_tag": status_tag,
                        "summary": summarize_student_events(parsed),
                        "sent": False,
                        "error": None,
                        "unchanged": unchanged,
                        "skipped_unchanged": False,
                        "held": False,
                        "note": None,
                    }

                    # In forced diagnostic mode, skip sending so "sent" remains False
                    if force_diagnostic:
                        print(f"[{date_str}] Diagnostic check ({idx}/{len(roster)}) — Status: {status_tag}")
                        delivery_results.append(result_entry)
                        continue

                    # Revised PDF but this student's info is identical to what they already got
                    if unchanged and not is_manual_test:
                        result_entry["skipped_unchanged"] = True
                        print(f"[{date_str}] Skipped ({idx}/{len(roster)}) — schedule unchanged — Status: {status_tag}")
                        delivery_results.append(result_entry)
                        continue

                    # Weekend off on Saturday; waiting to see if Sunday is off too
                    if decision == "hold":
                        result_entry["held"] = True
                        print(f"[{date_str}] Held ({idx}/{len(roster)}) — waiting for Sunday — Status: {status_tag}")
                        delivery_results.append(result_entry)
                        continue

                    # Sunday already delivered in Saturday's combined weekend email
                    if decision == "combined" and skey in job["combined_sent"]:
                        result_entry["sent"] = True
                        result_entry["note"] = "in combined weekend email"
                        new_fingerprints[skey] = fingerprint
                        print(f"[{date_str}] Covered by weekend email ({idx}/{len(roster)}) — Status: {status_tag}")
                        delivery_results.append(result_entry)
                        continue

                    combine = decision == "combine"
                    weekend_through_dt = sun_job["target_dt"] if combine else None
                    recipient_email = GMAIL_USER if is_manual_test else student["email"]
                    result_entry["email"] = recipient_email
                    # [UPDATED] only for students who actually received an earlier version
                    any_update = (is_update and skey in job["prev_fingerprints"]) or (
                        combine and sun_job["is_update"] and skey in sun_job["prev_fingerprints"]
                    )
                    prefix = "[TEST -> SkedBot Inbox] " if is_manual_test else ("[UPDATED] " if any_update else "")
                    if date_warning:
                        prefix += "[DATE CHECK] "
                    day_label = target_dt.strftime('%a %m/%d')
                    if combine:
                        day_label += f" & {weekend_through_dt.strftime('%a %m/%d')}"
                    subject = f"{prefix}VT-10 Sked ({day_label} - {last_name}): {status_tag}"

                    extra = [(sun_job["pdf_bytes"], sun_job["filename"])] if combine else []

                    try:
                        # Built inside the try: a rendering bug for one student fails only them
                        plain_body = build_plain_text_body(
                            target_dt, parsed, any_update, filename, slot_str, date_warning, weekend_through_dt
                        )
                        html_body = build_html_body(
                            target_dt, parsed, any_update, filename, slot_str, date_warning, weekend_through_dt
                        )
                        msg = build_email_message(
                            recipient_email, subject, plain_body, html_body, pdf_bytes, filename, extra
                        )
                        smtp.send_message(msg)
                        result_entry["sent"] = True  # Only flips to True after actual SMTP send
                        new_fingerprints[skey] = fingerprint
                        if combine:
                            result_entry["note"] = "combined Sat+Sun weekend email"
                            sun_job["combined_sent"].add(skey)
                            sun_job["new_fingerprints"][skey] = sun_job["students"][skey]["fingerprint"]
                        print(f"[{date_str}] Sent {'weekend ' if combine else ''}schedule email ({idx}/{len(roster)}) — Status: {status_tag}")
                    except Exception as e:
                        result_entry["error"] = str(e)  # full detail goes only to the private diagnostic email
                        # Log only the exception type: SMTP errors can echo the recipient address
                        print(f"[{date_str}] ERROR sending schedule email ({idx}/{len(roster)}): {type(e).__name__}")

                    delivery_results.append(result_entry)

                students_loop_completed = True

                # Send Diagnostic Recap to SkedBot inbox on normal daily runs OR when force_diagnostic is True.
                # Re-checks of a held Saturday that send nothing new don't need another recap.
                quiet_recheck = job["reprocess"] and not force_diagnostic and not any(r["sent"] or r["error"] for r in delivery_results)
                if (not is_manual_test or force_diagnostic) and not quiet_recheck:
                    diag_subj, diag_plain, diag_html = build_diagnostic_recap_email(
                        now=now,
                        target_dt=target_dt,
                        pdf_hash=pdf_hash,
                        pdf_size_bytes=len(pdf_bytes),
                        page_count=extracted_pdf["page_count"],
                        is_update=is_update,
                        extracted_pdf=extracted_pdf,
                        roster_diag=roster_diag,
                        delivery_results=delivery_results,
                        date_warning=date_warning,
                    )
                    if force_diagnostic:
                        diag_subj = f"[FORCED DIAGNOSTIC] {diag_subj.removeprefix('[DIAGNOSTIC] ')}"
                    diag_msg = build_email_message(
                        GMAIL_USER, diag_subj, diag_plain, diag_html, pdf_bytes, filename
                    )
                    try:
                        smtp.send_message(diag_msg)
                        diagnostic_sent = True
                        print(f"[{date_str}] Sent System Diagnostic Recap to SkedBot inbox.")
                    except Exception as e:
                        run_had_errors = True
                        print(f"[{date_str}] ERROR sending System Diagnostic Recap: {type(e).__name__}")
        except Exception as e:
            run_had_errors = True
            # Only the exception type: messages can contain recipient addresses (public log)
            print(f"[{date_str}] ERROR during email processing: {type(e).__name__}")

        # Record the PDF as processed if the student loop finished OR anyone was emailed
        # (prevents duplicates). If nothing went out at all (e.g. Gmail login failed),
        # leave it unrecorded so the next run tries again.
        any_sent = any(r["sent"] for r in delivery_results)
        if not is_manual_test and not force_diagnostic and (students_loop_completed or any_sent):
            state[date_str] = {"pdf_hash": pdf_hash, "students": new_fingerprints}
            if job["held_since"]:
                # Some students are still held: re-check this PDF next run even though its hash matches
                state[date_str]["held_since"] = job["held_since"]
            if not students_loop_completed or any(r["error"] for r in delivery_results):
                # Someone didn't get it: re-check this PDF next run (capped by MAX_SEND_ATTEMPTS).
                # Students who were sent it are "unchanged" then and won't be emailed again.
                state[date_str]["send_failures"] = job["send_failures"] + 1
            if date_warning:
                # Remember the misfiled PDF on its slot (without touching that day's real
                # record) so it isn't re-sent every run while it sits in the wrong slot.
                slot_entry = state.get(slot_str)
                slot_entry = dict(slot_entry) if isinstance(slot_entry, dict) else (
                    {"pdf_hash": slot_entry, "students": {}} if isinstance(slot_entry, str) else {}
                )
                slot_entry["misfiled_hash"] = pdf_hash
                state[slot_str] = slot_entry
            state_modified = True
        elif job["combined_sent"] and not is_manual_test and not force_diagnostic:
            # This day's own loop failed, but some students already got it in the weekend email.
            # Save their fingerprints (no pdf_hash) so the next run emails only everyone else.
            state[date_str] = {"students": new_fingerprints}
            state_modified = True

    # Fallback if force_diagnostic was triggered without a test_date and tomorrow's PDF isn't posted yet
    if force_diagnostic and not diagnostic_sent and state:
        latest_known_date = sorted(state.keys())[-1]
        print(f"[FORCE DIAGNOSTIC] Target dates not posted yet; falling back to latest known PDF ({latest_known_date}).")
        fallback_dt = datetime.strptime(latest_known_date, "%Y-%m-%d").replace(tzinfo=TZ)
        pdf_bytes = fetch_valid_pdf(latest_known_date)
        if pdf_bytes and find_control_markings(pdf_bytes):
            print(f"[{latest_known_date}] HOLD: PDF carries a handling marking; not attaching it to a diagnostic.")
        elif pdf_bytes:
            pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()
            extracted_pdf = extract_pdf_lines(pdf_bytes, qod_bank)
            filename = f"VT-10_{latest_known_date}_Frontpage.pdf"
            delivery_results = []
            for idx, student in enumerate(roster, start=1):
                parsed = parse_student_schedule(extracted_pdf, student["last_name"], student.get("first_name", ""))
                status_tag = determine_schedule_status(parsed, fallback_dt.weekday() >= 5)
                print(f"[{latest_known_date}] Diagnostic check ({idx}/{len(roster)}) — Status: {status_tag}")
                delivery_results.append({
                    "last_name": student["last_name"],
                    "first_name": student.get("first_name", ""),
                    "first_initial": student.get("first_initial", ""),
                    "email": student["email"],
                    "status_tag": status_tag,
                    "summary": summarize_student_events(parsed),
                    "sent": False,
                    "error": None,
                })
            with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
                smtp.login(GMAIL_USER, GMAIL_APP_PASSWORD)
                diag_subj, diag_plain, diag_html = build_diagnostic_recap_email(
                    now=now,
                    target_dt=fallback_dt,
                    pdf_hash=pdf_hash,
                    pdf_size_bytes=len(pdf_bytes),
                    page_count=extracted_pdf["page_count"],
                    is_update=False,
                    extracted_pdf=extracted_pdf,
                    roster_diag=roster_diag,
                    delivery_results=delivery_results,
                )
                diag_subj = f"[FORCED DIAGNOSTIC] {diag_subj.removeprefix('[DIAGNOSTIC] ')}"
                diag_msg = build_email_message(
                    GMAIL_USER, diag_subj, diag_plain, diag_html, pdf_bytes, filename
                )
                smtp.send_message(diag_msg)
                print(f"[{latest_known_date}] Sent Fallback System Diagnostic Recap to SkedBot inbox.")

    if state_modified:
        trimmed_state = dict(sorted(state.items())[-15:])
        save_state(trimmed_state)

    # Fail the Action (GitHub emails the repo owner) only AFTER state.json is saved.
    # The workflow commits state.json even when this step fails.
    if run_had_errors:
        sys.exit(1)

if __name__ == "__main__":
    main()
