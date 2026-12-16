"""SEO glossary brain: term matching, concept context for answers, question suggestions, type-ahead.

Everything here is local and instant (no API calls), so it can run on every detected question and every
keystroke. Knowledge = app/glossary_data.py (built in) + data/glossary_custom.json (your own terms).
"""
import json
import math
import re
from collections import Counter

from .config import DATA_DIR
from .glossary_data import G

CUSTOM_FILE = DATA_DIR / "glossary_custom.json"
BLOCK_ALIASES = {"eat", "pa", "ga", "da", "dr", "speed", "title", "position", "index", "schema", "filters",
                 "reviews", "sales", "direct", "orders", "trends", "channels", "goal", "goals", "users",
                 "user", "visitors", "visits", "session", "engagement", "events", "anchor", "cache",
                 "citations", "referral", "referrals", "bounce", "bounced", "bounces", "conversion",
                 "conversions", "revenue", "query", "queries", "keywords", "rank", "ranked", "click",
                 "impression", "blog", "blogs", "articles", "trend", "intent", "seasonal", "views",
                 "purchases", "ranking", "rankings", "search", "redirects", "redirection", "sitemap"}
# words that may appear inside a term but say little on their own
WEAK = {"seo", "search", "google", "page", "pages", "site", "website", "content", "traffic", "data", "rate",
        "tag", "tags", "link", "links", "report", "error", "errors", "issue", "our", "time", "type"}
STOP = set("""a an the and or but of in on at to for from by with about as is are was were be been it its this that
these those what which who how why when where can could would should will do does did have has had we us you your
they their i me my there any all some more most much many very just also than then so if not no yes please tell show
give explain let know into vs versus which what how why where when who whose get got kya hai hota hote hain ka ki ke ko mein me se aur ye yeh woh kaise kyun kyu
batao bataiye samjhao matlab""".split())


def norm(s: str) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", s.lower()).strip() + " "


def toks(s: str) -> list[str]:
    return norm(s).split()


COUNTABLE = {"tag", "chain", "loop", "error", "redirect", "update", "panel", "file", "audit", "profile", "event",
             "entity", "algorithm", "sitemap", "pack", "carousel", "page", "cluster", "snippet", "keyword", "query",
             "blog", "engine", "action", "status", "migration", "cta", "domain", "agent", "report", "grouping",
             "attribute", "network", "cdn", "kpi", "subdomain", "cctld", "graph", "test"}


def _plural(term: str) -> bool:
    last = term.split()[-1].lower()
    return last.endswith("s") and last not in {"analytics", "https", "status", "robots.txt", "ads", "news",
                                               "business", "gsc", "ga4", "cls", "lcp", "ttfb", "sitelinks",
                                               "seo", "serps", "aov", "roi", "kpi", "wow", "mom", "yoy", "nap",
                                               "ymyl", "crux", "cdn", "amp", "inp", "fid", "fcp", "geo", "sov"} \
        and not last.endswith(("ss", "us", "is"))


class Term:
    def __init__(self, term, aliases, kind, d, h, s, related):
        self.term, self.kind, self.d, self.h, self.s = term, kind, d, h, s
        self.related = [r.strip() for r in related.split("|") if r.strip()]
        names = [term] + [a.strip() for a in aliases.split("|") if a.strip()]
        self.names = [n for n in dict.fromkeys(n.lower() for n in names) if n not in BLOCK_ALIASES or n == term.lower()]
        self.plural = _plural(term)

    # ------------------------------------------------------------ suggested questions about this term
    def questions(self) -> list[str]:
        w = self.term.split()
        proper = (w[0][:2].isupper() or any(x[:1].isupper() for x in w[1:]) or
                  self.term in ("Googlebot", "Lighthouse", "PageRank", "IndexNow"))
        t = self.term if proper else self.term[0].lower() + self.term[1:]
        be, do = ("are", "do") if self.plural else ("is", "does")
        if not self.plural and w[-1].lower() in COUNTABLE:  # "What is a canonical tag?"
            t = ("an " if t[0].lower() in "aeiou" else "a ") + t
        if self.kind == "m" and t.startswith(("a ", "an ")):
            t = t.split(" ", 1)[1]
        if self.kind == "m":
            return [f"What {be} {t}?", f"How {be} our {t} trending?", f"How can we improve our {t}?"]
        if self.kind == "-":
            return [f"What {be} {t}?", f"How {do} {t} hurt SEO?", f"How do we fix {t}?"]
        if self.kind == "x":
            return [f"What {be} {t}?", f"How {do} {t} help SEO?", f"How can we improve our {t}?"]
        return [f"What {be} {t}?", f"How {do} {t} work?", f"How {do} {t} help SEO?"]

    def full(self) -> str:
        note = {"m": "DATA NOTE: this metric is in our GSC/GA4 data.",
                "x": "DATA NOTE: NOT in our GSC/GA4 data (needs Ahrefs/Semrush/Moz or the GSC Links report); "
                     "don't quote numbers for it.",
                "-": "", "c": ""}[self.kind]
        return (f"{self.term}: {self.d} How it works: {self.h} Why it matters for SEO: {self.s}"
                + (f" Related: {', '.join(self.related[:4])}." if self.related else "") + (f" {note}" if note else ""))

    def short(self) -> str:
        note = " (not in our GSC/GA4 data)" if self.kind == "x" else ""
        return f"{self.term}{note}: {self.d}"


