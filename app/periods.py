"""Understand the time periods in a client question.

Fast path: deterministic parser (English, Hinglish, Hindi month words) -> ~0.1 ms.
Fallback: if the question clearly talks about time but the parser can't pin it
down, a small LLM turns it into exact dates (~1 s, only for unusual phrasing).

Returns a Compare: current period, previous period and same-period-last-year.
Conventions (agency-standard):
  "last quarter"        = last 3 COMPLETE months (e.g. Sep-Nov) vs the 3 before (Jun-Aug)
  "Q3 [2026]"           = calendar quarter Jul-Sep vs Apr-Jun
  "sep-nov" / "sep to nov" = those months vs the same-length run before (or an explicit 2nd range)
  "november"            = that month vs the month before
  "last month"          = last complete month vs the month before
  "last N months/days"  = trailing window ending at the latest data vs the window before
  "this year / YTD"     = Jan 1 -> latest vs same span last year
"""
import json
import re
from dataclasses import dataclass
from datetime import date, timedelta

MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3, "apr": 4, "april": 4,
    "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9,
    "september": 9, "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
    # Hindi (Devanagari) month names as Whisper writes them
    "जनवरी": 1, "फरवरी": 2, "फ़रवरी": 2, "मार्च": 3, "अप्रैल": 4, "मई": 5, "जून": 6, "जुलाई": 7,
    "अगस्त": 8, "सितंबर": 9, "सितम्बर": 9, "अक्टूबर": 10, "अक्तूबर": 10, "नवंबर": 11, "नवम्बर": 11,
    "दिसंबर": 12, "दिसम्बर": 12,
}
_MONTH_RX = "|".join(sorted(MONTHS, key=len, reverse=True))
MONTH_TOKEN = re.compile(rf"(?<![a-z])({_MONTH_RX})(?![a-z])\.?(?:\s*'?\s*(20\d\d|\d\d)(?!\d))?", re.I)
NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "six": 6, "nine": 9, "twelve": 12,
             "ek": 1, "do": 2, "teen": 3, "chaar": 4, "char": 4, "chhe": 6, "chhah": 6, "barah": 12}


@dataclass
class Period:
    start: date
    end: date

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    def label(self) -> str:
        s, e = self.start, self.end
        if s.day == 1 and (e + timedelta(days=1)).day == 1:  # whole months
            if (s.year, s.month) == (e.year, e.month):
                return s.strftime("%b %Y")
            return f"{s.strftime('%b')}-{e.strftime('%b %Y')}" if s.year == e.year else \
                f"{s.strftime('%b %Y')}-{e.strftime('%b %Y')}"
        return f"{s.isoformat()}..{e.isoformat()}"


@dataclass
class Compare:
    cur: Period
    prev: Period
    yoy: Period
    how: str  # which rule matched, shown to the model for transparency


# ---------------------------------------------------------------- date helpers
def month_start(y: int, m: int) -> date:
    while m < 1:
        m += 12; y -= 1
    while m > 12:
        m -= 12; y += 1
    return date(y, m, 1)


def month_end(y: int, m: int) -> date:
    s = month_start(y, m + 1)
    return s - timedelta(days=1)


def months_span(y: int, m: int, n: int) -> Period:
    """n whole months starting at (y, m)."""
    s = month_start(y, m)
    e = month_end(s.year, s.month + n - 1)
    return Period(s, e)


def shift_months(p: Period, k: int) -> Period:
    s = month_start(p.start.year, p.start.month + k)
    n = (p.end.year - p.start.year) * 12 + p.end.month - p.start.month + 1
    return months_span(s.year, s.month, n)


def is_whole_months(p: Period) -> bool:
    return p.start.day == 1 and (p.end + timedelta(days=1)).day == 1


def prior(p: Period) -> Period:
    if is_whole_months(p):
        n = (p.end.year - p.start.year) * 12 + p.end.month - p.start.month + 1
        return shift_months(p, -n)
    return Period(p.start - timedelta(days=p.days), p.start - timedelta(days=1))


