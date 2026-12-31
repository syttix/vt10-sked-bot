"""Getting the front-page PDF from CNATRA and turning its layout into lines and table rows."""
import re
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property

import pymupdf
import requests
import urllib3

from .config import TZ, cnatra_pdf_url
from .names import RANKS, TYPO_CANDIDATE_RE, letters_of, typo_distance
from .qod import closest_bank_question, lookup_qod_answer, parse_questions_of_the_day

# CNATRA's DoD certificate chain doesn't verify, so certificate checks are off for it
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept": "application/pdf,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
# Handling markings that mean the PDF must not be auto-emailed to personal inboxes
CONTROL_MARKING_RES = (
    re.compile(r"\bCUI\b"),
    re.compile(r"\bFOUO\b"),
    re.compile(r"\bFOR\s+OFFICIAL\s+USE\s+ONLY\b", re.IGNORECASE),
    re.compile(r"\bCONTROLLED\s+UNCLASSIFIED\b", re.IGNORECASE),
)
SCHEDULE_DATE_RE = re.compile(
    r"\b(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),\s*(\d{1,2})-([A-Za-z]{3})-(\d{4})\b"
)
# Flight and Simulator tables: columns placed by the header row ("BRIEF T/O LAND CALL # ..."
# or "BRIEF T/O LAND SIM/DEVICE ..."); defaults are the flight table's usual left edges.
FLIGHT_COLUMNS = ("brief", "to", "land", "device", "instructor", "student", "event", "hours", "remarks")
DEFAULT_FLIGHT_COL_STARTS = (0, 69, 105, 141, 213, 298, 379, 429, 470)
TIME_CELL_RE = re.compile(r"\d{4}|TBD")
# Ground Events table columns: default left edges (PDF points), refined from the header row
GROUND_COLUMNS = ("time", "event", "location", "person", "instructor", "remarks")
GROUND_HEADER_WORDS = ("Time", "Event", "Location", "Person", "Instructor", "Remarks")
DEFAULT_GROUND_COL_STARTS = (0, 91, 161, 235, 393, 496)
GROUND_SECTION_END_RE = re.compile(r"---|^LEAVE/TAD|SCHEDULES OFFICER|^Build Report by Go's")
# A line that is nothing but names ("Xu, Yates"): the wrapped end of the list above it
NAME_LIST_RE = re.compile(r"[A-Z][A-Za-z'\-]+(?: [A-Z][A-Za-z'\-]+)?(?:\s*,\s*[A-Z][A-Za-z'\-]+(?: [A-Z][A-Za-z'\-]+)?)*,?")
# A person printed with their initial and rank, student or instructor: "Fernandez, C, ENS",
# "Crane, K ENS", "LANE, A, LCDR"
PERSON_RE = re.compile(
    rf"(?<![\w'’-])([A-Z][a-z][A-Za-z'\-]*(?: [A-Z][a-z][A-Za-z'\-]*)?|(?:Ma?c)?[A-Z][A-Z'’\-]*[A-Z])"
    rf"\s*,\s*([A-Z])\s*,?\s*{RANKS}\b"
)
ALL_UNSCHEDULED_RE = re.compile(r"\bALL\s+UNSCHEDULED\s+STUDENTS\b", re.IGNORECASE)
PHONE_MUSTER_RE = re.compile(r"\bPHONE\s+MUSTER\b", re.IGNORECASE)


def fetch_valid_pdf(date_str: str, quiet: bool = False) -> bytes | None:
    """The PDF posted in a date's slot, or None if there's no real VT-10 PDF there (quiet: no log)."""
    log = (lambda msg: None) if quiet else print
    try:
        resp = requests.get(cnatra_pdf_url(date_str), headers=BROWSER_HEADERS, timeout=25, verify=False)
    except requests.RequestException as e:
        log(f"[{date_str}] Network error reaching CNATRA: {e}")
        return None

    if resp.status_code != 200:
        log(f"[{date_str}] HTTP {resp.status_code} - Not posted yet.")
        return None

    if b"%PDF-" not in resp.content[:1024] or len(resp.content) < 2000:
        snippet = resp.text[:120].replace("\n", " ").strip()
        log(f"[{date_str}] Not a PDF yet (Server returned: {snippet!r})")
        return None

    try:
        doc = pymupdf.open(stream=resp.content, filetype="pdf")
        if doc.page_count == 0:
            return None
        first_page_text = doc[0].get_text("text")
        if "CNATRA website error" in first_page_text or "VT-10" not in first_page_text:
            log(f"[{date_str}] PDF failed VT-10 content verification.")
            return None
    except Exception as e:
        log(f"[{date_str}] Invalid PDF stream: {e}")
        return None

    return resp.content


