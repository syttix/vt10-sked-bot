"""
state.json: what was already sent, per schedule date. It is committed to a public repo, so
everything that could identify a student is a keyed hash.

    "2026-12-07": {
        "pdf_hash": sha256 of the PDF last processed for this date,
        "students": {student key: fingerprint of the schedule they were last sent},
        "held_since": ISO time Saturday emails started waiting for Sunday (optional),
        "send_failures": failed runs on this pdf_hash (optional),
        "marked_hash": a CUI-marked PDF already reported for this slot (optional),
        "misfiled_hash": another day's PDF already sent from this slot (optional),
    }

Very old entries are just the pdf_hash string. "name_history" is described in history.py.
"""
import hashlib
import hmac
import json
import re
from dataclasses import asdict

from .config import STATE_FILE, STATE_HMAC_KEY

KEEP_DATES = 15
NAME_HISTORY = "name_history"
DATE_KEY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def date_keys(state: dict) -> list[str]:
    return sorted(k for k in state if DATE_KEY_RE.fullmatch(k))


def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    """Writes state.json keeping only the newest KEEP_DATES dates (and the name history)."""
    trimmed = {k: state[k] for k in date_keys(state)[-KEEP_DATES:]}
    if NAME_HISTORY in state:
        trimmed[NAME_HISTORY] = state[NAME_HISTORY]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(trimmed, f, indent=2, sort_keys=True)


def date_entry(state: dict, date_str: str) -> dict:
    """A copy of a date's entry, with the legacy bare-hash format upgraded."""
    entry = state.get(date_str)
    if isinstance(entry, str):
        return {"pdf_hash": entry, "students": {}}
    return dict(entry) if isinstance(entry, dict) else {}


def keyed_hash(kind: str, value: str) -> str:
    return hmac.new(STATE_HMAC_KEY, f"{kind}:{value}".encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def student_key(last_name: str, first_name: str) -> str:
    return keyed_hash("student", f"{last_name.strip().lower()}_{(first_name or '').strip().lower()}")


def schedule_fingerprint(schedule) -> str:
    """
    Hash of only the student-specific parts of a StudentSchedule (the Questions of the Day
    are shared by everyone). The key names are those of the original dict format, so
    fingerprints already in state.json stay comparable.
    """
    relevant = {
        "flights_and_sims": [asdict(f) for f in schedule.flights],
        "ground_events": [g.fingerprint_dict() for g in schedule.ground_events],
        "watches": [asdict(w) for w in schedule.watches],
        "duties_and_notes": schedule.notes,
        "leave_tad": False,  # retired field, kept so fingerprints don't change
    }
    # For unscheduled students the phone-muster note decides their status, so it counts as theirs
    if not any(relevant.values()):
        relevant["phone_muster_required"] = schedule.phone_muster_required
        # Added only when present, so days without such lines keep their old fingerprints
        if schedule.unscheduled_tasking:
            relevant["unscheduled_tasking"] = schedule.unscheduled_tasking
    # Keyed so the public value can't be matched against fingerprints computed from the PDF
    return keyed_hash("schedule", json.dumps(relevant, sort_keys=True, ensure_ascii=False))
