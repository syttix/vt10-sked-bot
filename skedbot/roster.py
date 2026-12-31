"""Subscribers, from the sign-up form's Google Sheet (published as CSV)."""
import csv
import io
import os
from dataclasses import dataclass

import requests

from .config import DEFAULT_FIRST_NAME, DEFAULT_LAST_NAME, GMAIL_USER, ROSTER_CSV_URL


@dataclass
class Student:
    last_name: str
    first_name: str
    email: str
    is_admin: bool = False

    @property
    def first_initial(self) -> str:
        return self.first_name[:1].upper()


@dataclass
class RosterDiag:
    csv_configured: bool = bool(ROSTER_CSV_URL)
    csv_fetch_ok: bool = False
    raw_rows_processed: int = 0
    unsubscribed_count: int = 0
    active_count: int = 0
    error: str | None = None


def _column(row: dict[str, str], *keywords: str, default: str = "") -> str:
    """The first column whose (lowercased) header contains any of the keywords."""
    return next((v for k, v in row.items() if any(w in k for w in keywords)), default)


def load_roster(is_manual_test: bool) -> tuple[list[Student], RosterDiag]:
    """
    Students from the live Google Sheet CSV (ROSTER_CSV_URL). Later rows win, and an
    unsubscribe row removes a sign-up by name OR email.
    TEST SAFETY LOCK: in manual test mode the only recipient is the SkedBot inbox.
    On any error the roster is empty and diag.error is set: the caller aborts the run
    rather than email part of the roster and mark the PDF as handled.
    """
    diag = RosterDiag()

    if is_manual_test:
        print("[TEST MODE ACTIVE] Routing test schedule strictly to SkedBot inbox.")
        test_student = os.getenv("TEST_STUDENT", "").strip() or DEFAULT_LAST_NAME
        diag.active_count = 1
        return [Student(test_student, "", GMAIL_USER, is_admin=True)], diag

    if not ROSTER_CSV_URL:
        diag.active_count = 1
        return [Student(DEFAULT_LAST_NAME, DEFAULT_FIRST_NAME, GMAIL_USER, is_admin=True)], diag

    by_key: dict[str, Student] = {}
    try:
        resp = requests.get(ROSTER_CSV_URL, timeout=15)
        resp.raise_for_status()
        reader = csv.DictReader(io.StringIO(resp.text))
        headers = [h.strip().lower() for h in (reader.fieldnames or [])]
        # A 200 that isn't the sheet (e.g. a Google sign-in page) has no name/email columns
        if not any("last" in h for h in headers) or not any("mail" in h for h in headers):
            raise ValueError("roster CSV is missing its last name / email columns")
        diag.csv_fetch_ok = True
        for raw in reader:
            diag.raw_rows_processed += 1
            row = {k.strip().lower(): (v or "").strip() for k, v in raw.items() if k}
            last_name = _column(row, "last")
            first_name = _column(row, "first", "initial")
            email = _column(row, "email", "mail")
            action = _column(row, "action", "status", default="subscribe").lower()
            if not last_name or not email:
                continue
            key = f"{last_name.lower()}_{first_name.lower()}"
            if "unsub" in action or "stop" in action:
                # Match on name OR email, so a sign-up as "Cameron" can be undone as "C"
                gone = [k for k, s in by_key.items() if k == key or s.email.lower() == email.lower()]
                for k in gone:
                    del by_key[k]
                diag.unsubscribed_count += len(gone)
            else:
                by_key[key] = Student(
                    last_name, first_name, email, is_admin=last_name.lower() == DEFAULT_LAST_NAME.lower()
                )
    except Exception as e:
        diag.error = str(e)
        # Only the exception type: the message can contain the (secret) sheet URL
        print(f"ERROR: Failed to load the roster CSV: {type(e).__name__}")
        return [], diag

    diag.active_count = len(by_key)
    return list(by_key.values()), diag