def find_control_markings(pdf_bytes: bytes) -> list[str]:
    """CUI / FOUO handling markings in the PDF's text or metadata. A marked PDF is never emailed."""
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    text = " ".join(page.get_text("text") for page in doc)
    text += " " + " ".join(str(v) for v in (doc.metadata or {}).values() if v)
    text = re.sub(r"\s+", " ", text)
    return [
        re.sub(r"\s+", " ", m.group(0)).upper()
        for m in (pattern.search(text) for pattern in CONTROL_MARKING_RES)
        if m
    ]


def extract_schedule_date(pdf_bytes: bytes) -> datetime | None:
    """
    The date printed in the schedule header (e.g. "Thursday, 15-Oct-2026"). None if it can't
    be found or is internally inconsistent (weekday doesn't match the date), in which case
    callers trust the URL slot date.
    """
    try:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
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
    return dt if dt.strftime("%A") == weekday_name else None


def fix_mojibake(text: str) -> str:
    """Repairs UTF-8 text that was decoded as cp1252 (e.g. 'â€“' -> '–') in the CNATRA PDFs."""
    if "â" not in text and "Ã" not in text:
        return text
    try:
        return text.encode("cp1252").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text.replace("â€“", "–").replace("â€”", "—").replace("â€™", "’")


def split_columns(row: list[tuple[float, str]], columns: tuple[str, ...], starts) -> dict[str, list[str]]:
    """Each word of a row placed in the rightmost column that starts at or left of it."""
    cells = {c: [] for c in columns}
    for x, t in row:
        col = next((c for c, start in reversed(list(zip(columns, starts))) if x >= start), columns[0])
        cells[col].append(t)
    return cells


@dataclass
class FlightRow:
    """A row of the Flight or Simulator table, with cell text that wrapped onto the rows below rejoined."""
    cells: dict[str, list[str]]

    def __getitem__(self, column: str) -> str:
        return " ".join(self.cells[column])

    @property
    def text(self) -> str:
        return " ".join(self[c] for c in FLIGHT_COLUMNS if self.cells[c])

    def extend(self, cells: dict[str, list[str]]) -> None:
        for column, words in cells.items():
            self.cells[column] += words


def flight_header_starts(row: list[tuple[float, str]]) -> list[float] | None:
    """Column left edges from a "BRIEF T/O LAND ..." header row (None if it isn't one)."""
    texts = [t for _, t in row]
    if texts[:3] != ["BRIEF", "T/O", "LAND"] or "HRS" not in texts:
        return None
    x = {t: x for x, t in row}
    device = x.get("CALL", x.get("SIM/DEVICE"))
    hours = row[texts.index("HRS") - 1][0]  # "FLT HRS" / "SIM HRS"
    found = [x["T/O"], x["LAND"], device, x.get("INSTRUCTOR"), x.get("STUDENT"), x.get("EVENT"), hours, x.get("REMARKS")]
    if None in found:
        return None
    return [0] + [start - 4 for start in found]


def is_flight_row(row: list[tuple[float, str]]) -> bool:
    """Brief, takeoff and land times (or TBD) followed by the rest of the row."""
    return len(row) > 3 and all(TIME_CELL_RE.fullmatch(t) for _, t in row[:3])


@dataclass
class GroundEvent:
    time: str
    start: str
    end: str
    category: str
    event: str
    location: str
    persons: str
    instructor: str
    remarks: str

    def fingerprint_dict(self) -> dict:
        return {k: v for k, v in vars(self).items() if k != "persons"}

    @property
    def is_cai(self) -> bool:
        """Computer-aided instruction: self-paced modules, listed compactly in the emails."""
        return self.category.upper() == "CAI"


