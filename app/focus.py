"""Focused answers for specific questions.

"What are the top queries where clicks increased in November 2026?" must not show every metric: it
gets ONE exact table (top-N queries, both periods, change, % change, positions) and a short, data-backed
reason per row. Numbers and reasons are computed here, deterministically, from GSC data; the LLM
only adds a one-line answer (or a per-row RCA when the client asks for detail).
"""
import re
from dataclasses import dataclass
from datetime import date

from .periods import Compare, Period, is_whole_months

DIM_RX = {
    "page": r"\b(pages?|urls?|landing|blogs?|articles?|categor\w*|collections?|panna|panne)\b|पेज|पन्न|ब्लॉग",
    "query": r"\b(quer\w*|keywords?|search terms?|terms?|kws?|searches)\b|कीवर्ड|सर्च",
}
UP_RX = (r"\b(increas\w*|gain\w*|grew|grow\w*|rose|rise|rising|improv\w*|up|jump\w*|win\w*|better|"
         r"badh\w*|zyada)\b|बढ़|बढ")
DOWN_RX = (r"\b(decreas\w*|declin\w*|drop\w*|lost|lose|losing|loss\w*|fell|fall\w*|down|dip\w*|worse|"
           r"gir\w*|ghat\w*|kam)\b|गिर|घट|कम")
TOP_RX = r"\b(top|best|biggest|most|highest|leading|main|sabse)\b|सबसे|टॉप"
DETAIL_RX = (r"\b(explain\w*|detail\w*|elaborate|in depth|deep|deeper|each|one by one|individually|"
             r"break ?down|rca|root cause|samjha\w*|vistar|more about)\b|विस्तार|समझा")
METRIC_RX = {"position": r"\b(rank\w*|position\w*|serp)\b|रैंक|पोजीशन|पोज़िशन",
             "impressions": r"\b(impression\w*|visibility)\b|इंप्रेशन|इम्प्रेशन"}
MIN_IMPR_FOR_POSITION = 100  # ignore tiny queries when ranking position changes


@dataclass
class Intent:
    dim: str          # query | page
    direction: str    # up | down | top | both
    metric: str       # clicks | impressions | position
    n: int
    brand: str        # all | branded | non-branded
    detail: bool


def detect(question: str) -> Intent | None:
    q = question.lower()
    dim = next((d for d, rx in DIM_RX.items() if re.search(rx, q)), None)
    if not dim:
        return None
    up, down = bool(re.search(UP_RX, q)), bool(re.search(DOWN_RX, q))
    if up and down:
        direction = "both"
    elif up or down:
        direction = "up" if up else "down"
    elif re.search(TOP_RX, q):
        direction = "top"
    else:
        return None  # "how did our pages do?" -> normal answer
    metric = next((m for m, rx in METRIC_RX.items() if re.search(rx, q)), "clicks")
    m = re.search(r"\btop\s*(\d{1,2})\b|(?<![-–\d])\b(\d{1,2})\s+(?:quer|keyword|page|url|term)", q)
    n = min(int(m.group(1) or m.group(2)), 20) if m else 5
    brand = ("non-branded" if re.search(r"non.?brand|generic|unbranded", q) else
             "branded" if re.search(r"\bbrand(ed)?\b|ब्रांड", q) else "all")
    return Intent(dim, direction, metric, n, brand, bool(re.search(DETAIL_RX, q)))


# ---------------------------------------------------------------- helpers
def _n(x) -> str:
    return f"{x:,.0f}"


def _pct(cur, prev) -> str:
    if not prev:
        return "new" if cur else "–"
    return f"{(cur - prev) / prev * 100:+.1f}%"


def _ctr(r) -> float:
    return r[1] / r[2] * 100 if r and r[2] else 0.0


def _lab(p: Period) -> str:
    """Short column label: 'Nov 2026', 'Sep-Nov 2026', '1-7 Nov', '25 Oct-2 Nov'."""
    if is_whole_months(p):
        return p.label()
    if p.start.year == p.end.year and p.start.month == p.end.month:
        return f"{p.start.day}-{p.end.day} {p.end:%b}"
    return f"{p.start.day} {p.start:%b}-{p.end.day} {p.end:%b}"


class Table:
    """rows: {key: [key, clicks, impressions, position]}; floor: clicks below which a missing row may hide."""
    def __init__(self, rows: dict, floor: float = 0):
        self.rows, self.floor = rows, floor

    def get(self, k):
        return self.rows.get(k)


def _cap(parts: list[str]) -> str:
    s = "; ".join(parts)
    return s[0].upper() + s[1:] + "."


