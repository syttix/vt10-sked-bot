"""
One run of the bot (GitHub Actions runs it every ~20 minutes):

1. fetch    the PDFs for the dates being watched; a CUI-marked PDF only alerts the SkedBot inbox
2. plan     a job per new or changed PDF: check its printed date, parse every student's day
3. weekends a student off all weekend gets one combined Sat+Sun email (Saturday may wait for Sunday)
4. deliver  each student's email (only if their part changed), then the diagnostic recap
5. record   what was sent in state.json, so the next run sends nothing twice
"""
import hashlib
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .config import GMAIL_USER, MAX_SEND_ATTEMPTS, TZ, WEEKEND_HOLD_MINUTES, pdf_filename
from .emails import ScheduleEmail, build_html_body, build_plain_text_body
from .mail import build_email_message, build_marking_alert_email, gmail
from .pdf import SchedulePdf, extract_schedule_date, fetch_valid_pdf, find_control_markings, read_schedule_pdf
from .qod import load_qod_bank
from .recap import Delivery, build_diagnostic_recap_email
from .roster import RosterDiag, Student, load_roster
from .schedule import WEEKEND_OFF, StudentSchedule, parse_student_schedule
from .history import NameHistory, current_history, record_names
from .state import (NAME_HISTORY, date_entry, date_keys, keyed_hash, load_state, save_state,
                    schedule_fingerprint, student_key)

# How far back the first live run reads old schedules to start its name history (see history.py),
# and the most time it may spend on that (it runs after the night's emails have gone out)
BACKFILL_DAYS = 45
BACKFILL_SECONDS = 180

# Weekend decisions per student
COMBINE = "combine"    # Saturday's email covers Sunday too
COMBINED = "combined"  # Sunday: already covered by Saturday's email
HOLD = "hold"          # Saturday: wait for Sunday's PDF