def parse_ground_table(rows: list[list[tuple[float, str]]]) -> list[GroundEvent]:
    """
    Parses the 'Ground Events' table from rows of (x0, text) words. Cells wrap onto
    several rows (student lists, long event titles) and the table can continue onto the
    next page, so each word is placed by its x-position into
    Time | Event | Location | Person | Instructor | Remarks, and wrapped rows are appended
    to the event above. Rows with only a word in the Time column (CAI, Lab, MIL, RIOT,
    Self Study...) are category headings for the events below them.
    """
    col_starts = list(DEFAULT_GROUND_COL_STARTS)
    events: list[dict] = []
    current = None
    category = ""

    for row in rows:
        texts = [t for _, t in row]
        if texts[:1] == ["Time"] and "Person" in texts:
            found = {t: x for x, t in row if t in GROUND_HEADER_WORDS}
            if all(h in found for h in GROUND_HEADER_WORDS[1:]):
                col_starts = [0] + [found[h] - 4 for h in GROUND_HEADER_WORDS[1:]]
            continue

        cells = split_columns(row, GROUND_COLUMNS, col_starts)
        time_text = " ".join(cells.pop("time"))

        if re.fullmatch(r"\d{4}-\d{4}", time_text):
            current = {"time": time_text, "category": category, **cells}
            events.append(current)
        elif time_text and not any(cells.values()):
            category = time_text
            current = None
        elif current is not None:
            for c, words in cells.items():
                current[c].extend(words)

    def text(words: list[str], default: str) -> str:
        return fix_mojibake(" ".join(words)) or default

    return [
        GroundEvent(
            time=e["time"],
            start=e["time"].split("-")[0],
            end=e["time"].split("-")[1],
            category=e["category"],
            event=text(e["event"], "Ground Event"),
            location=text(e["location"], "See PDF"),
            persons=" ".join(e["person"]),
            instructor=text(e["instructor"], "None listed"),
            remarks=text(e["remarks"], "None"),
        )
        for e in events
    ]


def strip_header_and_signature(lines: list[str], first_page: bool) -> list[str]:
    """
    Drops lines that name people but are never anyone's tasking, so a student who shares
    a surname with them doesn't get a bogus "note" on every schedule:
    - Page 1 header + Questions of the Day, up to the DUTY/WATCH table
      ("A. STONE NAS PENSACOLA, FL E. RIVERS", QOD text like "...THE WING TANKS...")
    - The signature block: "SCHEDULES OFFICER ..." and the names line under it
      ("T. STONE R. GRAY A. RIVERS" / "J.FAIRWEATHER ...")
    """
    if first_page:
        start = next((i for i, l in enumerate(lines) if l.startswith("DUTY/WATCH")), None)
        if start is None:
            start = next((i - 1 for i, l in enumerate(lines) if l.startswith("Questions:")), None)
        if start is not None:
            lines = lines[start + 1:]
    out = []
    after_signature = False
    for line in lines:
        if after_signature and re.fullmatch(r"(?:[A-Z]\.\s?[A-Za-z'\-]+\s*)+", line):
            after_signature = False
            continue
        after_signature = line.startswith("SCHEDULES OFFICER")
        if not after_signature:
            out.append(line)
    return out


def page_rows(page) -> list[list[tuple[float, str]]]:
    """The page's words as rows of (x, text), top to bottom, left to right."""
    rows: dict[int, list] = {}
    for w in page.get_text("words"):
        rows.setdefault(round(w[1] / 3.0) * 3, []).append(w)
    return [[(w[0], w[4]) for w in sorted(rows[y], key=lambda w: w[0])] for y in sorted(rows)]


@dataclass
class SchedulePdf:
    """Everything read off one schedule PDF that doesn't depend on which student is asking."""
    page_count: int
    questions: dict[str, str]
    answers: dict[str, str | None]
    closest_bank_q: dict[str, str | None]  # diagnostic hint for questions with no answer
    lines: list[str]  # every line outside the tables, header and signature removed
    flight_rows: list[FlightRow] = field(default_factory=list)
    ground_events: list[GroundEvent] = field(default_factory=list)
    muster_lines: list[str] = field(default_factory=list)
    unscheduled_tasking: list[str] = field(default_factory=list)

    @property
    def phone_muster_required(self) -> bool:
        return bool(self.muster_lines)

    @cached_property
    def words(self) -> set[str]:
        """Every capitalized word on the schedule (lowercase letters): names, mostly."""
        texts = self.lines + [r.text for r in self.flight_rows] + [
            f"{g.event} {g.location} {g.persons} {g.instructor} {g.remarks}" for g in self.ground_events]
        return {letters_of(m.group(0)).lower() for m in TYPO_CANDIDATE_RE.finditer("\n".join(texts))}

    @cached_property
    def similar_names_together(self) -> set[frozenset[str]]:
        """Pairs of similar words printed on one line ("Hanson, Hansen"): two different people."""
        pairs = set()
        for text in self.lines + [g.persons for g in self.ground_events]:
            words = {letters_of(m.group(0)).lower() for m in TYPO_CANDIDATE_RE.finditer(text)}
            pairs |= {frozenset((a, b)) for a in words for b in words
                      if a < b and a[0] == b[0] and abs(len(a) - len(b)) <= 2 and typo_distance(a, b) <= 2}
        return pairs

    @cached_property
    def initials_by_surname(self) -> dict[str, set[str]]:
        """Lowercase surname letters -> first initials printed with it anywhere on this schedule
        (instructors too: "Lane" in a typed note is LANE, A, LCDR, not a typo of Laine)."""
        found: dict[str, set[str]] = {}
        texts = self.lines + [r.text for r in self.flight_rows] + [g.persons for g in self.ground_events]
        for m in PERSON_RE.finditer("\n".join(texts)):
            found.setdefault(letters_of(m.group(1)).lower(), set()).add(m.group(2))
        return found