def _seasonal(ly_a, ly_b, falling: bool) -> str | None:
    if ly_a is None or not ly_b or ly_b[1] < 20:
        return None
    ch = (ly_a[1] - ly_b[1]) / ly_b[1] * 100
    if falling and ch <= -15:
        return f"the same months last year also fell {abs(ch):.0f}%, so part of this is seasonal"
    if not falling and ch >= 15:
        return f"a similar rise happened last year (+{ch:.0f}%), so seasonal demand helped"
    return None


def _reason_down(k, a, b, ly_a, ly_b, floor_a, noun="query") -> str:
    """a = current row, b = previous row (may be None). Returns a plain-English, data-backed reason."""
    if a is None:
        if floor_a:
            return (f"This {noun} fell out of our tracked top list (now below ~{_n(floor_a)} clicks), so its "
                    f"visibility dropped sharply. Needs further investigation (ranking loss or page change).")
        return (f"We no longer appeared in search for this {noun} (no impressions recorded this period), so we "
                f"lost its visibility. Needs further investigation (ranking loss or page change).")
    pos_d = a[3] - b[3]           # + = worse
    imp_ch = (a[2] - b[2]) / b[2] * 100 if b[2] else 0
    ctr_a, ctr_b = _ctr(a), _ctr(b)
    ctr_rel = (ctr_a - ctr_b) / ctr_b * 100 if ctr_b else 0
    season = _seasonal(ly_a, ly_b, True)
    if b[1] <= 3 and pos_d < 2 and imp_ch > -30:  # 1-3 clicks: noise, don't over-explain
        return (f"Very small numbers ({_n(b[1])} → {_n(a[1])} clicks) with position {b[3]:.1f} → {a[3]:.1f}: "
                f"this is normal fluctuation rather than a real decline.")
    if pos_d <= -0.5:  # ranking improved, yet clicks fell -> say so honestly
        why = (f"impressions fell {abs(imp_ch):.0f}%" if imp_ch <= -10 else
               f"CTR dropped from {ctr_b:.1f}% to {ctr_a:.1f}%" if ctr_rel <= -15 else
               f"impressions {imp_ch:+.0f}%, CTR {ctr_b:.1f}% → {ctr_a:.1f}%")
        parts = [f"Our position actually improved ({b[3]:.1f} → {a[3]:.1f}), yet clicks fell because {why}; "
                 f"this points to lower demand or SERP changes rather than a ranking loss"]
        if season:
            parts.append(season)
        return _cap(parts)
    parts = []
    if pos_d >= 0.5:
        parts.append(f"our average position slipped from {b[3]:.1f} to {a[3]:.1f}, so fewer searchers reached us")
    if imp_ch <= -10:
        parts.append(f"our impressions fell {abs(imp_ch):.0f}% ({_n(b[2])} → {_n(a[2])}), meaning fewer searches "
                     f"or lower visibility")
    if ctr_rel <= -15:
        parts.append(f"impressions held steady but our CTR dropped from {ctr_b:.1f}% to {ctr_a:.1f}%, so fewer "
                     f"people chose our result" if not parts else f"CTR also dipped ({ctr_b:.1f}% → {ctr_a:.1f}%)")
    if season:
        parts.append(season)
    if not parts:
        return (f"Position ({b[3]:.1f} → {a[3]:.1f}), impressions ({imp_ch:+.0f}%) and CTR ({ctr_b:.1f}% → "
                f"{ctr_a:.1f}%) moved only slightly, so the data shows no single clear cause. Needs further "
                f"investigation.")
    return _cap(parts)


def _reason_up(k, a, b, ly_a, ly_b, branded, noun="query") -> str:
    if b is None or not b[1]:
        start = (f"we moved up from position {b[3]:.1f} to {a[3]:.1f}" if b and b[3] - a[3] >= 0.5 else
                 f"we now rank around position {a[3]:.1f}")
        return f"We started getting clicks for this {noun} this period: {start}, with {_n(a[2])} impressions."
    pos_d = a[3] - b[3]
    imp_ch = (a[2] - b[2]) / b[2] * 100 if b[2] else 0
    ctr_a, ctr_b = _ctr(a), _ctr(b)
    ctr_rel = (ctr_a - ctr_b) / ctr_b * 100 if ctr_b else 0
    parts = []
    if imp_ch >= 10:
        parts.append(f"more people searched for our brand (impressions +{imp_ch:.0f}%)" if branded else
                     f"more people saw us for this search (impressions +{imp_ch:.0f}%)")
    if pos_d <= -0.5:
        parts.append(f"we moved up from position {b[3]:.1f} to {a[3]:.1f}")
    if ctr_rel >= 15:
        parts.append(f"more searchers clicked our result (CTR {ctr_b:.1f}% → {ctr_a:.1f}%)")
    if parts and pos_d >= 0.5:
        parts.append(f"even though our position slipped a little ({b[3]:.1f} → {a[3]:.1f})")
    season = _seasonal(ly_a, ly_b, False)
    if season:
        parts.append(season)
    if not parts:
        return (f"Small, steady gain: impressions {imp_ch:+.0f}%, CTR {ctr_b:.1f}% → {ctr_a:.1f}%, position "
                f"{b[3]:.1f} → {a[3]:.1f}; no single big driver.")
    return _cap(parts)