def _load() -> list[Term]:
    rows = list(G)
    if CUSTOM_FILE.exists():
        try:
            custom = json.loads(CUSTOM_FILE.read_text(encoding="utf-8"))
            have = {r[0].lower(): i for i, r in enumerate(rows)}
            for c in custom:
                row = (c["term"], c.get("aliases", ""), c.get("kind", "c"), c.get("definition", ""),
                       c.get("how", ""), c.get("seo", ""), c.get("related", ""))
                if row[0].lower() in have:
                    rows[have[row[0].lower()]] = row
                else:
                    rows.append(row)
        except Exception:  # noqa: BLE001
            pass
    return [Term(*r) for r in rows]


TERMS = _load()
BY_NAME = {t.term.lower(): t for t in TERMS}
_df = Counter(w for t in TERMS for w in {w for n in t.names for w in toks(n)})
IDF = {w: math.log(1 + len(TERMS) / f) for w, f in _df.items()}


def _w(tok: str) -> float:
    return 0.3 if tok in WEAK else IDF.get(tok, 3.0)


def _tok_match(qt: str, tt: str) -> float:
    """1 = same word, ~0.8 = same word family ('referring' ~ 'referral', 'ranking' ~ 'rank')."""
    if qt == tt or qt + "s" == tt or tt + "s" == qt or qt + "es" == tt:
        return 1.0
    if len(qt) < 4 or len(tt) < 4:
        return 0.0
    cp = _cp(qt, tt)
    short, long_ = sorted((qt, tt), key=len)
    if long_.startswith(short) and re.fullmatch(r"(s|es|ed|er|ers|ing|ings|ation|ations|al|ization|ise|ize|ly|"
                                                r"ness|ity|ive|ion|ions)", long_[len(short):]):
        return 0.85   # same word family: rank/ranking, index/indexing
    return 0.8 if cp >= 6 else 0.0