def read_schedule_pdf(pdf_bytes: bytes, qod_bank: dict) -> SchedulePdf:
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    pages_text = [page.get_text("text") for page in doc]

    questions = parse_questions_of_the_day(pages_text[0]) if pages_text else {}
    answers = {key: lookup_qod_answer(key, q, qod_bank) for key, q in questions.items()}
    closest = {
        key: closest_bank_question(key, q, qod_bank)
        for key, q in questions.items()
        if q != "N/A" and not answers[key]
    }

    lines: list[str] = []
    flight_rows: list[FlightRow] = []
    ground_rows = []
    in_ground = False
    first_page = True
    flight_starts = DEFAULT_FLIGHT_COL_STARTS
    for page, page_text in zip(doc, pages_text):
        if "Build Report by Go's" in page_text:
            continue
        page_lines: list[str] = []
        current = None  # the flight/sim row that cells wrapping onto the next row belong to
        for row in page_rows(page):
            line = " ".join(t for _, t in row)
            # The Ground Events table is parsed by column (parse_ground_table): its cells wrap
            # onto several rows, which line-by-line parsing can't tell apart.
            if line == "Ground Events":
                in_ground = True
                continue
            if in_ground and not GROUND_SECTION_END_RE.search(line):
                ground_rows.append(row)
                continue
            in_ground = False
            # Flight/Sim tables are read by column too. A long student name, event or remark
            # wraps onto the row below in its own column ("Della Vance, F," / "ENS"),
            # so those words are put back into the cells they belong to.
            if is_flight_row(row):
                current = FlightRow(split_columns(row, FLIGHT_COLUMNS, flight_starts))
                flight_rows.append(current)
                continue
            if current and row[0][0] >= flight_starts[FLIGHT_COLUMNS.index("student")]:
                current.extend(split_columns(row, FLIGHT_COLUMNS, flight_starts))
                continue
            current = None
            flight_starts = flight_header_starts(row) or flight_starts
            if page_lines and page_lines[-1].endswith(",") and NAME_LIST_RE.fullmatch(line):
                # "1200-1400: FAM 0 (WILDCAT LOUNGE) STONE, Abel, ..., Vance," / "Xu, Yates"
                page_lines[-1] += " " + line
            else:
                page_lines.append(line)
        lines += strip_header_and_signature(page_lines, first_page)
        first_page = False

    # Phone muster is only shown for unscheduled weekday students when the schedule
    # notes actually call for it (some days unscheduled students have other tasking).
    # Expected note: "0700-0800: PHONE MUSTER (ASDO 850-452-4669) ALL UNSCHEDULED STUDENTS"
    for_unscheduled = [l for l in lines if ALL_UNSCHEDULED_RE.search(l)]
    muster = [l for l in for_unscheduled if PHONE_MUSTER_RE.search(l)]
    return SchedulePdf(
        page_count=doc.page_count,
        questions=questions,
        answers=answers,
        closest_bank_q=closest,
        lines=lines,
        flight_rows=flight_rows,
        ground_events=parse_ground_table(ground_rows),
        muster_lines=muster,
        # Other taskings for unscheduled students ("0800-1000: FOD WALKDOWN (FLIGHT LINE)
        # All unscheduled students")
        unscheduled_tasking=[l for l in for_unscheduled if l not in muster],
    )