def _reason_impr(a, b, direction) -> str:
    if a is None or b is None:
        return "Appeared in/dropped out of our tracked list this period."
    pos_d = a[3] - b[3]
    if direction == "down":
        if pos_d >= 0.5:
            return f"Our position slipped ({b[3]:.1f} → {a[3]:.1f}), so we showed up in fewer searches."
        return f"Position held ({b[3]:.1f} → {a[3]:.1f}), so the drop likely reflects lower search demand."
    if pos_d <= -0.5:
        return f"We moved up ({b[3]:.1f} → {a[3]:.1f}), so we appear in more searches."
    return f"Position similar ({b[3]:.1f} → {a[3]:.1f}): more people are searching for this."


# ---------------------------------------------------------------- table builder
def build(facts, intent: Intent, cur: Period, prev: Period) -> tuple[list[dict], str] | None:
    """Returns ([ui_table, ...], facts_text) or None if no row data exists for these periods."""
    A, B = facts.dim_table(intent.dim, cur), facts.dim_table(intent.dim, prev)
    if A is None or B is None:
        return None
    # same periods one year earlier, only if already in memory (seasonality check)
    LA = facts.dim_table(intent.dim, Period(cur.start.replace(year=cur.start.year - 1),
                                            cur.end.replace(year=cur.end.year - 1)), fetch=False) \
        if is_whole_months(cur) else None
    LB = facts.dim_table(intent.dim, Period(prev.start.replace(year=prev.start.year - 1),
                                            prev.end.replace(year=prev.end.year - 1)), fetch=False) \
        if is_whole_months(prev) else None

    def is_branded(k):
        return intent.dim == "query" and facts.is_branded(k)

    keys = set(A.rows) | set(B.rows)
    if intent.brand == "branded":
        keys = {k for k in keys if is_branded(k)}
    elif intent.brand == "non-branded":
        keys = {k for k in keys if not is_branded(k)}

    pl, cl = _lab(prev), _lab(cur)
    noun = "query" if intent.dim == "query" else "page"
    what = "queries" if intent.dim == "query" else "pages"
    scope = {"all": "", "branded": "branded ", "non-branded": "non-branded "}[intent.brand]
    tables, text = [], [f"FOCUS TABLE{'S' if intent.direction == 'both' else ''} (already shown on screen; "
                        f"{cl} vs {pl}; GSC):"]
    dirs = ["up", "down"] if intent.direction == "both" else [intent.direction]
    for direction in dirs:
        items = []
        for k in keys:
            a, b = A.get(k), B.get(k)
            ac, bc = (a[1] if a else 0), (b[1] if b else 0)
            if intent.metric == "position":
                if not a or not b or min(a[2], b[2]) < MIN_IMPR_FOR_POSITION:
                    continue
                score = b[3] - a[3]          # + = improved
            elif intent.metric == "impressions":
                score = (a[2] if a else 0) - (b[2] if b else 0)
            else:
                score = ac - bc
            if direction == "top":
                score = ac
            items.append((score, k, a, b))
        if direction == "down":
            items = [t for t in items if t[0] < 0]
            items.sort(key=lambda t: t[0])
        elif direction == "up":
            items = [t for t in items if t[0] > 0]
            items.sort(key=lambda t: -t[0])
        else:
            items.sort(key=lambda t: -t[0])
        items = items[:intent.n]

        if intent.metric == "position":
            cols = [("Search query" if intent.dim == "query" else "Page"), f"Position {pl}", f"Position {cl}",
                    "Change (places)", f"Clicks {pl}", f"Clicks {cl}",
                    "Reason" if direction == "down" else "Simple explanation"]
            title = f"Top {len(items)} {scope}{what} where our ranking " + \
                    ("declined" if direction == "down" else "improved") + f" — {cl} vs {pl}"
        elif intent.metric == "impressions":
            cols = [("Search query" if intent.dim == "query" else "Page"), f"{pl} impressions",
                    f"{cl} impressions", "Change", "Change %", "Simple explanation"]
            title = f"Top {len(items)} {scope}{what} with " + \
                    ("decreased" if direction == "down" else "increased") + f" impressions — {cl} vs {pl}"
        elif direction == "down":
            cols = [("Search query" if intent.dim == "query" else "Page"), f"{pl} clicks", f"{cl} clicks",
                    "Decrease in clicks", "Decrease %", f"Avg pos. {pl}", f"Avg pos. {cl}",
                    "Reason for decrease"]
            title = f"Top {len(items)} {scope}{what} with decreased clicks — {cl} vs {pl}"
        elif direction == "up":
            cols = [("Search query" if intent.dim == "query" else "Page"), f"{pl} clicks", f"{cl} clicks",
                    "Increase in clicks", "Increase %", "Simple explanation"]
            title = f"Top {len(items)} {scope}{what} with increased clicks — {cl} vs {pl}"
        else:
            cols = [("Search query" if intent.dim == "query" else "Page"), f"{pl} clicks", f"{cl} clicks",
                    "Change", "Change %", f"Avg position {cl}"]
            title = f"Our top {len(items)} {scope}{what} by clicks — {cl} (vs {pl})"

        rows, good = [], []
        text.append(f"\n{title}")
        for score, k, a, b in items:
            ac, bc = (a[1] if a else 0), (b[1] if b else 0)
            la = LA.get(k) if LA else None
            lb = LB.get(k) if LB else None
            bshow = _n(bc) if b or not B.floor else f"<{_n(B.floor)}"
            ashow = _n(ac) if a or not A.floor else f"<{_n(A.floor)}"
            pct = _pct(ac, bc) if b else "new"
            if a is None and A.floor:
                pct = "–"
            name = k + (" [branded]" if is_branded(k) else "")
            if intent.metric == "position":
                reason = (_reason_down(k, a, b, la, lb, A.floor, noun) if direction == "down"
                          else _reason_up(k, a, b, la, lb, is_branded(k), noun))
                row = [name, f"{b[3]:.1f}", f"{a[3]:.1f}", f"{b[3] - a[3]:+.1f}", _n(bc), _n(ac), reason]
                good.append(direction != "down")
            elif intent.metric == "impressions":
                ai, bi = (a[2] if a else 0), (b[2] if b else 0)
                row = [name, _n(bi), _n(ai), f"{ai - bi:+,.0f}", _pct(ai, bi), _reason_impr(a, b, direction)]
                good.append(ai >= bi)
            elif direction == "down":
                row = [name, bshow, ashow, f"{ac - bc:+,.0f}", pct,
                       f"{b[3]:.1f}" if b else "–", f"{a[3]:.1f}" if a else "–",
                       _reason_down(k, a, b, la, lb, A.floor, noun)]
                good.append(False)
            elif direction == "up":
                row = [name, bshow, ashow, f"{ac - bc:+,.0f}", pct, _reason_up(k, a, b, la, lb, is_branded(k), noun)]
                good.append(True)
            else:
                row = [name, bshow, ashow, f"{ac - bc:+,.0f}", pct, f"{a[3]:.1f}" if a else "–"]
                good.append(None if ac == bc else ac > bc)
            rows.append(row)
            # richer per-row data for the LLM (used for detailed explanations on request)
            extra = []
            if a and b:
                extra.append(f"impressions {_n(b[2])}→{_n(a[2])} ({_pct(a[2], b[2])}), CTR {_ctr(b):.2f}%→"
                             f"{_ctr(a):.2f}%, position {b[3]:.1f}→{a[3]:.1f}")
            if la is not None and lb is not None:
                extra.append(f"same periods last year: clicks {_n(lb[1])}→{_n(la[1])} ({_pct(la[1], lb[1])})")
            text.append(f"- {' | '.join(str(x) for x in row)}" + (f"  [data: {'; '.join(extra)}]" if extra else ""))
        if not rows:
            text.append("- none")
        tables.append({"kind": "focus", "title": title, "columns": cols, "rows": rows, "good": good})
    a_tot, b_tot = facts.gsc_total(cur), facts.gsc_total(prev)
    text.append(f"\nContext only (do not repeat unless asked): total site clicks {_n(b_tot['clicks'])} → "
                f"{_n(a_tot['clicks'])} ({_pct(a_tot['clicks'], b_tot['clicks'])}).")
    if B.floor or A.floor:
        text.append("Note: '<N' = not in the top list for that period (below ~N clicks).")
    text.append("DETAIL REQUESTED: yes, explain each row individually." if intent.detail else
                "DETAIL REQUESTED: no.")
    return tables, "\n".join(text)


def resolve_periods(facts, compare: Compare | None, cmp_key: str) -> tuple[Period, Period]:
    """The two periods to compare: the parsed ones, else the routed default (brief / WoW / MoM / YoY)."""
    if compare:
        return compare.cur, compare.prev
    a, b, _ = facts.cmps[cmp_key]
    pa, pb = facts.periods[a], facts.periods[b]
    return (Period(date.fromisoformat(pa[0]), date.fromisoformat(pa[1])),
            Period(date.fromisoformat(pb[0]), date.fromisoformat(pb[1])))
