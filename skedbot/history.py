"""
What SkedBot remembers about the names on recent schedules, so a misspelled student name
("Fernadez") can still reach its student while a classmate with a similar name never does for
long. Kept in state.json under "name_history", every word a keyed hash (the file is public):

    "key":      a check value of the HMAC key (a new key makes every hash useless: start over)
    "since":    the first schedule date in the history
    "words":    {word: [last date seen, days seen]}
    "initials": {word + initial: last date}   a word printed as a person, "Walder, M, ENS"
    "together": {pair of similar words: last date}   both on one line, so two different people
    "typos":    {student surname + word: [dates]}   matched as that student's typo
    "backfilled": true once the first live run has read the past schedules

A spelling counts as a student's typo until there is evidence it is someone else: it was
printed with a different initial, or on the same line as the student's name, or it is an
everyday word on the schedules. A real classmate always leaves that evidence sooner or later;
until then MAX_TYPO_DAYS caps how often they can be mistaken for the student.
"""
import string
from datetime import date, timedelta

from .names import letters_of
from .state import NAME_HISTORY as KEY, keyed_hash
WINDOW_DAYS = 60
MIN_HISTORY_DAYS = 14  # no typo matching until the history is at least this long
COMMON_WORD_DAYS = 10  # typos never repeat this often (most are one-offs, the worst 4 days)
MAX_TYPO_DAYS = 3  # the most days one spelling can be flagged as one student's typo


def current_history(state: dict) -> dict | None:
    """The name history, or None if there is none made with the current HMAC key."""
    h = state.get(KEY)
    return h if isinstance(h, dict) and h.get("key") == keyed_hash("check", KEY) else None


def _days_before(entry, today: str) -> int:
    """Days recorded before today, from a [last date, days] entry."""
    if not entry:
        return 0
    last, days = entry
    return days - (last == today)


class NameHistory:
    """Evidence, as of one schedule date, that a spelling is a real person and not a typo."""

    def __init__(self, history: dict, date_str: str, pdf, roster_surnames=()):
        self.history, self.today, self.pdf = history, date_str, pdf
        self.roster = {letters_of(n).lower() for n in roster_surnames}

    @classmethod
    def load(cls, state: dict, date_str: str, pdf, roster_surnames=()) -> "NameHistory | None":
        """None (typo matching off) until the history covers MIN_HISTORY_DAYS."""
        history = current_history(state) or {}
        since = history.get("since", date_str)
        if (date.fromisoformat(date_str) - date.fromisoformat(since)).days < MIN_HISTORY_DAYS:
            return None
        return cls(history, date_str, pdf, roster_surnames)

    def is_someone_else(self, word: str, surname: str, initial: str) -> bool:
        """Whether `word` (lowercase letters) may be another person than the student `surname`."""
        h = self.history
        printed_today = self.pdf.initials_by_surname.get(word, set())
        return (
            word in self.roster
            or bool(printed_today - {initial})
            or any(keyed_hash("initial", word + i) in h.get("initials", {})
                   for i in string.ascii_uppercase if i != initial)
            or frozenset((word, surname)) in self.pdf.similar_names_together
            or keyed_hash("together", _pair(word, surname)) in h.get("together", {})
            or _days_before(h.get("words", {}).get(keyed_hash("word", word)), self.today) >= COMMON_WORD_DAYS
            or len(set(h.get("typos", {}).get(keyed_hash("typo", f"{surname}:{word}"), [])) - {self.today}) >= MAX_TYPO_DAYS
        )


def _pair(a: str, b: str) -> str:
    return ":".join(sorted((a, b)))


def _bump(table: dict, key: str, date_str: str) -> None:
    last, days = table.get(key, (None, 0))
    table[key] = [max(last or date_str, date_str), days + (last != date_str)]


def record_names(state: dict, pdf, date_str: str, typos: dict[str, list[str]] | None = None) -> None:
    """Adds one schedule to the history. typos: student surname -> spellings matched as theirs."""
    h = current_history(state) or {"key": keyed_hash("check", KEY)}
    state[KEY] = h
    h["since"] = min(h.get("since", date_str), date_str)
    words, initials = h.setdefault("words", {}), h.setdefault("initials", {})
    together, typo_days = h.setdefault("together", {}), h.setdefault("typos", {})
    for word in pdf.words:
        _bump(words, keyed_hash("word", word), date_str)
    for word, letters in pdf.initials_by_surname.items():
        for i in letters:
            initials[keyed_hash("initial", word + i)] = max(initials.get(keyed_hash("initial", word + i), date_str), date_str)
    for a, b in map(tuple, pdf.similar_names_together):
        key = keyed_hash("together", _pair(a, b))
        together[key] = max(together.get(key, date_str), date_str)
    for surname, spellings in (typos or {}).items():
        for word in spellings:
            dates = typo_days.setdefault(keyed_hash("typo", f"{letters_of(surname).lower()}:{letters_of(word).lower()}"), [])
            if date_str not in dates:  # a revised PDF of a day already counted isn't another day
                dates.append(date_str)
                dates.sort()

    def last_seen(v) -> str:
        return v if isinstance(v, str) else max(x for x in v if isinstance(x, str))
    newest = max([date_str] + [last_seen(v) for t in (words, initials, together, typo_days) for v in t.values()])
    cutoff = (date.fromisoformat(newest) - timedelta(days=WINDOW_DAYS)).isoformat()
    for table in (words, initials, together):
        for key in [k for k, v in table.items() if last_seen(v) < cutoff]:
            del table[key]
    for key in list(typo_days):
        typo_days[key] = [d for d in typo_days[key] if d >= cutoff]
        if not typo_days[key]:
            del typo_days[key]
