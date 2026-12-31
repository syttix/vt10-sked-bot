"""Questions of the Day: reading them off page 1, and finding their answers in qod_bank.json."""
import json
import re
from difflib import SequenceMatcher

from .config import QOD_BANK_FILE

QOD_KEYS = ("EOD", "IOD", "QOD", "SOP", "WOD")

STOPWORDS = frozenset(
    "A AN THE OF IS ARE AND OR FOR WITH AT BY BE WHAT WHEN WHICH HOW WHO WHERE "
    "SHALL MUST MAY CAN DOES DO IF THIS THAT AS IT ITS FROM".split()
)  # TO / ON / IN are kept: "FLAPS TO", "PMU ON" mean something
# Different spellings of the same word, so "PMU FAILURE" finds "PMU FAIL" and "MIN FUEL"
# finds "MINIMUM FUEL". Only exact same-meaning forms belong here.
WORD_FORMS = {
    "FAILURE": "FAIL", "FAILURES": "FAIL", "FAILED": "FAIL",
    "MINIMUM": "MIN", "MAXIMUM": "MAX",
}
# Phrases with no meaning of their own ("WEATHER REQUIREMENTS WITH REGARD TO FILING")
FILLER_PHRASES_RE = re.compile(r"\b(?:WITH|IN) REGARDS? TO\b|\bREGARDING\b")
# Words that flip a question's meaning; never allowed to be the one differing word
CRITICAL_WORDS = frozenset(
    "NOT NO NEVER MIN MAX ABOVE BELOW BEFORE AFTER PRIOR DURING LEFT RIGHT "
    "ON OFF IN OUT TO FAIL EMERGENCY LOW HIGH".split()
)
# Near-match: long questions may differ by one ordinary word (a bank entry worded slightly
# differently from the PDF). Tested leave-one-out over the bank with zero wrong answers.
NEAR_MATCH_MIN_WORDS = 5
# Publication names in a question ("OPNAVINST 3710", "CNAF M 3710.7"), not part of what's asked
PUB_WORD_RE = re.compile(r"^(?:\w*INST|OPNAV\w*|CNAF|NATOPS|FTI)$")
# Trailing reference tags: "(TRARONTENINST 3710.1)", "(APPROACH PLATE LEGEND)". Parentheticals
# that change the question, like "(SUFFICIENT RUNWAY REMAINING STRAIGHT AHEAD)", are kept.
REF_TAG_RE = re.compile(r"\s*\((?=[^()]*(?:INST|NATOPS|FTI|OPNAV|CNAF|LEGEND|PLATE|\d))[^()]*\)\s*$", re.IGNORECASE)


def load_qod_bank() -> dict:
    try:
        with open(QOD_BANK_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as e:
        print(f"Warning: Failed to parse {QOD_BANK_FILE}: {e}")
        return {}


def parse_questions_of_the_day(page1_text: str) -> dict[str, str]:
    """{"EOD": question text or "N/A", ...} from the "Questions:" block of page 1."""
    block = re.search(r"Questions:(.*?)(?:DUTY/WATCH|AC IN REPORTING|TIME\s+EVENT)", page1_text, re.DOTALL | re.IGNORECASE)
    text = re.sub(r"\s+", " ", block.group(1) if block else page1_text)
    questions = {}
    for i, key in enumerate(QOD_KEYS):
        later = QOD_KEYS[i + 1:]
        end = rf"\s+(?:{'|'.join(later)}):|$" if later else "$"
        m = re.search(rf"{key}:\s*(.*?)(?={end})", text, re.IGNORECASE)
        questions[key] = m.group(1).strip() if m else "N/A"
    return questions


def normalize_q_text(text: str) -> str:
    t = text.upper()
    t = re.sub(r"\((?:COMTRAWINGSIX|TRARONTEN|CNAF|FAR|PG).*?\)", " ", t)
    t = re.sub(r"_+", " ", t)
    t = re.sub(r"[^A-Z0-9\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def content_words(text: str) -> list[str]:
    t = text.strip()
    while REF_TAG_RE.search(t):
        t = REF_TAG_RE.sub("", t)
    t = FILLER_PHRASES_RE.sub(" ", normalize_q_text(t))
    words = []
    skip_numbers = False  # the number after a publication name ("OPNAVINST 3710") goes too
    for w in t.split():
        w = WORD_FORMS.get(w, w)
        if PUB_WORD_RE.match(w):
            skip_numbers = True
        elif not (skip_numbers and w.isdigit()):
            skip_numbers = False
            if w not in STOPWORDS:
                words.append(w)
    return words


def _same_word(a: str, b: str) -> bool:
    # Tolerates a typo in a longer word, never in short ones/acronyms (MRA vs MSA)
    return a == b or (len(a) > 3 and len(b) > 3 and SequenceMatcher(None, a, b).ratio() >= 0.8)


def _unmatched(words: list[str], others: list[str]) -> list[str]:
    return [w for w in words if not any(_same_word(w, o) for o in others)]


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
    q_words = content_words(question_text)
    if not q_words:
        return None
    items = [(item, content_words(item["q"])) for item in qod_bank.get(category, [])]

    def same_words(c_words: list[str]) -> bool:
        return not _unmatched(q_words, c_words) and not _unmatched(c_words, q_words)

    # Exact first, across every bank question, so a full match always beats a half match
    for item, c_words in items:
        if c_words and same_words(c_words):
            return item["a"]

    # A bank title with alternate names, "RAPID DECOMPRESSION/COCKPIT PRESSURE ALTITUDE
    # EXCEEDS 18,000 FEET", also matches the PDF printing just one of them. Only when every
    # part is 2+ meaningful words ("LOSS OF ICS/AUDIO" and "T/F" are not split), and only if
    # exactly one bank question matches this way.
    halves = set()
    for item, _ in items:
        parts = [content_words(p) for p in item["q"].split("/")]
        if len(parts) > 1 and all(len(p) >= 2 for p in parts) and any(map(same_words, parts)):
            halves.add(item["a"])
    if len(halves) == 1:
        return halves.pop()

    near = []
    for item, c_words in items:
        if not c_words or min(len(q_words), len(c_words)) < NEAR_MATCH_MIN_WORDS:
            continue
        q_extra, c_extra = _unmatched(q_words, c_words), _unmatched(c_words, q_words)
        if (
            len(q_extra) <= 1 and len(c_extra) <= 1
            and not any(w in CRITICAL_WORDS or any(ch.isdigit() for ch in w) for w in q_extra + c_extra)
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