def env_flag(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() in ("true", "1", "yes")


def get_target_dates(now: datetime) -> list[datetime]:
    """The schedules to look for: tomorrow; Fri -> Sat, Sun, Mon; Sat -> Sun, Mon. Before 06:00 counts as the day before."""
    test_date = os.getenv("TEST_DATE", "").strip()
    if test_date:
        return [datetime.strptime(test_date, "%Y-%m-%d").replace(tzinfo=TZ)]
    if now.hour < 6:
        now -= timedelta(hours=6)
    days_ahead = {4: (1, 2, 3), 5: (1, 2)}.get(now.weekday(), (1,))
    return [now + timedelta(days=i) for i in days_ahead]


@dataclass
class StudentDay:
    schedule: StudentSchedule
    status_tag: str
    fingerprint: str
    unchanged: bool  # same as what they were last sent for this date


@dataclass
class Job:
    """One schedule PDF to deliver."""
    slot_str: str  # CNATRA slot the PDF was posted in
    target_dt: datetime  # the day it is for (the printed date, if it was misfiled)
    pdf_bytes: bytes
    pdf: SchedulePdf
    is_update: bool
    reprocess: bool  # same PDF as last time (re-checked for holds or failed sends)
    held_since: str | None
    send_failures: int
    date_warning: str | None
    prev_fingerprints: dict[str, str]
    students: dict[str, StudentDay]
    decisions: dict[str, str] = field(default_factory=dict)  # student key -> COMBINE / COMBINED / HOLD
    combined_sent: set[str] = field(default_factory=set)  # Sunday students already sent the weekend email
    sun_job: "Job | None" = None
    new_fingerprints: dict[str, str] = field(init=False)

    def __post_init__(self):
        # Prior fingerprints carry forward; a student's is only overwritten after a successful
        # send, so failed or skipped students keep comparing against what they last received.
        self.new_fingerprints = dict(self.prev_fingerprints)

    @property
    def date_str(self) -> str:
        return self.target_dt.strftime("%Y-%m-%d")

    @property
    def pdf_hash(self) -> str:
        return hashlib.sha256(self.pdf_bytes).hexdigest()

    @property
    def filename(self) -> str:
        return pdf_filename(self.date_str)


class Run:
    def __init__(self, now: datetime, state: dict, qod_bank: dict, roster: list[Student], roster_diag: RosterDiag,
                 manual_test: bool, force_diagnostic: bool):
        self.now, self.state, self.qod_bank = now, state, qod_bank
        self.roster, self.roster_diag = roster, roster_diag
        self.manual_test, self.force_diagnostic = manual_test, force_diagnostic
        # Live runs email the roster and record state; test and diagnostic runs only email the SkedBot inbox
        self.live = not manual_test and not force_diagnostic
        self.roster_surnames = frozenset(s.last_name for s in roster)
        self.state_modified = False
        self.had_errors = False
        self.diagnostic_sent = False

    def progress(self, idx: int) -> str:
        return f"({idx}/{len(self.roster)})"

    # ------------------------------------------------------------------ 1. fetch

    def fetch(self, target_dates: list[datetime]) -> tuple[list[tuple[datetime, bytes]], set[str]]:
        """Every slot is fetched up front so a misfiled PDF can be checked against the slot it belongs in."""
        fetched, slots_with_pdf = [], set()
        for slot_dt in target_dates:
            slot_str = slot_dt.strftime("%Y-%m-%d")
            pdf_bytes = fetch_valid_pdf(slot_str)
            if pdf_bytes is None:
                continue
            slots_with_pdf.add(slot_str)
            markings = find_control_markings(pdf_bytes)
            if markings:
                self.alert_marked(slot_str, pdf_bytes, markings)
            else:
                fetched.append((slot_dt, pdf_bytes))
        return fetched, slots_with_pdf

    def alert_marked(self, slot_str: str, pdf_bytes: bytes, markings: list[str]) -> None:
        """A CUI / FOUO marked PDF is never emailed or attached. The SkedBot inbox gets one text alert per PDF."""
        pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()
        print(f"[{slot_str}] HOLD: PDF carries a handling marking ({', '.join(markings)}). Not emailing it to anyone.")
        entry = date_entry(self.state, slot_str)
        if self.live and entry.get("marked_hash") == pdf_hash:
            print(f"[{slot_str}] Marked PDF already reported. Skipping.")
            return
        try:
            with gmail() as smtp:
                smtp.send_message(build_marking_alert_email(slot_str, markings))
            print(f"[{slot_str}] Sent marking alert to SkedBot inbox.")
            self.diagnostic_sent = True
            if self.live:
                self.state[slot_str] = {**entry, "marked_hash": pdf_hash}
                self.state_modified = True
        except Exception as e:
            self.had_errors = True
            print(f"[{slot_str}] ERROR sending marking alert: {type(e).__name__}")

    def backfill_name_history(self, before: datetime) -> None:
        """
        A live run without a backfilled name history reads the last BACKFILL_DAYS of PDFs
        (CNATRA keeps about six months), newest first, within BACKFILL_SECONDS. Until the
        history covers 14 days there is no typo matching, so this runs after delivery and
        never holds up an email; days it doesn't get to are learned from later runs.
        """
        history = current_history(self.state)
        if not self.live or (history and history.get("backfilled")):
            return
        deadline = time.monotonic() + BACKFILL_SECONDS
        read = 0
        for days_back in range(1, BACKFILL_DAYS + 1):
            if time.monotonic() > deadline:
                print(f"Name history backfill stopped at its {BACKFILL_SECONDS}s limit.")
                break
            date_str = (before - timedelta(days=days_back)).strftime("%Y-%m-%d")
            try:
                pdf_bytes = fetch_valid_pdf(date_str, quiet=True)
                if pdf_bytes and not find_control_markings(pdf_bytes):
                    record_names(self.state, read_schedule_pdf(pdf_bytes, {}), date_str)
                    read += 1
            except Exception as e:  # one bad PDF never ends the run
                print(f"[{date_str}] Skipped in name history backfill: {type(e).__name__}")
        if current_history(self.state) is None:  # nothing read and nothing sent this run
            self.state[NAME_HISTORY] = {"key": keyed_hash("check", NAME_HISTORY)}
        self.state[NAME_HISTORY]["backfilled"] = True
        self.state_modified = True
        print(f"Learned the names on {read} past schedules (last {BACKFILL_DAYS} days).")

    # ------------------------------------------------------------------ 2. plan

    def resolve_date(self, slot_dt: datetime, pdf_bytes: bytes, slots_with_pdf: set[str]):
        """
        (target date, date warning) for a PDF, or None to skip it. Schedulers have uploaded
        e.g. Monday's schedule into Saturday's slot; it is then sent as the day printed on it,
        with a warning.
        """
        slot_str = slot_dt.strftime("%Y-%m-%d")
        printed_dt = extract_schedule_date(pdf_bytes)
        if printed_dt is None:
            print(f"[{slot_str}] WARNING: could not read the schedule date from the PDF; trusting the URL slot.")
            return slot_dt, None
        if printed_dt.date() == slot_dt.date():
            return slot_dt, None

        printed_str = printed_dt.strftime("%Y-%m-%d")
        pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()
        if self.live and date_entry(self.state, slot_str).get("misfiled_hash") == pdf_hash:
            print(f"[{slot_str}] Misfiled {printed_str} schedule already handled. Skipping.")
            return None
        print(f"[{slot_str}] DATE MISMATCH: PDF in the {slot_dt.strftime('%a %m/%d')} slot is "
              f"dated {printed_dt.strftime('%a %m/%d')}.")
        if printed_str in slots_with_pdf:
            print(f"[{slot_str}] The {printed_str} slot has its own PDF; ignoring the misfiled copy.")
            return None
        if printed_dt.date() < self.now.date():
            print(f"[{slot_str}] Misfiled schedule is for a past date ({printed_str}); not emailing it.")
            return None
        slot_day, printed_day = slot_dt.strftime("%A, %b %d"), printed_dt.strftime("%A, %b %d")
        return printed_dt, (
            f"This schedule was posted in CNATRA's slot for {slot_day}, but the PDF itself is dated "
            f"{printed_day}. It is being sent as {printed_day}. The schedule for {slot_day} may be "
            f"missing or not yet posted. Verify on CNATRA before relying on it."
        )

    def plan(self, slot_dt: datetime, pdf_bytes: bytes, slots_with_pdf: set[str]) -> Job | None:
        resolved = self.resolve_date(slot_dt, pdf_bytes, slots_with_pdf)
        if resolved is None:
            return None
        target_dt, date_warning = resolved
        date_str = target_dt.strftime("%Y-%m-%d")
        pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()

        entry = date_entry(self.state, date_str)
        previous_hash = entry.get("pdf_hash")
        reprocess = previous_hash == pdf_hash
        held_since = entry.get("held_since")
        # Failed attempts on THIS pdf; a revised PDF starts the count over
        send_failures = entry.get("send_failures", 0) if reprocess else 0
        retry_due = 0 < send_failures < MAX_SEND_ATTEMPTS
        if reprocess and not held_since and not retry_due and self.live:
            print(f"[{date_str}] Already processed and unchanged (hash match). Skipping.")
            return None
        if retry_due:
            print(f"[{date_str}] Retrying students whose email failed (attempt {send_failures + 1}/{MAX_SEND_ATTEMPTS}).")

        prev_fingerprints = dict(entry.get("students", {}))
        try:
            pdf = read_schedule_pdf(pdf_bytes, self.qod_bank)
            history = NameHistory.load(self.state, date_str, pdf, self.roster_surnames)
            students = {}
            for s in self.roster:
                schedule = parse_student_schedule(pdf, s.last_name, s.first_name, history)
                key, fingerprint = student_key(s.last_name, s.first_name), schedule_fingerprint(schedule)
                students[key] = StudentDay(
                    schedule=schedule,
                    status_tag=schedule.status(target_dt.weekday() >= 5),
                    fingerprint=fingerprint,
                    # No prior fingerprint (new subscriber, failed send, legacy state) -> treated as changed
                    unchanged=prev_fingerprints.get(key) == fingerprint,
                )
        except Exception as e:
            # One unparseable PDF shouldn't stop the other dates from going out
            self.had_errors = True
            print(f"[{date_str}] ERROR parsing PDF: {type(e).__name__}: {e}")
            return None

        return Job(
            slot_str=slot_dt.strftime("%Y-%m-%d"), target_dt=target_dt, pdf_bytes=pdf_bytes, pdf=pdf,
            is_update=previous_hash is not None and not reprocess, reprocess=reprocess,
            held_since=held_since, send_failures=send_failures, date_warning=date_warning,
            prev_fingerprints=prev_fingerprints, students=students,
        )

    # ------------------------------------------------------------------ 3. weekends

    def combine_weekends(self, jobs: list[Job], target_dates: list[datetime]) -> None:
        """
        A student unscheduled on both Saturday and Sunday gets ONE email covering the whole
        weekend instead of two. Sunday's PDF is sometimes posted ~20 min after Saturday's, so
        those students' Saturday email is briefly held to wait for it.
        """
        jobs_by_date = {j.date_str: j for j in jobs if not j.date_warning}
        target_date_strs = {d.strftime("%Y-%m-%d") for d in target_dates}

        def off_all_day(day: StudentDay) -> bool:
            return not day.unchanged and day.status_tag == WEEKEND_OFF and not day.schedule.unscheduled_tasking

        for sat in [j for j in jobs_by_date.values() if j.target_dt.weekday() == 5]:
            sun_str = (sat.target_dt + timedelta(days=1)).strftime("%Y-%m-%d")
            sun = sat.sun_job = jobs_by_date.get(sun_str)
            first_held = datetime.fromisoformat(sat.held_since) if sat.held_since else self.now
            hold_deadline = min(
                first_held + timedelta(minutes=WEEKEND_HOLD_MINUTES),
                sat.target_dt.replace(hour=4, minute=0),  # before Saturday's runs stop fetching it
            )
            # Only wait for a Sunday that is still expected and has never been processed
            can_hold = sun is None and sun_str in target_date_strs and sun_str not in self.state and self.now < hold_deadline
            for key, day in sat.students.items():
                if not off_all_day(day):
                    continue
                if sun is not None:
                    if off_all_day(sun.students[key]):
                        sat.decisions[key], sun.decisions[key] = COMBINE, COMBINED
                elif can_hold:
                    sat.decisions[key] = HOLD
            if HOLD in sat.decisions.values():
                sat.held_since = first_held.isoformat()
                print(f"[{sat.date_str}] Holding weekend-off students until Sunday's PDF posts "
                      f"(up to {hold_deadline.strftime('%H:%M')}).")
            else:
                sat.held_since = None

    # ------------------------------------------------------------------ 4. deliver

    def student_email(self, job: Job, student: Student, key: str, day: StudentDay):
        """(recipient, message, combined weekend?) for one student's schedule email."""
        combine = job.decisions.get(key) == COMBINE
        sun = job.sun_job if combine else None
        # [UPDATED] only for students who actually received an earlier version
        any_update = (job.is_update and key in job.prev_fingerprints) or (
            sun is not None and sun.is_update and key in sun.prev_fingerprints
        )
        prefix = "[TEST -> SkedBot Inbox] " if self.manual_test else ("[UPDATED] " if any_update else "")
        if job.date_warning:
            prefix += "[DATE CHECK] "
        day_label = job.target_dt.strftime("%a %m/%d")
        if sun:
            day_label += f" & {sun.target_dt.strftime('%a %m/%d')}"
        subject = f"{prefix}VT-10 Sked ({day_label} - {student.last_name}): {day.status_tag}"

        email = ScheduleEmail(
            target_dt=job.target_dt, schedule=day.schedule, is_update=any_update, filename=job.filename,
            slot_date_str=job.slot_str, date_warning=job.date_warning,
            weekend_through_dt=sun.target_dt if sun else None,
        )
        attachments = [(job.pdf_bytes, job.filename)] + ([(sun.pdf_bytes, sun.filename)] if sun else [])
        to = GMAIL_USER if self.manual_test else student.email
        msg = build_email_message(to, subject, build_plain_text_body(email), build_html_body(email), attachments)
        return to, msg, sun

    def deliver(self, job: Job) -> None:
        date_str = job.date_str
        deliveries: list[Delivery] = []
        # Anything that fails here must NOT prevent state.json from being saved below,
        # otherwise the next run would treat the PDF as new and re-email every student.
        loop_completed = False
        try:
            with gmail() as smtp:
                for idx, student in enumerate(self.roster, start=1):
                    key = student_key(student.last_name, student.first_name)
                    day = job.students[key]
                    decision = job.decisions.get(key)
                    d = Delivery(student, student.email, day.status_tag, day.schedule.summary(), unchanged=day.unchanged)
                    deliveries.append(d)
                    n, status = self.progress(idx), day.status_tag

                    if self.force_diagnostic:
                        print(f"[{date_str}] Diagnostic check {n} — Status: {status}")
                    elif day.unchanged and not self.manual_test:
                        # Revised PDF but this student's info is identical to what they already got
                        d.skipped_unchanged = True
                        print(f"[{date_str}] Skipped {n} — schedule unchanged — Status: {status}")
                    elif decision == HOLD:
                        d.held = True
                        print(f"[{date_str}] Held {n} — waiting for Sunday — Status: {status}")
                    elif decision == COMBINED and key in job.combined_sent:
                        d.sent, d.note = True, "in combined weekend email"
                        job.new_fingerprints[key] = day.fingerprint
                        print(f"[{date_str}] Covered by weekend email {n} — Status: {status}")
                    else:
                        self.send_student(smtp, job, student, key, day, d, n)
                loop_completed = True
                self.send_recap(smtp, job, deliveries)
        except Exception as e:
            self.had_errors = True
            # Only the exception type: messages can contain recipient addresses (public log)
            print(f"[{date_str}] ERROR during email processing: {type(e).__name__}")
        self.record(job, deliveries, loop_completed)

    def send_student(self, smtp, job: Job, student: Student, key: str, day: StudentDay, d: Delivery, n: str) -> None:
        try:
            # Built inside the try: a rendering bug for one student fails only them
            d.email, msg, sun = self.student_email(job, student, key, day)
            smtp.send_message(msg)
            d.sent = True
            job.new_fingerprints[key] = day.fingerprint
            if sun:
                d.note = "combined Sat+Sun weekend email"
                sun.combined_sent.add(key)
                sun.new_fingerprints[key] = sun.students[key].fingerprint
            print(f"[{job.date_str}] Sent {'weekend ' if sun else ''}schedule email {n} — Status: {day.status_tag}")
        except Exception as e:
            d.error = str(e)  # full detail goes only to the private diagnostic email
            # Log only the exception type: SMTP errors can echo the recipient address
            print(f"[{job.date_str}] ERROR sending schedule email {n}: {type(e).__name__}")

    def send_recap(self, smtp, job: Job, deliveries: list[Delivery]) -> None:
        """
        Diagnostic recap to the SkedBot inbox on live runs and forced diagnostics. Re-checks
        of an already-processed PDF that send nothing new don't need another recap.
        """
        quiet_recheck = job.reprocess and not self.force_diagnostic and not any(d.sent or d.error for d in deliveries)
        if (self.manual_test and not self.force_diagnostic) or quiet_recheck:
            return
        subject, plain, html_body = build_diagnostic_recap_email(
            self.now, job.target_dt, job.pdf_bytes, job.pdf, job.is_update, self.roster_diag, deliveries, job.date_warning
        )
        msg = self.recap_message(subject, plain, html_body, job.pdf_bytes, job.filename)
        try:
            smtp.send_message(msg)
            self.diagnostic_sent = True
            print(f"[{job.date_str}] Sent System Diagnostic Recap to SkedBot inbox.")
        except Exception as e:
            self.had_errors = True
            print(f"[{job.date_str}] ERROR sending System Diagnostic Recap: {type(e).__name__}")

    def recap_message(self, subject: str, plain: str, html_body: str, pdf_bytes: bytes, filename: str):
        if self.force_diagnostic:
            subject = f"[FORCED DIAGNOSTIC] {subject.removeprefix('[DIAGNOSTIC] ')}"
        return build_email_message(GMAIL_USER, subject, plain, html_body, [(pdf_bytes, filename)])

    # ------------------------------------------------------------------ 5. record

    def record(self, job: Job, deliveries: list[Delivery], loop_completed: bool) -> None:
        """
        Records the PDF as processed if the student loop finished OR anyone was emailed
        (prevents duplicates). If nothing went out at all (e.g. Gmail login failed), it stays
        unrecorded so the next run tries again.
        """
        if not self.live:
            return
        if loop_completed or any(d.sent for d in deliveries) or job.combined_sent:
            typos = {d.schedule.student_name: d.schedule.typos for d in job.students.values() if d.schedule.typos}
            record_names(self.state, job.pdf, job.date_str, typos)
        if loop_completed or any(d.sent for d in deliveries):
            entry = {"pdf_hash": job.pdf_hash, "students": job.new_fingerprints}
            if job.held_since:
                # Some students are still held: re-check this PDF next run even though its hash matches
                entry["held_since"] = job.held_since
            if not loop_completed or any(d.error for d in deliveries):
                # Someone didn't get it: re-check this PDF next run (capped by MAX_SEND_ATTEMPTS).
                # Students who were sent it are "unchanged" then and won't be emailed again.
                entry["send_failures"] = job.send_failures + 1
            self.state[job.date_str] = entry
            if job.date_warning:
                # Remember the misfiled PDF on its slot (without touching that day's real
                # record) so it isn't re-sent every run while it sits in the wrong slot.
                self.state[job.slot_str] = {**date_entry(self.state, job.slot_str), "misfiled_hash": job.pdf_hash}
            self.state_modified = True
        elif job.combined_sent:
            # This day's own loop failed, but some students already got it in the weekend email.
            # Save their fingerprints (no pdf_hash) so the next run emails only everyone else.
            self.state[job.date_str] = {"students": job.new_fingerprints}
            self.state_modified = True

    # ------------------------------------------------------------------ forced diagnostic fallback

    def diagnostic_fallback(self) -> None:
        """A forced diagnostic when no watched date is posted yet: recap the latest PDF in state.json."""
        latest = date_keys(self.state)[-1]
        print(f"[FORCE DIAGNOSTIC] Target dates not posted yet; falling back to latest known PDF ({latest}).")
        target_dt = datetime.strptime(latest, "%Y-%m-%d").replace(tzinfo=TZ)
        pdf_bytes = fetch_valid_pdf(latest)
        if not pdf_bytes:
            return
        if find_control_markings(pdf_bytes):
            print(f"[{latest}] HOLD: PDF carries a handling marking; not attaching it to a diagnostic.")
            return
        pdf = read_schedule_pdf(pdf_bytes, self.qod_bank)
        history = NameHistory.load(self.state, latest, pdf, self.roster_surnames)
        deliveries = []
        for idx, s in enumerate(self.roster, start=1):
            schedule = parse_student_schedule(pdf, s.last_name, s.first_name, history)
            status = schedule.status(target_dt.weekday() >= 5)
            print(f"[{latest}] Diagnostic check {self.progress(idx)} — Status: {status}")
            deliveries.append(Delivery(s, s.email, status, schedule.summary()))
        with gmail() as smtp:
            recap = build_diagnostic_recap_email(self.now, target_dt, pdf_bytes, pdf, False, self.roster_diag, deliveries)
            smtp.send_message(self.recap_message(*recap, pdf_bytes, pdf_filename(latest)))
            print(f"[{latest}] Sent Fallback System Diagnostic Recap to SkedBot inbox.")


def main() -> None:
    now = datetime.now(TZ)
    state = load_state()
    qod_bank = load_qod_bank()
    manual_test = bool(os.getenv("TEST_DATE", "").strip())
    force_diagnostic = env_flag("FORCE_DIAGNOSTIC")

    # The live roster is loaded for normal runs and forced diagnostics; manual tests go to the SkedBot inbox only
    roster, roster_diag = load_roster(manual_test and not force_diagnostic)
    if roster_diag.error:
        # Retry on the next run rather than email a partial roster
        print("Aborting run: roster could not be loaded. Nothing sent, state unchanged.")
        sys.exit(1)
    target_dates = get_target_dates(now)

    print(f"Current Central Time: {now.strftime('%Y-%m-%d %H:%M %Z')}")
    if force_diagnostic:
        print("Mode: FORCE DIAGNOSTIC (Dry-run roster & PDF check -> SkedBot Inbox ONLY)")
    elif manual_test:
        print("Mode: TEST MODE (Single student preview -> SkedBot Inbox ONLY)")
    else:
        print("Mode: LIVE NORMAL MODE")
    print(f"Target dates to check: {[d.strftime('%Y-%m-%d') for d in target_dates]}")
    print(f"Active recipients: {len(roster)} subscribed student(s)")

    run = Run(now, state, qod_bank, roster, roster_diag, manual_test, force_diagnostic)
    fetched, slots_with_pdf = run.fetch(target_dates)
    jobs = [job for slot_dt, pdf_bytes in fetched if (job := run.plan(slot_dt, pdf_bytes, slots_with_pdf))]
    if run.live:
        run.combine_weekends(jobs, target_dates)
    for job in jobs:
        run.deliver(job)
    if fetched:
        run.backfill_name_history(min(target_dates))
    if force_diagnostic and not run.diagnostic_sent and date_keys(state):
        run.diagnostic_fallback()

    if run.state_modified:
        save_state(state)
    # Fail the Action (GitHub emails the repo owner) only AFTER state.json is saved.
    # The workflow commits state.json even when this step fails.
    if run.had_errors:
        sys.exit(1)