def last_year(p: Period) -> Period:
    if is_whole_months(p):
        return shift_months(p, -12)
    return Period(p.start - timedelta(days=364), p.end - timedelta(days=364))  # weekday-aligned


def clip(p: Period, anchor: date) -> Period:
    return Period(p.start, min(p.end, anchor))


def make(cur: Period, how: str, prev: Period | None = None) -> Compare:
    return Compare(cur, prev or prior(cur), last_year(cur), how)


# ---------------------------------------------------------------- parser
def _year_for(m: int, y: int | None, anchor: date) -> int:
    """Month without a year = its most recent occurrence that has started."""
    if y:
        return y + 2000 if y < 100 else y
    return anchor.year if m <= anchor.month else anchor.year - 1


def _month_ranges(q: str, anchor: date) -> list[Period]:
    """'sep-nov', 'sep to nov 2026', 'september', 'jun-aug vs sep-nov' -> list of Periods."""
    found = list(MONTH_TOKEN.finditer(q))
    # "may" is also an English verb: only treat it as a month next to a year or another month
    if len(found) == 1 and found[0].group(1).lower() == "may" and not found[0].group(2):
        found = []
    toks = [(m.start(), m.end(), MONTHS[m.group(1).lower()], int(m.group(2)) if m.group(2) else None)
            for m in found]
    out, i = [], 0
    while i < len(toks):
        s0, e0, m0, y0 = toks[i]
        if i + 1 < len(toks):
            s1, e1, m1, y1 = toks[i + 1]
            between = q[e0:s1].lower()
            if re.fullmatch(r"\s*(-|–|to|till|until|through|thru|se|से|tak|तक|and|aur)\s*", between) and \
                    not re.search(r"\b(vs|versus|compared|compare|against)\b", between):
                y_end = _year_for(m1, y1, anchor)
                y_start = y_end if m0 <= m1 else y_end - 1
                if y0:
                    y_start = y0 + 2000 if y0 < 100 else y0
                out.append(Period(month_start(y_start, m0), month_end(y_end, m1)))
                i += 2
                continue
        y = _year_for(m0, y0, anchor)
        out.append(Period(month_start(y, m0), month_end(y, m0)))
        i += 1
    return out


YOY_RE = re.compile(r"(last|previous|pichl\w*|pichhl\w*)\s+(year|saal)|पिछले साल|पिछले वर्ष|year[\s-]on[\s-]year|"
                    r"\byoy\b|same (period|time|month|week|quarter) (of |in )?last year|saal pehle|sal pehle|"
                    r"vs\.? (20\d\d|ly)\b(?!-\d)", re.I)


def parse(question: str, anchor: date) -> Compare | None:
    """Like _parse, but 'November vs last year' / 'Q3 pichle saal ke comparison mein' compares
    against the same window one year earlier instead of the period just before."""
    c = _parse(question, anchor)
    if c and YOY_RE.search(question) and "year" not in c.how and c.how != "explicit periods":
        return Compare(c.cur, c.yoy, c.yoy, c.how.split(" vs ")[0] + " vs same period last year")
    return c


ISO_RANGE = re.compile(r"(20\d\d-\d\d-\d\d)\s*(?:\.\.|to|–|—|-|till|until)\s*(20\d\d-\d\d-\d\d)")


