"""One student's schedule for one day, picked out of a SchedulePdf."""
import re
from dataclasses import dataclass, field

from .names import NAME_PATTERN, StudentName, starts_with_surname
from .pdf import FlightRow, GroundEvent, SchedulePdf

SIM_KEYWORDS = ("UTD", "OFT", "IFT", "VTD", "SIM", "MCS", "2B47", "2F198", "ACA")
WATCH_KEYWORDS_REGEX = (
    r"\b(ASDO|AFDO|SDO|CDO|ODO|FDO|Duty\s+Officer|SUPER|WHEELS\s+WATCH|DUTY\s+DRIVER"
    r"|Watches|STANDBY|STDBY|STBY|ADMIN\s+HOLD)\b"
)

# Status tags (email subject and header badge)
WEEKEND_OFF, PHONE_MUSTER, UNSCHEDULED, SCHEDULED = "WEEKEND OFF", "PHONE MUSTER", "UNSCHEDULED", "SCHEDULED"
UNSCHEDULED_STATUSES = (WEEKEND_OFF, PHONE_MUSTER, UNSCHEDULED)


@dataclass
class Flight:
    """A row of the Flight or Simulator table."""
    brief: str
    to: str
    land: str
    device: str
    instructor: str
    student: str
    event: str
    hours: str
    remarks: str
    is_sim: bool
    raw: str


@dataclass
class Watch:
    """A watch, duty or standby line."""
    watch_type: str
    time: str
    start: str
    end: str
    student: str
    other_personnel: str
    location: str
    raw: str

    @property
    def is_standby(self) -> bool:
        return self.watch_type == "STANDBY"


def is_simulator_event(device: str, event_code: str) -> bool:
    """Sim devices (OFT, UTD, ...) or a 1xxx-3xxx event code of 7+ characters (NAV3101)."""
    if any(k in device.upper() for k in SIM_KEYWORDS):
        return True
    event = event_code.upper()
    if len(event) >= 7 and re.search(r"[A-Z]+\d{4}", event):
        return re.search(r"\d{4}", event).group(0)[0] in "123"
    return False


def parse_flight_row(row: FlightRow) -> Flight:
    """
    BRIEF T/O  LAND CALL# INSTRUCTOR        STUDENT           EVENT   HRS REMARKS
    0600  0800 0930 KATT  STONE, L, LCDR    Doe, L, ENS       FAM4101 1.5 DD 1801
    """
    device = row["device"] or "Aircraft / Sim"
    event = row["event"].rstrip(",") or "EVENT"
    return Flight(
        brief=row["brief"], to=row["to"], land=row["land"],
        device=device,
        instructor=row["instructor"] or "N/A",
        student=row["student"],
        event=event,
        hours=row["hours"] or "N/A",
        remarks=row["remarks"] or "None",
        is_sim=is_simulator_event(device, event),
        raw=row.text,
    )


def is_watch_or_duty_line(line: str) -> bool:
    # Timed notes lines ("0700-1100: FORM BRIEFING LAB ... Hollister, Ellis") are not
    # watches unless they name one; they're shown as schedule notes instead.
    return bool(re.search(WATCH_KEYWORDS_REGEX, line, re.IGNORECASE))


def _time_window(line: str) -> tuple[str, str, str]:
    """(window, start, end) of a watch line: "0600-1800", or the first two 4-digit times."""
    m = re.search(r"(\d{4})\s*-\s*(\d{4})", line)
    times = list(m.groups()) if m else re.findall(r"\b(\d{4})\b", line)[:2]
    if len(times) == 2:
        return "-".join(times), times[0], times[1]
    if times:
        return times[0], times[0], "TBD"
    return "All Day / See PDF", "See PDF", "See PDF"


def parse_watch_or_duty_line(line: str, last_name: str, printed: str | None = None) -> Watch:
    """printed: the student's surname as the line spells it, if that differs (a typo)."""
    role = re.search(WATCH_KEYWORDS_REGEX, line, re.IGNORECASE)
    watch_type = role.group(1).upper() if role else "DUTY / WATCH"
    if watch_type in ("STBY", "STDBY"):
        watch_type = "STANDBY"

    if watch_type == "STANDBY":
        # e.g. "0800-1200: STANDBY (STUDENT READY ROOM) Quill (NAV4101) Abel, Burke, Cole, Dunn (FAM4101)"
        # Names are a bare comma-separated last-name list, with event codes in parentheses.
        after = re.split(r"\b(?:STANDBY|STDBY|STBY)\b", line, maxsplit=1, flags=re.IGNORECASE)[-1]
        loc = re.match(r"\s*\(([^)]*)\)", after)
        location = loc.group(1).strip().title() if loc else "Squadron / Ready Room"
        if loc:
            after = after[loc.end():]
        names = re.findall(r"[A-Za-z'\-]+", re.sub(r"\([^)]*\)", " ", after))
    else:
        names = [m.group(0).strip() for m in re.finditer(NAME_PATTERN, line)]
        location = "Quarterdeck / ASDO Desk" if "SDO" in watch_type else "Squadron / Ready Room"

    mine = [n for n in names if starts_with_surname(n, printed or last_name)]
    others = [n for n in names if n not in mine]
    window, start, end = _time_window(line)
    return Watch(
        watch_type=watch_type,
        time=window, start=start, end=end,
        student=mine[-1] if mine else last_name,
        other_personnel=", ".join(others) or "None listed",
        location=location,
        raw=line,
    )


