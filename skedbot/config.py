"""Settings from the environment, read once at import. Refuses to run without a safe state key."""
import os
import sys
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Chicago")
STATE_FILE = "state.json"
QOD_BANK_FILE = "qod_bank.json"
GITHUB_REPO_URL = "https://github.com/syttix/vt10-sked-bot"

DEFAULT_LAST_NAME = os.getenv("STUDENT_LAST_NAME", "Hagemaster")
DEFAULT_FIRST_NAME = os.getenv("STUDENT_FIRST_NAME", "Cameron")
GMAIL_USER = os.environ["GMAIL_USER"].strip()
GMAIL_APP_PASSWORD = os.environ["GMAIL_APP_PASSWORD"].strip()
ROSTER_CSV_URL = os.getenv("ROSTER_CSV_URL", "").strip()
SIGNUP_FORM_URL = os.getenv("SIGNUP_FORM_URL", "").strip()

# How long to hold a weekend-off student's Saturday email waiting for Sunday's PDF
# (CNATRA has posted Sunday up to ~20 min after Saturday), to send one combined email.
WEEKEND_HOLD_MINUTES = 90
# Runs in a row that re-check an already-processed PDF because some student's email failed
# (or the run died mid-roster). Capped so a dead address doesn't retry all night.
MAX_SEND_ATTEMPTS = 4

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


def cnatra_pdf_url(date_str: str) -> str:
    return f"https://www.cnatra.navy.mil/scheds/TW6/SQ-VT-10/!{date_str}!VT-10!Frontpage.pdf"


def pdf_filename(date_str: str) -> str:
    return f"VT-10_{date_str}_Frontpage.pdf"