def _day_ranges(question: str, anchor: date) -> list[Period]:
    """Exact day windows: '2026-11-01..2026-11-07', '1–7 November 2026', '1 to 7 nov', 'Nov 1-7',
    '25 Oct - 31 Oct', in the order they appear."""
    found: list[tuple[int, Period]] = []
    for m in ISO_RANGE.finditer(question):
        found.append((m.start(), Period(date.fromisoformat(m.group(1)), date.fromisoformat(m.group(2)))))
    mon = r"(" + "|".join(sorted((k for k in MONTHS if k.isascii()), key=len, reverse=True)) + r")\b\.?"
    sep = r"\s*(?:-|–|—|to|till|until|se|tak)\s*"
    yr = r"(?:,?\s*(20\d\d))?"
    pats = [  # (regex, group indexes: d1, m1, d2, m2, year)
        (r"\b(\d{1,2})(?:st|nd|rd|th)?\s+" + mon + sep + r"(\d{1,2})(?:st|nd|rd|th)?\s+" + mon + yr, (1, 2, 3, 4, 5)),
        (r"\b(\d{1,2})(?:st|nd|rd|th)?" + sep + r"(\d{1,2})(?:st|nd|rd|th)?\s+" + mon + yr, (1, 3, 2, 3, 4)),
        (r"\b" + mon + r"\s+(\d{1,2})(?:st|nd|rd|th)?" + sep + r"(\d{1,2})(?:st|nd|rd|th)?" + yr, (2, 1, 3, 1, 4)),
    ]
    taken: list[tuple[int, int]] = [(m.start(), m.end()) for m in ISO_RANGE.finditer(question)]
    for pat, (d1, m1, d2, m2, y) in pats:
        for m in re.finditer(pat, question, re.I):
            if any(s < m.end() and m.start() < e for s, e in taken):
                continue
            try:
                mo1, mo2 = MONTHS[m.group(m1).lower()], MONTHS[m.group(m2).lower()]
                y2 = int(m.group(y)) if m.group(y) else _year_for(mo2, None, anchor)
                y1 = y2 if mo1 <= mo2 else y2 - 1
                p = Period(date(y1, mo1, int(m.group(d1))), date(y2, mo2, int(m.group(d2))))
            except (ValueError, KeyError):
                continue
            if p.end >= p.start:
                taken.append((m.start(), m.end()))
                found.append((m.start(), p))
    return [p for _, p in sorted(found, key=lambda t: t[0])]


def _parse(question: str, anchor: date) -> Compare | None:
    days = _day_ranges(question, anchor)
    if len(days) >= 2:
        return make(days[0], "explicit periods", prev=days[1])
    if len(days) == 1:
        return make(days[0], "exact dates vs the same-length period before")
    q = question.lower()
    last_full = month_start(anchor.year, anchor.month) - timedelta(days=1)  # end of last complete month
    if anchor == month_end(anchor.year, anchor.month):
        last_full = anchor

    # explicit calendar quarter: Q1..Q4 [year]
    m = re.search(r"\bq([1-4])\b(?:\s*'?(20\d\d|\d\d))?", q)
    if m:
        qn = int(m.group(1))
        y = int(m.group(2)) if m.group(2) else None
        y = (y + 2000 if y and y < 100 else y) or (anchor.year if month_end(anchor.year, qn * 3) <= anchor
                                                   else anchor.year - 1)
        return make(months_span(y, qn * 3 - 2, 3), f"calendar Q{qn} {y}")

    ranges = _month_ranges(question, anchor)
    if len(ranges) >= 2:
        return make(ranges[0], "explicit periods", prev=ranges[1])
    if len(ranges) == 1:
        return make(ranges[0], "named month(s) vs the same-length period before")

    # last / previous quarter (rolling 3 complete months)
    if re.search(r"(last|previous|past|pichl\w*|pichhl\w*|this)\s+(quarter|qtr|teen mahin\w*|3 months?)|"
                 r"quarter on quarter|\bqoq\b|पिछली तिमाही|तिमाही|क्वार्टर", q):
        cur = months_span(last_full.year, last_full.month - 2, 3)
        return make(cur, "last 3 complete months vs the 3 before (quarter)")

    # last N months / weeks / days
    m = re.search(r"(?:last|past|pichl\w*|pichhl\w*|previous)\s+(\d+|" + "|".join(NUM_WORDS) +
                  r")\s*(month|mahin|mahine|week|hafte|hafta|day|din)", q)
    if not m:
        m = re.search(r"(\d+)\s*(month|mahin|mahine|week|hafte|hafta|day|din)\w*\s*(?:se|का|के|ka|ke)?", q) \
            if re.search(r"last|past|pichl|pichhl|पिछल", q) else None
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else NUM_WORDS[m.group(1)]
        unit = m.group(2)
        if unit.startswith(("month", "mahin")):
            cur = months_span(last_full.year, last_full.month - n + 1, n)
            return make(cur, f"last {n} complete months vs the {n} before")
        days = n * 7 if unit.startswith(("week", "haft")) else n
        cur = Period(anchor - timedelta(days=days - 1), anchor)
        return make(cur, f"last {days} days vs the {days} before")

    # last month (calendar) — explicit "last month" only; vague "month" stays the 28-day MoM default
    if re.search(r"(last|previous|pichl\w*|pichhl\w*)\s+(month|mahin\w*)|पिछले महीने|पिछला महीना", q):
        cur = months_span(last_full.year, last_full.month, 1)
        return make(cur, "last complete month vs the month before")

    # this year / YTD vs last year
    if re.search(r"\b(ytd|year to date|this year|is saal|iss saal)\b|इस साल", q):
        cur = Period(date(anchor.year, 1, 1), anchor)
        ly = Period(date(anchor.year - 1, 1, 1), anchor.replace(year=anchor.year - 1))
        return Compare(cur, ly, ly, "year to date vs same span last year")
    if re.search(r"(last|previous|pichl\w*)\s+(year|saal)|पिछले साल", q) and not re.search(r"same|vs|compared", q):
        cur = Period(date(anchor.year - 1, 1, 1), date(anchor.year - 1, 12, 31))
        return make(clip(cur, anchor), "last calendar year vs the year before")
    return None


