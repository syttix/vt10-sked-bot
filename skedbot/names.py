"""
Finding a student's name on a schedule line.

CNATRA prints instructors in ALL CAPS ("STONE, T, LT", "FAIRWEATHER") and students in normal
case ("Doe, S, ENS", "Hollister"); in past PDFs no student was ever printed in all caps.
So a student who shares a surname with an instructor is never handed the instructor's lines.
"""
import re
from dataclasses import dataclass

RANKS = r"(?:CIV|ENS|LTJG|LT|LCDR|CDR|CAPT|Capt|Maj|LtCol|Col|1stLt|2ndLt|2LT|CWO\d|ctr)"
# "Lastname, F, RANK"; the first initial is sometimes left out ("Doe, ENS")
NAME_PATTERN = rf"[A-Za-z'\-]+,\s*(?:[A-Za-z\.]+,\s*)?{RANKS}\b"
# "PICK UP GEAR FOR WEEKEND OPS: Abel, Burke, Cole, Dunn"
UNTIMED_NAME_LIST_RE = re.compile(r"^[^:]*:\s*(?:[A-Z][A-Za-z'\-]+\s*,\s*)+[A-Z][A-Za-z'\-]+\s*,?$")

# Schedulers misspell students' surnames now and then ("Fernadez" for Fernandez, "Hnason"
# for Hanson: ~25 one-off typos in Jul-Dec 2026). A printed student-style word this close to
# the surname still counts, flagged to the student as a likely typo: (minimum letters, edits).
TYPO_TIERS = ((5, 1), (8, 2))
TYPO_CANDIDATE_RE = re.compile(r"\b[A-Z][a-z][A-Za-z'\-]*")


def letters_of(name: str) -> str:
    return re.sub(r"[^A-Za-z]", "", name or "")


def surname_regex(last_name: str) -> str:
    """
    Regex for a surname that ignores spaces, hyphens and apostrophes between its letters,
    so a sign-up of "Della Vance", "DellaVance" or "Della-Vance" matches whichever the PDF
    prints (and "OBrien" matches "O'Brien").
    """
    letters = letters_of(last_name)
    if not letters:
        return re.escape((last_name or "").strip())
    return r"[\s'\-]?".join(letters)


def is_bare_name_list_line(line: str) -> bool:
    """
    Lines whose names are a bare list of surnames, where the word after a comma is the next
    person, not a first name: LEAVE/TAD, timed notes ("1200-1400: FAM 0 ... Abel, Burke")
    and "TASK: Name, Name, Name" lines.
    """
    return (
        line.startswith("LEAVE/TAD:")
        or bool(re.match(r"^\d{4}-\d{4}:", line))
        or bool(UNTIMED_NAME_LIST_RE.match(line))
    )


def is_instructor_style(surname: str) -> bool:
    """ALL CAPS, allowing a "Mc"/"Mac" prefix: "STONE", "O'NEIL", "McFARLAND" (not "McKay")."""
    letters = re.sub(r"^Ma?c(?=[A-Z])", "", letters_of(surname))
    return len(letters) >= 2 and letters.isupper()


def typo_distance(a: str, b: str) -> int:
    """Edits from a to b: insert, delete or change a letter, or swap two neighbours (case-insensitive)."""
    a, b = a.lower(), b.lower()
    prev2, prev = None, list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        row = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            row[j] = min(prev[j] + 1, row[j - 1] + 1, prev[j - 1] + (a[i - 1] != b[j - 1]))
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                row[j] = min(row[j], prev2[j - 2] + 1)
        prev2, prev = prev, row
    return prev[-1]


def allowed_typos(surname: str) -> int:
    n = len(letters_of(surname))
    return max((edits for min_len, edits in TYPO_TIERS if n >= min_len), default=0)


@dataclass(frozen=True)
class Hit:
    """Where a student was found: the surname as printed, and whether it's a likely typo of theirs."""
    printed: str
    typo: bool = False


class StudentName:
    """
    One roster student's name, found in schedule text. Matches:
    - "Lastname, Firstname" / "Lastname, F" / "Lastname, F." (the initial must agree)
    - "Lastname, RANK" (schedules printed without first initials)
    - a bare "Lastname" not followed by a comma and another name ("DET ASDO Doe"), so a
      classmate with the same surname but a different first name/initial is excluded.
    In a bare list of surnames ("Abel, Burke, Cole") the word after a comma is the next
    student, so only a different single-letter initial rules a match out there.

    Failing an exact match, a likely typo of the surname matches too (see TYPO_TIERS): a
    student-style word with the same first letter that isn't just the surname with letters
    added or dropped at the end (Fish / Fisher), unless `evidence` (history.NameHistory)
    says it may be someone else. No evidence object, no typo matching.
    """

    def __init__(self, last_name: str, first_name: str = "", evidence=None):
        self.last_name = last_name
        self.first_name = first_name
        self.evidence = evidence
        surname = rf"\b{surname_regex(last_name)}\b"  # \b: "Fish" must not match "Fisher"
        first = letters_of(first_name)
        if not first:
            self._text = self._list = re.compile(surname, re.IGNORECASE)
            return
        initial = re.escape(first[0])
        self._text = re.compile(
            # "\s*," too: some names are printed with a space before the comma ("Doe , V, ENS")
            rf"{surname}(?:\s*,\s*(?:{re.escape(first)}\b|{initial}(?:\b|\.)|{RANKS}\b)|(?![,\s]+[A-Za-z]))",
            re.IGNORECASE,
        )
        self._list = re.compile(rf"{surname}(?!\s*,\s*(?!{initial}\b)[A-Za-z]\b)", re.IGNORECASE)

    def _exact(self, text: str, as_list: bool) -> re.Match | None:
        for m in (self._list if as_list else self._text).finditer(text):
            if not is_instructor_style(m.group(0).split(",")[0]):
                return m
        return None

    def _typo(self, text: str, as_list: bool) -> Hit | None:
        mine = letters_of(self.last_name).lower()
        edits = allowed_typos(mine)
        if not edits or self.evidence is None:
            return None
        initial = letters_of(self.first_name)[:1].upper()
        for m in TYPO_CANDIDATE_RE.finditer(text):
            word = letters_of(m.group(0)).lower()
            if (
                word[0] != mine[0]
                # One name extending the other is how real surnames resemble each other
                # (Fish / Fisher, Vance / Vances), not how typos look
                or word.startswith(mine) or mine.startswith(word)
                or abs(len(word) - len(mine)) > edits or typo_distance(word, mine) > edits
                or self.evidence.is_someone_else(word, mine, initial)
            ):
                continue
            # The printed spelling must fit the same context rules (initial, list or not)
            if StudentName(m.group(0), self.first_name)._exact(text, as_list):
                return Hit(m.group(0), typo=True)
        return None

    def find(self, text: str, as_list: bool = False) -> Hit | None:
        m = self._exact(text, as_list)
        if m:
            return Hit(re.split(r"\s*,", m.group(0))[0])
        return self._typo(text, as_list)

    def search(self, text: str) -> Hit | None:
        return self.find(text)

    def on_line(self, line: str) -> Hit | None:
        """Where a schedule line names this student, reading list lines as lists."""
        return self.find(line, as_list=is_bare_name_list_line(line))


def starts_with_surname(name: str, surname: str) -> bool:
    """Whether a listed name ("Dunn", "Doe, L, ENS") begins with the surname."""
    return bool(re.match(rf"{surname_regex(surname)}\b", name, re.IGNORECASE))