@dataclass
class StudentSchedule:
    student_name: str
    first_name: str
    questions: dict[str, str]
    answers: dict[str, str | None]
    phone_muster_required: bool
    unscheduled_tasking: list[str]
    flights: list[Flight] = field(default_factory=list)
    ground_events: list[GroundEvent] = field(default_factory=list)
    watches: list[Watch] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    typos: list[str] = field(default_factory=list)  # misspellings of their surname that were matched

    def status(self, is_weekend: bool) -> str:
        """
        - Flight/Sim/Ground/Note AND Watch -> 'SCHEDULED + WATCH'; only a Watch -> 'WATCH'
        - Standby (and no real watch) -> 'STANDBY' / 'SCHEDULED + STANDBY'
        - Flight/Sim/Ground/Note -> 'SCHEDULED'
        - Nothing: weekend -> 'WEEKEND OFF'; weekday -> 'PHONE MUSTER' when the schedule
          notes call for one, else 'UNSCHEDULED'
        """
        duty = "STANDBY" if self.watches and all(w.is_standby for w in self.watches) else "WATCH"
        other = bool(self.flights or self.ground_events or self.notes)
        if self.watches:
            return f"{SCHEDULED} + {duty}" if other else duty
        if other:
            return SCHEDULED
        if is_weekend:
            return WEEKEND_OFF
        return PHONE_MUSTER if self.phone_muster_required else UNSCHEDULED

    def classes_and_cais(self) -> tuple[list[GroundEvent], list[GroundEvent]]:
        """
        Ground events split into (classes, CAIs). CAIs are self-paced modules, not classes
        with a show time, so emails list them in one compact block (a student can have 8+).
        """
        return [g for g in self.ground_events if not g.is_cai], [g for g in self.ground_events if g.is_cai]

    def summary(self) -> str:
        """One-line summary for the diagnostic recap, e.g. "Flt:FAM4101, Watch:SDO, CAI x3"."""
        classes, cais = self.classes_and_cais()
        parts = (
            [f"{'Sim' if f.is_sim else 'Flt'}:{f.event}" for f in self.flights]
            + [f"Watch:{w.watch_type}" for w in self.watches]
            + [f"Gnd:{g.event}" for g in classes]
            + ([f"CAI x{len(cais)}"] if cais else [])
            + ["Note"] * len(self.notes)
        )
        typos = f" (typo: {', '.join(self.typos)})" if self.typos else ""
        if parts:
            return ", ".join(parts) + typos
        return "Unscheduled + tasking" if self.unscheduled_tasking else "Unscheduled"


def parse_student_schedule(pdf: SchedulePdf, last_name: str, first_name: str = "", history=None) -> StudentSchedule:
    """history (history.NameHistory): evidence that turns on typo matching; None leaves it off."""
    student = StudentName(last_name, first_name, history)
    schedule = StudentSchedule(
        student_name=last_name,
        first_name=first_name,
        questions=pdf.questions,
        answers=pdf.answers,
        phone_muster_required=pdf.phone_muster_required,
        unscheduled_tasking=list(pdf.unscheduled_tasking),
    )
    typos = set()

    def found(hit):
        if hit and hit.typo:
            typos.add(hit.printed)
        return hit

    # Only the STUDENT column: instructors fly in the student seat too, and VT-10 students never solo
    schedule.flights = [parse_flight_row(row) for row in pdf.flight_rows if found(student.search(row["student"]))]
    for line in pdf.lines:
        # LEAVE/TAD lists instructors by bare last name, never students, so it's ignored:
        # matching it only flagged students who share an instructor's last name.
        hit = not line.startswith("LEAVE/TAD:") and found(student.on_line(line))
        if not hit:
            continue
        if is_watch_or_duty_line(line):
            schedule.watches.append(parse_watch_or_duty_line(line, last_name, hit.printed if hit.typo else None))
        else:
            schedule.notes.append(line)

    schedule.ground_events = sorted(
        (g for g in pdf.ground_events if found(student.search(g.persons))),
        key=lambda g: g.start,
    )
    schedule.typos = sorted(typos)
    return schedule