# Only phrases the parser can't handle but that clearly name a period. Plain "this week / this month"
# must NOT match: the fixed WoW/MoM router answers those without an extra LLM round-trip.
TIME_HINT = re.compile(r"\b(quarter|qtr|h1|h2|half.?year|season|festive|festival|diwali|holi|eid|christmas|"
                       r"black friday|sale period|since|between|from \w+ (to|till|until)|"
                       r"\d{1,2}(st|nd|rd|th)?\s*(to|-)\s*\d{1,2}(st|nd|rd|th)?|\d{4}-\d{2})\b|तिमाही|त्योहार|दिवाली",
                       re.I)


def needs_llm(question: str) -> bool:
    return bool(TIME_HINT.search(question))


def llm_plan(question: str, anchor: date, first: date, chat_json) -> Compare | None:
    """Fallback: ask a small LLM for exact dates. chat_json(system, user) -> dict."""
    sys = ("You convert the time periods in an SEO client's question into exact dates. "
           f"Latest available data date: {anchor.isoformat()}. Earliest: {first.isoformat()}. "
           "'Last quarter' means the last 3 complete months. If only one period is mentioned, previous = the "
           "same-length period immediately before it; if they say 'vs last year', previous = the same window "
           "one year earlier, EXCEPT festivals: festival dates move, so 'Diwali vs last year' compares this "
           "year's Diwali season with LAST year's Diwali season. Festival 'season' = 10 days before to 5 days "
           "after the festival day. Festival days: "
           "Diwali 2025-10-20, Diwali 2026-11-08, Holi 2025-03-14, Holi 2026-03-04, Black Friday 2025-11-28, "
           "Black Friday 2026-11-27, Christmas Dec 25, Eid al-Fitr 2025-03-31, Eid al-Fitr 2026-03-20. "
           "Use the most recent occurrence that is within the data. Reply ONLY JSON: "
           '{"cur_start":"YYYY-MM-DD","cur_end":"YYYY-MM-DD","prev_start":"YYYY-MM-DD","prev_end":"YYYY-MM-DD"} '
           'or {"none":true} if the question has no time period.')
    try:
        js = chat_json(sys, question)
        if js.get("none"):
            return None
        cur = Period(date.fromisoformat(js["cur_start"]), date.fromisoformat(js["cur_end"]))
        prev = Period(date.fromisoformat(js["prev_start"]), date.fromisoformat(js["prev_end"]))
        if cur.end < cur.start or prev.end < prev.start:
            return None
        return Compare(cur, prev, last_year(cur), "AI-interpreted periods")
    except Exception:  # noqa: BLE001
        return None