def _cp(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def match(question: str, limit: int = 4) -> list[tuple[float, Term]]:
    """Glossary terms the question is about, best first. Exact names/aliases beat partial word matches."""
    q = norm(question)
    qtoks = [t for t in q.split() if t not in STOP]
    out = []
    for term in TERMS:
        best = 0.0
        for name in term.names:
            nt = toks(name)
            if not nt:
                continue
            if q.find(" " + " ".join(nt) + " ") >= 0 or q.find(" " + " ".join(nt) + "s ") >= 0:
                if len(nt) == 1 and nt[0] in WEAK:
                    continue
                best = max(best, 2.0 + 0.15 * len(nt))
                continue
            total = sum(_w(t) for t in nt)
            got = 0.0
            for t in nt:
                m = max((_tok_match(qt, t) for qt in qtoks), default=0.0)
                got += m * _w(t)
            cov = got / total if total else 0
            if cov >= 0.55 and any(_tok_match(qt, t) and t not in WEAK for qt in qtoks for t in nt):
                best = max(best, cov)
        if best >= 0.6:
            out.append((best, term))
    out.sort(key=lambda x: -x[0])
    if out and out[0][0] >= 2:  # an exact term was named: keep only strong partial meanings next to it
        out = [x for x in out if x[0] >= 2 or x[0] >= 0.9]
    return out[:limit]


# ---------------------------------------------------------------- question types
DEF_RX = re.compile(r"\b(what\s+(is|are|was|does|do)|what's|whats|meaning|means|define|definition|explain|"
                    r"difference\s+between|how\s+(does|do|is|are)\b.*\b(work|help|affect|hurt|impact|matter|"
                    r"calculated|measured)|why\s+(is|are|does|do)\b.*\b(important|matter|need)|"
                    r"how\s+(can|do|should)\s+we\s+(improve|increase|fix|get|build|reduce|boost)|"
                    r"kya\s+(hota|hote|hai|hain|h)|matlab|samjha)", re.I)
DATA_SPECIFIC = re.compile(r"\b(our|my|this|last|past|previous|week|month|quarter|year|yesterday|today|"
                           r"wow|mom|yoy|trend\w*|drop\w*|fell|fall\w*|declin\w*|increas\w*|decreas\w*|grow\w*|"
                           r"gain\w*|lost|loss|compare\w*|vs|jan\w*|feb\w*|mar|march|apr\w*|may|jun\w*|jul\w*|"
                           r"aug\w*|sep\w*|oct\w*|nov\w*|dec\w*|20\d\d|hamare|hamara|humara|pichle|is\s+mahine)\b",
                           re.I)
GENERIC = {"Ranking", "Query", "Keyword", "Organic traffic", "Landing page", "Blog", "Category page",
           "Product page", "Sessions", "Users", "Clicks", "Impressions", "CTR", "Average position", "SEO",
           "Organic search", "Google Search Console", "GA4", "Search engine", "WoW", "MoM", "YoY",
           "Branded keyword", "Non-branded keyword", "Revenue", "Key event", "Seasonality", "Views"}


def context(question: str) -> tuple[str, str]:
    """-> (mode, text). mode 'concept' = answer from the glossary alone; 'mixed' = add to data facts."""
    hits = match(question)
    if not hits:
        return "", ""
    definitional = bool(DEF_RX.search(question))
    specific = bool(DATA_SPECIFIC.search(question))
    if definitional:
        top = hits[0][0]
        # a one-word / partial term ("referring") is ambiguous: also explain strong alternative meanings
        chosen = [t for s, t in hits if s >= top * 0.6 or (top < 2.2 and s >= 0.9)][:3]
        if specific:  # a data question: basic metrics are already explained by the data itself
            chosen = [t for t in chosen if t.term not in GENERIC]
            if not chosen:
                return "", ""
        text = "SEO GLOSSARY (built-in knowledge):\n" + "\n".join("- " + t.full() for t in chosen)
        return ("mixed" if specific else "concept"), text
    s, t = hits[0]
    if s >= 2 and (t.kind in "x-c") and t.term not in GENERIC:
        return "mixed", "SEO GLOSSARY: " + t.short()
    return "", ""


def hints(question: str) -> str:
    """Short definitions for the understanding step (resolves partial / ambiguous terms)."""
    hits = match(question, 3)
    return "\n".join(f"- {t.short()} Suggested questions: {' | '.join(t.questions())}" for _, t in hits)


# ---------------------------------------------------------------- suggestions
PERIOD_RX = re.compile(r"\b(this week|last week|past week|previous week|this month|last month|previous month|"
                       r"last quarter|this quarter|this year|last year|yesterday|last 7 days|last 28 days|"
                       r"last 30 days|last 3 months|last 6 months|(?:in |for )?(?:jan|feb|mar|apr|may|jun|jul|aug|"
                       r"sep|oct|nov|dec)[a-z]*(?: 20\d\d)?|vs last year|year over year)\b", re.I)
DATA_TEMPLATES = [  # (question with {p} = period, words that trigger it)
    ("Why did our organic traffic drop{p}?", "traffic drop decline fell down gira kam why organic"),
    ("Which pages lost the most clicks{p}?", "pages lost drop decline clicks traffic gira"),
    ("Which queries lost the most clicks{p}?", "queries keywords lost drop decline clicks"),
    ("Was the change in branded or non-branded traffic{p}?", "branded non-branded change traffic drop increase"),
    ("Which pages gained the most clicks{p}?", "pages gained increase grew up growth clicks badha"),
    ("Which queries gained the most clicks{p}?", "queries keywords gained increase grew growth clicks"),
    ("What are our top queries by clicks{p}?", "top queries keywords best clicks"),
    ("Which pages get the most organic traffic{p}?", "top pages most traffic best landing"),
    ("Which keywords lost rankings{p}?", "keywords rankings lost position drop rank"),
    ("Which keywords improved their rankings{p}?", "keywords rankings improved position rank up"),
    ("How did our average position change{p}?", "average position ranking change"),
    ("Why are impressions increasing but clicks decreasing{p}?", "impressions increasing clicks decreasing ctr"),
    ("How did our CTR change{p}?", "ctr click through rate change"),
    ("How did branded clicks do{p}?", "branded clicks brand"),
    ("How did non-branded clicks do{p}?", "non-branded generic clicks"),
    ("How did organic sessions change{p}?", "sessions ga4 analytics visits users"),
    ("How did our organic conversions and revenue change{p}?", "conversions revenue sales orders purchases"),
    ("Which landing pages drive the most organic revenue{p}?", "landing pages revenue sales conversions"),
    ("How are we doing compared to last year?", "last year yoy compared performance overall"),
    ("How did we perform overall{p}?", "overall performance summary how doing"),
    ("How did mobile vs desktop clicks change{p}?", "mobile desktop device"),
    ("How did our blog traffic change{p}?", "blog articles traffic"),
]
DATA_RX = re.compile(r"\b(traffic|clicks?|impressions?|ctr|position|rank\w*|keywords?|quer\w+|pages?|sessions?|"
                     r"users?|conversions?|revenue|sales|branded|drop\w*|declin\w*|increas\w*|perform\w*)\b", re.I)


def _period(q: str) -> str:
    m = PERIOD_RX.search(q)
    if not m:
        return ""
    p = m.group(0).lower()
    p = re.sub(r"^(in|for) ", "", p)
    if re.match(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", p):
        return " in " + p.title()
    return "" if p in ("vs last year", "year over year") else " " + p


def suggest(question: str, n: int = 3) -> list[str]:
    """Up to n related questions: glossary terms first (concepts), else data drill-downs."""
    out: list[str] = []
    seen = {norm(question)}

    def add(qs):
        for x in qs:
            k = norm(x)
            if k not in seen and len(out) < n:
                seen.add(k)
                out.append(x)

    hits = [t for s, t in match(question, 3)]
    definitional = bool(DEF_RX.search(question)) or not DATA_RX.search(question)
    if hits and (definitional or not DATA_RX.search(question)):
        lists = [t.questions() for t in hits]
        for i in range(3):          # interleave: t1 q1, t2 q1, t1 q2 ... (covers different meanings first)
            for L in lists:
                if i < len(L):
                    add([L[i]])
        for t in hits:              # then related terms
            add([BY_NAME[r.lower()].questions()[0] for r in t.related if r.lower() in BY_NAME])
    if len(out) < n:
        p = _period(question)
        qt = set(toks(question)) - STOP
        scored = []
        for tmpl, words in DATA_TEMPLATES:
            w = set(words.split())
            s = len(qt & w) + 0.5 * sum(1 for a in qt for b in w if len(a) >= 4 and _cp(a, b) >= 4 and a != b)
            if s:
                scored.append((s, tmpl.replace("{p}", p)))
        scored.sort(key=lambda x: -x[0])
        add([x for _, x in scored])
    if len(out) < n and hits:
        add([q for t in hits for q in t.questions()])
    return out[:n]


# ---------------------------------------------------------------- type-ahead
_BANK: list[tuple[str, set[str], str]] = []   # (question, tokens, source)


def _bank() -> list[tuple[str, set[str], str]]:
    if not _BANK:
        for t in TERMS:
            names = {w for n in t.names for w in toks(n)}
            for q in t.questions():
                _BANK.append((q, set(toks(q)) | names, "g"))
        for tmpl, words in DATA_TEMPLATES:
            for p in ["", " last week", " last month", " this month"] if "{p}" in tmpl else [""]:
                q = tmpl.replace("{p}", p)
                _BANK.append((q, set(toks(q)) | set(words.split()), "d"))
    return _BANK


def autocomplete(typed: str, recent: list[str] | None = None, n: int = 3) -> list[str]:
    """Suggestions while typing. The last word may be half-typed ('what is ref' -> referring domains...)."""
    typed = typed.strip()
    if len(typed) < 3:
        return []
    words = toks(typed)
    partial = words[-1] if words and not typed.endswith(" ") else ""
    content = [w for w in words if w not in STOP]
    if not content:
        return []
    boost = {t.term for s, t in match(typed, 3)}
    first = words[0] if words else ""
    bank = _bank() + [(q, set(toks(q)), "r") for q in (recent or [])]
    scored = {}

    def wt(w):  # verbs shared by many templates ("improve our X") shouldn't decide the match
        return 0.3 if w in AC_WEAK else _w(w)
    for q, tk, src in bank:
        s = 0.0
        for w in content:
            if w in tk:
                s += wt(w)
            elif w == partial and len(w) >= 2 and any(x.startswith(w) for x in tk):
                s += 0.9 * wt(w) if len(w) >= 3 else 1.0
            elif len(w) >= 5 and any(_cp(w, x) >= 5 for x in tk):
                s += 0.6 * wt(w)
        if s <= 0:
            continue
        if src == "g" and any(q.lower().find(b.lower()) >= 0 for b in boost):
            s += 2
        if src == "r":
            s += 0.5
        if q.lower().startswith(first):
            s += 0.4
        s -= 0.01 * len(q)  # shorter first among equals
        k = norm(q)
        if k != norm(typed) and s > scored.get(k, (0, ""))[0]:
            scored[k] = (s, q)
    ranked = sorted(scored.values(), key=lambda x: -x[0])
    if not ranked:
        return []
    top = ranked[0][0]
    return [q for s, q in ranked[:n] if s >= top * 0.45]


AC_WEAK = {"improve", "help", "work", "works", "trending", "fix", "best", "most", "get", "change", "changed",
           "affect", "hurt", "much", "many", "good", "bad"}
