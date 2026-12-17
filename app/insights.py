"""Turn a raw snapshot into compact, pre-computed fact sections.

All sections for every comparison (WoW / MoM / YoY) are computed once when a
client is selected, so live retrieval is a dictionary lookup (~1 ms). The
router then picks only the sections a question needs, keeping the LLM prompt
small (fast + cheap on free-tier token limits).
"""
import re
from datetime import date, timedelta
from urllib.parse import urlparse

from . import focus
from .periods import Compare, Period, is_whole_months, llm_plan, needs_llm, parse

CMP = {
    "wow": ("w0", "w1", "WoW = last 7 days vs previous 7 days"),
    "mom": ("m0", "m1", "MoM = last 28 days vs previous 28 days"),
    "yoy": ("m0", "y1", "YoY = last 28 days vs same 28 days last year"),
}
N = 8  # rows per list: keeps prompts small


# ---------------------------------------------------------------- formatting
def pct(cur, prev) -> str:
    if not prev:
        return "new" if cur else "0"
    return f"{(cur - prev) / prev * 100:+.1f}%"


def num(x) -> str:
    return f"{x:,.0f}" if abs(x) >= 100 or float(x).is_integer() else f"{x:,.1f}"


def short(url: str) -> str:
    if url.startswith("http"):
        p = urlparse(url)
        return (p.path or "/") + (f"?{p.query}" if p.query else "")
    return url


def _edits(a: str, b: str) -> int:
    """Damerau-Levenshtein distance (adjacent swaps count as one edit)."""
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        d[i][0] = i
    for j in range(len(b) + 1):
        d[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = a[i - 1] != b[j - 1]
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[-1][-1]


def rng(p) -> str:
    return f"{p[0]}..{p[1]}"


class Facts:
    def __init__(self, snap: dict, brand_terms: list[str] | None = None, brand_rx: str | None = None):
        self.snap = snap
        self.client = snap["client"]
        self.anchor = snap["anchor"]
        self.periods = dict(snap["periods"])  # copy: the brief adds "b0"/"b1" without touching the snapshot
        self.cmps = dict(CMP)
        self.brief: dict | None = None
        terms = [t.strip().lower() for t in (brand_terms or []) if t.strip()]
        self.brand_re, self.brand_words = None, []
        if brand_rx:  # the agreed regex (Project Brand Regex sheet): same rule as the GSC split, no guessing
            try:
                self.brand_re = re.compile(brand_rx, re.I)
            except re.error:
                self.brand_re = None
        if self.brand_re is None:
            self.brand_re = re.compile("|".join(re.escape(t) for t in terms)) if terms else None
            # single-word brand names also catch misspellings ("armya", "amarya" for "aramya")
            self.brand_words = [t.replace(" ", "") for t in terms if len(t.replace(" ", "")) >= 5]
        self._brand_cache: dict[str, bool] = {}
        g = snap["gsc"]
        self.gsc_daily = {r[0]: r for r in g["daily"]}
        self.ga_daily = {r[0]: r for r in snap.get("ga4", {}).get("daily", [])}
        self.has_ga4 = bool(self.ga_daily)
        self.dim = {"query": dict(g.get("query", {})), "page": dict(g.get("page", {})),
                    "ga_page": dict(snap.get("ga4", {}).get("page", {}))}
        # 16-month layers (present in snapshots fetched by the v2 prefetch)
        self.brand_daily = {r[0]: r for r in g.get("brand_daily", [])}
        self.device_daily: dict[str, dict[str, list]] = {}
        for d, dev, c, i, pos in g.get("device_daily", []):
            self.device_daily.setdefault(d, {})[dev] = [c, i, pos]
        self.monthly = {"query": g.get("monthly", {}).get("query", {}),
                        "page": g.get("monthly", {}).get("page", {}),
                        "ga_page": snap.get("ga4", {}).get("monthly_page", {})}
        self.first_date = g["daily"][0][0] if g["daily"] else self.anchor
        self.fetcher = None  # set by the server: ranges -> fetch_range(...) for live exact-period tables
        self.live: dict = {}
        self.sections: dict[tuple[str, str], str] = {}
        for cmp in CMP:
            for name, fn in self.BUILDERS.items():
                try:
                    self.sections[(name, cmp)] = fn(self, cmp)
                except Exception as e:  # noqa: BLE001 - a broken section must not kill the call
                    self.sections[(name, cmp)] = f"[{name}: unavailable ({e})]"

    def is_branded(self, query: str) -> bool:
        q = query.lower()
        if q in self._brand_cache:
            return self._brand_cache[q]
        hit = bool(self.brand_re and self.brand_re.search(q))
        if not hit and self.brand_words:
            for tok in re.split(r"[^a-z0-9]+", q):
                for w in self.brand_words:
                    if len(tok) >= 4 and tok[0] == w[0] and abs(len(tok) - len(w)) <= 2 and \
                            _edits(tok, w) <= (2 if len(w) >= 6 and len(tok) >= len(w) else 1):
                        hit = True
                        break
                if hit:
                    break
        self._brand_cache[q] = hit
        return hit

    # ------------------------------------------------------------ meeting brief
    def add_brief(self, text: str, compare: Compare, data: dict):
        """Register the brief's exact periods as comparison 'brief' (keys b0 = current, b1 = previous)
        and pre-compute every section for it, exactly like WoW/MoM/YoY."""
        self.periods["b0"] = [compare.cur.start.isoformat(), compare.cur.end.isoformat()]
        self.periods["b1"] = [compare.prev.start.isoformat(), compare.prev.end.isoformat()]
        for kind in ("query", "page", "ga_page"):
            for key, rows in (data.get(kind) or {}).items():
                self.dim[kind][key] = rows
        self.cmps["brief"] = ("b0", "b1", f"MEETING PERIOD {compare.cur.label()} vs {compare.prev.label()}")
        self.brief = {"text": text, "compare": compare}
        for name, fn in self.BUILDERS.items():
            if name == "monthly":
                continue
            try:
                self.sections[(name, "brief")] = fn(self, "brief")
            except Exception as e:  # noqa: BLE001
                self.sections[(name, "brief")] = f"[{name}: unavailable ({e})]"

    def brief_pack(self) -> str:
        """Everything about the meeting period, for preparation and as standing context."""
        if not self.brief:
            return ""
        c = self.brief["compare"]
        names = ["period", "daily", "brand", "page_movers", "query_movers", "rankings", "ctr", "top"]
        parts = [self.period_section(c)] + [self.sections[(n, "brief")] for n in names[1:]
                                            if (n, "brief") in self.sections]
        return "\n\n".join(parts)

    # ------------------------------------------------------------ totals
    def _dates(self, p):
        """p = a period key ('w0'...), a Period, or a (start, end) pair of ISO strings."""
        if isinstance(p, str):
            p = self.periods[p]
        if isinstance(p, Period):
            s, e = p.start, p.end
        else:
            s, e = date.fromisoformat(p[0]), date.fromisoformat(p[1])
        return [(s + timedelta(days=i)).isoformat() for i in range((e - s).days + 1)]

    def gsc_total(self, key):
        c = i = wpos = 0.0
        days = 0
        for d in self._dates(key):
            r = self.gsc_daily.get(d)
            if r:
                c += r[1]; i += r[2]; wpos += r[3] * r[2]; days += 1
        return {"clicks": c, "impr": i, "ctr": c / i * 100 if i else 0, "pos": wpos / i if i else 0,
                "days": days}

    def brand_total(self, key):
        """Exact branded / non-branded split for ANY range (daily GSC regex-filtered series)."""
        bc = bi = nc = ni = bw = nw = 0.0
        for d in self._dates(key):
            r = self.brand_daily.get(d)
            if r:
                bc += r[1]; bi += r[2]; nc += r[3]; ni += r[4]
                if len(r) > 6:  # impression-weighted position (same way GSC averages it)
                    bw += r[5] * r[2]; nw += r[6] * r[4]
        return {"b_clicks": bc, "b_impr": bi, "nb_clicks": nc, "nb_impr": ni,
                "b_ctr": bc / bi * 100 if bi else 0, "nb_ctr": nc / ni * 100 if ni else 0,
                "b_pos": bw / bi if bw and bi else None, "nb_pos": nw / ni if nw and ni else None}

    @property
    def brand_has_pos(self) -> bool:
        return bool(self.brand_daily) and len(next(iter(self.brand_daily.values()))) > 6

    def device_total(self, key):
        out: dict[str, list[float]] = {}
        for d in self._dates(key):
            for dev, (c, i, pos) in self.device_daily.get(d, {}).items():
                t = out.setdefault(dev, [0.0, 0.0, 0.0])
                t[0] += c; t[1] += i; t[2] += pos * i
        return {k: {"clicks": v[0], "impr": v[1], "pos": v[2] / v[1] if v[1] else 0} for k, v in out.items()}

    def ga_total(self, key):
        t = [0.0] * 5
        for d in self._dates(key):
            r = self.ga_daily.get(d)
            if r:
                for k in range(5):
                    t[k] += r[k + 1]
        s, u, eng, ke, rev = t
        return {"sessions": s, "users": u, "eng_rate": eng / s * 100 if s else 0,
                "key_events": ke, "cvr": ke / s * 100 if s else 0, "revenue": rev}

    def _rows(self, dim, p):
        return {short(r[0]) if dim != "query" else r[0]: r for r in self.dim[dim].get(p, [])}

    # ------------------------------------------------------------ sections
    def s_overview(self, cmp):
        a, b, label = self.cmps[cmp]
        out = [f"Client: {self.client}. Search Console data through {self.anchor} (GSC lags 2-3 days).",
               f"{label} [{rng(self.periods[a])} vs {rng(self.periods[b])}]"]
        x, y = self.gsc_total(a), self.gsc_total(b)
        out.append(f"GSC clicks {num(y['clicks'])} -> {num(x['clicks'])} ({pct(x['clicks'], y['clicks'])}); "
                   f"impressions {num(y['impr'])} -> {num(x['impr'])} ({pct(x['impr'], y['impr'])}); "
                   f"CTR {y['ctr']:.2f}% -> {x['ctr']:.2f}% ({x['ctr'] - y['ctr']:+.2f}pp); "
                   f"avg position {y['pos']:.1f} -> {x['pos']:.1f} (lower is better)")
        if self.has_ga4:
            g, h = self.ga_total(a), self.ga_total(b)
            out.append(f"GA4 organic sessions {num(h['sessions'])} -> {num(g['sessions'])} ({pct(g['sessions'], h['sessions'])}); "
                       f"users {num(h['users'])} -> {num(g['users'])} ({pct(g['users'], h['users'])}); "
                       f"engagement rate {h['eng_rate']:.1f}% -> {g['eng_rate']:.1f}%; "
                       f"key events {num(h['key_events'])} -> {num(g['key_events'])} ({pct(g['key_events'], h['key_events'])}); "
                       f"revenue {num(h['revenue'])} -> {num(g['revenue'])} ({pct(g['revenue'], h['revenue'])})")
        others = [c for c in CMP if c != cmp]  # fixed comparisons only
        for o in others:
            oa, ob, _ = self.cmps[o]
            x2, y2 = self.gsc_total(oa), self.gsc_total(ob)
            line = (f"{o.upper()}: clicks {pct(x2['clicks'], y2['clicks'])}, impressions {pct(x2['impr'], y2['impr'])}, "
                    f"position {y2['pos']:.1f}->{x2['pos']:.1f}")
            if self.has_ga4:
                line += f", GA4 sessions {pct(self.ga_total(oa)['sessions'], self.ga_total(ob)['sessions'])}"
            out.append(line)
        return "\n".join(out)

    def s_daily(self, cmp):
        end = date.fromisoformat(self.anchor)
        span = 14
        title = "Daily last 14 days"
        if cmp == "brief":  # daily view of the meeting period (+ the period before, max 31 days)
            end = date.fromisoformat(self.periods["b0"][1])
            span = min(31, len(self._dates("b0")) + len(self._dates("b1")))
            title = f"Daily {(end - timedelta(days=span - 1)).isoformat()}..{end.isoformat()} (meeting period + before)"
        out = [f"{title} (date: clicks / impressions / position" + (" / GA4 sessions" if self.has_ga4 else "") +
               "; vs same weekday prior week):"]
        worst = None
        for i in range(span - 1, -1, -1):
            d = (end - timedelta(days=i)).isoformat()
            r = self.gsc_daily.get(d)
            if not r:
                continue
            prev = self.gsc_daily.get((end - timedelta(days=i + 7)).isoformat())
            chg = pct(r[1], prev[1]) if prev else "n/a"
            line = f"{d}: {num(r[1])} / {num(r[2])} / {r[3]:.1f}"
            if self.has_ga4 and d in self.ga_daily:
                line += f" / {num(self.ga_daily[d][1])}"
            out.append(f"{line} ({chg} clicks WoW)")
            if prev and prev[1] and (worst is None or (r[1] - prev[1]) / prev[1] < worst[1]):
                worst = (d, (r[1] - prev[1]) / prev[1])
        if worst:
            out.append(f"Weakest day vs prior week: {worst[0]} ({worst[1] * 100:+.1f}%).")
        return "\n".join(out)

    def _movers(self, dim, cmp, metric_idx=1, metric="clicks"):
        a, b, _ = self.cmps[cmp]
        cur, prev = self._rows(dim, a), self._rows(dim, b)
        if not cur and not prev:
            return None
        deltas = []
        for k in set(cur) | set(prev):
            x, y = cur.get(k), prev.get(k)
            xc, yc = (x[metric_idx] if x else 0), (y[metric_idx] if y else 0)
            deltas.append((xc - yc, k, x, y))
        deltas.sort(key=lambda t: t[0])
        return deltas

    def _fmt_gsc(self, d, k, x, y):
        xc, xi, xp = (x[1], x[2], x[3]) if x else (0, 0, None)
        yc, yi, yp = (y[1], y[2], y[3]) if y else (0, 0, None)
        pos = f"pos {yp if yp is not None else '-'}->{xp if xp is not None else '-'}"
        if not k.startswith("/") and self.is_branded(k):
            k += " [branded]"
        return f"{k}: clicks {num(yc)}->{num(xc)} ({d:+,.0f}), impr {num(yi)}->{num(xi)}, {pos}"

    def _movers_section(self, dim, cmp, label):
        deltas = self._movers(dim, cmp)
        if deltas is None:
            return f"No {label} data."
        a, b, lab = self.cmps[cmp]
        total = self.gsc_total(a)["clicks"] - self.gsc_total(b)["clicks"]
        losers = [t for t in deltas if t[0] < 0][:N]
        gainers = [t for t in reversed(deltas) if t[0] > 0][:N]
        lost = sum(t[0] for t in losers)
        out = [f"{label} movers, {lab}. Total site click change {total:+,.0f}; top {len(losers)} losers sum {lost:+,.0f}."]
        out.append("Biggest click losses:")
        out += ["- " + self._fmt_gsc(*t) for t in losers] or ["- none"]
        out.append("Biggest click gains:")
        out += ["- " + self._fmt_gsc(*t) for t in gainers] or ["- none"]
        return "\n".join(out)

    def s_page_movers(self, cmp):
        out = [self._movers_section("page", cmp, "GSC page")]
        if self.has_ga4 and self.dim["ga_page"]:
            deltas = self._movers("ga_page", cmp)
            if deltas:
                out.append("GA4 organic landing pages, biggest session losses:")
                for d, k, x, y in [t for t in deltas if t[0] < 0][:6]:
                    out.append(f"- {k}: sessions {num(y[1] if y else 0)}->{num(x[1] if x else 0)} ({d:+,.0f})")
        return "\n".join(out)

    def s_query_movers(self, cmp):
        return self._movers_section("query", cmp, "GSC query")

    def s_rankings(self, cmp):
        a, b, lab = self.cmps[cmp]
        cur, prev = self._rows("query", a), self._rows("query", b)
        if not cur or not prev:
            return "No query ranking data."
        floor = 30 if cmp == "wow" else 100
        both = [(cur[k][3] - prev[k][3], k) for k in cur.keys() & prev.keys()
                if cur[k][2] >= floor and prev[k][2] >= floor]
        worse = sorted(both, reverse=True)[:N]
        better = sorted(both)[:6]
        out = [f"Ranking changes, {lab} (queries with >= {floor} impressions in both periods; + = worse):",
               "Lost positions:"]
        out += [f"- {k}: pos {prev[k][3]}->{cur[k][3]} ({d:+.1f}), clicks {num(prev[k][1])}->{num(cur[k][1])}"
                for d, k in worse if d > 0] or ["- none"]
        out.append("Gained positions:")
        out += [f"- {k}: pos {prev[k][3]}->{cur[k][3]} ({d:+.1f}), clicks {num(prev[k][1])}->{num(cur[k][1])}"
                for d, k in better if d < 0] or ["- none"]
        gone = sorted(((prev[k][1], k) for k in prev.keys() - cur.keys() if prev[k][1] >= 5), reverse=True)[:5]
        if gone:
            out.append("Queries that disappeared (had clicks before): " +
                       "; ".join(f"{k} ({num(c)} clicks)" for c, k in gone))
        return "\n".join(out)

    def _buckets(self, rows):
        b = {"1-3": 0, "4-10": 0, "11-20": 0, "21+": 0}
        for r in rows.values():
            p = r[3]
            b["1-3" if p <= 3 else "4-10" if p <= 10 else "11-20" if p <= 20 else "21+"] += r[2]
        return b

    def s_ctr(self, cmp):
        a, b, lab = self.cmps[cmp]
        x, y = self.gsc_total(a), self.gsc_total(b)
        out = [f"CTR analysis, {lab}: impressions {pct(x['impr'], y['impr'])}, clicks {pct(x['clicks'], y['clicks'])}, "
               f"CTR {y['ctr']:.2f}%->{x['ctr']:.2f}%, avg position {y['pos']:.1f}->{x['pos']:.1f}."]
        cur, prev = self._rows("query", a), self._rows("query", b)
        if cur and prev:
            bc, bp = self._buckets(cur), self._buckets(prev)
            out.append("Query impressions by position bucket (prev -> cur): " +
                       ", ".join(f"pos {k}: {num(bp[k])}->{num(bc[k])}" for k in bc))
        for dim, label in (("query", "Queries"), ("page", "Pages")):
            c, p = self._rows(dim, a), self._rows(dim, b)
            hits = []
            for k in c.keys() & p.keys():
                ci, pi, cc, pc = c[k][2], p[k][2], c[k][1], p[k][1]
                if pi >= 50 and ci > pi * 1.05 and cc < pc:
                    hits.append((cc - pc, k, c[k], p[k]))
            hits.sort()
            if hits:
                out.append(f"{label} with impressions UP but clicks DOWN:")
                for d, k, cr, pr in hits[:6]:
                    out.append(f"- {k}: impr {num(pr[2])}->{num(cr[2])}, clicks {num(pr[1])}->{num(cr[1])}, "
                               f"CTR {pr[1] / pr[2] * 100:.1f}%->{cr[1] / cr[2] * 100:.1f}%, pos {pr[3]}->{cr[3]}")
        return "\n".join(out)

    def s_top(self, cmp):
        a = self.cmps[cmp][0]
        out = [f"Top performers {rng(self.periods[a])}:"]
        q = sorted(self.dim["query"].get(a, []), key=lambda r: -r[1])[:N]
        pg = sorted(self.dim["page"].get(a, []), key=lambda r: -r[1])[:N]
        out.append("Top pages by GSC clicks: " + "; ".join(f"{short(r[0])} ({num(r[1])} clicks, pos {r[3]})" for r in pg))
        out.append("Top queries by clicks: " + "; ".join(f"{r[0]} ({num(r[1])}, pos {r[3]})" for r in q))
        gp = self.dim["ga_page"].get(a, [])[:N]
        if gp:
            out.append("Top GA4 organic landing pages by sessions: " +
                       "; ".join(f"{r[0]} ({num(r[1])} sessions, {num(r[3])} key events)" for r in gp))
        return "\n".join(out)

    def _brand_lines(self, cur, prev, label) -> list[str]:
        x, y = self.brand_total(cur), self.brand_total(prev)
        return [f"Branded vs non-branded, {label} (exact daily GSC query filter; anonymised queries are in neither):",
                f"- Branded clicks {num(y['b_clicks'])} -> {num(x['b_clicks'])} ({pct(x['b_clicks'], y['b_clicks'])}); "
                f"branded impressions {num(y['b_impr'])} -> {num(x['b_impr'])} ({pct(x['b_impr'], y['b_impr'])})",
                f"- Non-branded clicks {num(y['nb_clicks'])} -> {num(x['nb_clicks'])} ({pct(x['nb_clicks'], y['nb_clicks'])}); "
                f"non-branded impressions {num(y['nb_impr'])} -> {num(x['nb_impr'])} ({pct(x['nb_impr'], y['nb_impr'])})"]

    def s_brand(self, cmp):
        if not self.brand_re:
            return "Branded split unavailable (no brand_terms configured)."
        a, b, lab = self.cmps[cmp]
        if self.brand_daily:
            return "\n".join(self._brand_lines(a, b, lab))

        def split(p):
            br = nb = 0
            for r in self.dim["query"].get(p, []):
                if self.is_branded(r[0]):
                    br += r[1]
                else:
                    nb += r[1]
            return br, nb

        (xb, xn), (yb, yn) = split(a), split(b)
        return (f"Branded vs non-branded clicks, {lab} (query-level data; anonymised queries excluded): "
                f"branded {num(yb)}->{num(xb)} ({pct(xb, yb)}), non-branded {num(yn)}->{num(xn)} ({pct(xn, yn)}).")

    def s_monthly(self, cmp=None):
        """Every month in the 16-month window: the model's long-term memory of the account."""
        months = self.snap["gsc"].get("months") or []
        if not months:
            return "Monthly history unavailable (refresh data)."
        hdr = "Month | GSC clicks | impressions | CTR | avg pos"
        if self.brand_daily:
            hdr += " | branded clicks | non-branded clicks"
        if self.has_ga4:
            hdr += " | GA4 organic sessions | key events"
        out = [f"Monthly history (Search Console {self.first_date} to {self.anchor}; partial months marked *):", hdr]
        full = []  # (label, clicks, sessions) for complete months, to rank deterministically
        for label, s, e in months:
            t = self.gsc_total((s, e))
            partial = "*" if not (s.endswith("-01") and (date.fromisoformat(e) + timedelta(days=1)).day == 1) else ""
            if not partial:
                full.append((label, t["clicks"], self.ga_total((s, e))["sessions"] if self.has_ga4 else 0))
            line = f"{label}{partial} | {num(t['clicks'])} | {num(t['impr'])} | {t['ctr']:.2f}% | {t['pos']:.1f}"
            if self.brand_daily:
                b = self.brand_total((s, e))
                line += f" | {num(b['b_clicks'])} | {num(b['nb_clicks'])}"
            if self.has_ga4:
                g = self.ga_total((s, e))
                line += f" | {num(g['sessions'])} | {num(g['key_events'])}"
            out.append(line)
        if full:  # pre-ranked so the model never has to compare 16 numbers itself
            by_c = sorted(full, key=lambda r: -r[1])
            out.append(f"RANKED (complete months only): best month by clicks {by_c[0][0]} ({num(by_c[0][1])}), "
                       f"2nd {by_c[1][0] if len(by_c) > 1 else '-'} ({num(by_c[1][1]) if len(by_c) > 1 else '-'}), "
                       f"worst {by_c[-1][0]} ({num(by_c[-1][1])}).")
            if self.has_ga4:
                by_s = sorted(full, key=lambda r: -r[2])
                out.append(f"RANKED: best month by GA4 organic sessions {by_s[0][0]} ({num(by_s[0][2])}), "
                           f"worst {by_s[-1][0]} ({num(by_s[-1][2])}).")
        return "\n".join(out)

    BUILDERS = {
        "overview": s_overview, "daily": s_daily, "page_movers": s_page_movers,
        "query_movers": s_query_movers, "rankings": s_rankings, "ctr": s_ctr,
        "top": s_top, "brand": s_brand, "monthly": s_monthly,
    }

    # ------------------------------------------------------------ any-period comparison
    def _agg_monthly(self, dim: str, p: Period) -> dict[str, list]:
        """Sum the monthly top-N tables over the whole months inside p."""
        out: dict[str, list] = {}
        y, m = p.start.year, p.start.month
        while (y, m) <= (p.end.year, p.end.month):
            for r in self.monthly[dim].get(f"{y}-{m:02d}", []):
                k = short(r[0]) if dim != "query" else r[0]
                t = out.setdefault(k, [k, 0.0, 0.0, 0.0])
                if dim == "ga_page":
                    t[1] += r[1]; t[2] += r[3] if len(r) > 3 else 0
                else:
                    t[1] += r[1]; t[2] += r[2]; t[3] += r[3] * r[2]
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        if dim != "ga_page":
            for t in out.values():
                t[3] = round(t[3] / t[2], 1) if t[2] else 0
        return out

    MONTH_LIMIT = {"query": 2000, "page": 1000}

    def dim_table(self, dim: str, p: Period, fetch: bool = True):
        """Exact query/page table for ANY period: a pre-fetched period (WoW/MoM/brief), whole months summed
        from the 16-month tables, or (fetch=True) a live Search Console pull, cached for the session."""
        from .focus import Table
        s, e = p.start.isoformat(), p.end.isoformat()
        for key, (ps, pe) in self.periods.items():
            if (ps, pe) == (s, e) and self.dim[dim].get(key):
                rows = self._rows(dim, key)
                full = len(rows) >= 4990
                return Table(rows, min(r[1] for r in rows.values()) if full and rows else 0)
        if is_whole_months(p):
            months, (y, m) = [], (p.start.year, p.start.month)
            while (y, m) <= (p.end.year, p.end.month):
                months.append(f"{y}-{m:02d}")
                y, m = (y + 1, 1) if m == 12 else (y, m + 1)
            if all(self.monthly[dim].get(mm) for mm in months):
                floor = sum(min(r[1] for r in self.monthly[dim][mm]) for mm in months
                            if len(self.monthly[dim][mm]) >= self.MONTH_LIMIT[dim] - 5)
                return Table(self._agg_monthly(dim, p), floor)
        if (dim, s, e) in self.live:
            return self.live[(dim, s, e)]
        if fetch and self.fetcher and p.start >= date.fromisoformat(self.first_date):
            try:
                data = self.fetcher({"x": (s, e)})
            except Exception:  # noqa: BLE001 - no live data: caller falls back to the general answer
                return None
            for d2 in ("query", "page"):
                rows = {(short(r[0]) if d2 != "query" else r[0]): r for r in data.get(d2, {}).get("x", [])}
                full = len(rows) >= 4990
                self.live[(d2, s, e)] = Table(rows, min(r[1] for r in rows.values()) if full and rows else 0)
            return self.live[(dim, s, e)]
        return None

    # which period-table rows a specific question needs ("how did branded clicks do" != every metric)
    METRIC_ROWS = [
        (r"\b(clicks?|traffic|visits?)\b|क्लिक|ट्रैफिक", ["Clicks"]),
        (r"\bbrand|ब्रांड", ["Clicks", "Branded clicks", "Non-branded clicks"]),
        (r"\bimpression|\bvisibility|इंप्रेशन|इम्प्रेशन", ["Impressions"]),
        (r"\bctr\b|click.?through", ["CTR"]),
        (r"\b(rank\w*|position\w*)\b|रैंक|पोजीशन", ["Avg position"]),
        (r"\b(sessions?|traffic|users?|visitors?|visits?)\b|ट्रैफिक", ["GA4 organic sessions"]),
        (r"\b(conversions?|key events?|leads?|orders?|purchases?|enquir\w*|transactions?)\b", ["GA4 key events"]),
        (r"\b(revenue|sales|income)\b", ["GA4 organic revenue"]),
    ]
    GENERAL_RX = (r"\b(overall|performance|perform\w*|summary|summari\w*|everything|all metrics|report|kaisa|kaise|"
                  r"kesa|kaisi|how (did|was|were|is|are) (we|it|our (site|seo|website|traffic)|things))\b|कैसा|कैसे")

    def filter_table(self, table: dict, question: str) -> dict:
        q = question.lower()
        if re.search(self.GENERAL_RX, q):
            return table
        want: list[str] = []
        for rx, names in self.METRIC_ROWS:
            if re.search(rx, q):
                want += [n for n in names if n not in want]
        nonb = bool(re.search(r"\bnon.?brand", q))
        brand = "brand" in re.sub(r"non.?brand\w*", "", q) or "ब्रांड" in q
        if nonb or brand:
            segs = (["Branded"] if brand else []) + (["Non-branded"] if nonb else [])
            # "non-branded avg position" -> overall + non-branded position, not clicks
            other = [n for n in want if n in ("Impressions", "CTR", "Avg position")]
            want = [n for n in want if not (n.endswith("clicks") and n != "Clicks")] if other else want
            if other and not re.search(r"\b(clicks?|traffic)\b|क्लिक", q):
                want = [n for n in want if n != "Clicks"]
            for n in other:
                want += [f"{s} {n if n == 'CTR' else n.lower()}" for s in segs]
            if not other:
                want += [n for n in ["Clicks"] + [f"{s} clicks" for s in segs] if n not in want]
        rows = [r for r in table["rows"] if r["metric"] in want]
        return {**table, "rows": rows} if rows else table

    def period_table(self, c: Compare) -> dict:
        """Exact metric table for the UI (rendered instantly, no LLM needed)."""
        x, y, z = self.gsc_total(c.cur), self.gsc_total(c.prev), self.gsc_total(c.yoy)
        rows = []
        has_ly = z["days"] > 0  # last-year window inside the 16-month data?

        def add(name, cur, prev, ly, higher_is_better=True, fmt=num, pp=False, absolute=False):
            if pp:
                chg, yoy = f"{cur - prev:+.2f}pp", f"{cur - ly:+.2f}pp"
            elif absolute:
                chg, yoy = (f"{v:+.1f}" if abs(v) >= 0.05 else f"{v:+.2f}" for v in (cur - prev, cur - ly))
            else:
                chg, yoy = pct(cur, prev), pct(cur, ly)
            if not has_ly:
                yoy = "n/a"
            delta = cur - prev
            good = None if not delta else (delta > 0) == higher_is_better
            rows.append({"metric": name, "prev": fmt(prev), "cur": fmt(cur), "chg": chg, "yoy": yoy, "good": good})

        add("Clicks", x["clicks"], y["clicks"], z["clicks"])
        if self.brand_daily:
            bx, by, bz = self.brand_total(c.cur), self.brand_total(c.prev), self.brand_total(c.yoy)
            add("Branded clicks", bx["b_clicks"], by["b_clicks"], bz["b_clicks"])
            add("Non-branded clicks", bx["nb_clicks"], by["nb_clicks"], bz["nb_clicks"])
        segs = []
        if self.brand_daily:
            segs = [("Branded", "b"), ("Non-branded", "nb")]
        add("Impressions", x["impr"], y["impr"], z["impr"])
        for s, k in segs:
            add(f"{s} impressions", bx[f"{k}_impr"], by[f"{k}_impr"], bz[f"{k}_impr"])
        add("CTR", x["ctr"], y["ctr"], z["ctr"], fmt=lambda v: f"{v:.2f}%", pp=True)
        for s, k in segs:
            add(f"{s} CTR", bx[f"{k}_ctr"], by[f"{k}_ctr"], bz[f"{k}_ctr"], fmt=lambda v: f"{v:.2f}%", pp=True)
        add("Avg position", x["pos"], y["pos"], z["pos"], higher_is_better=False, fmt=lambda v: f"{v:.1f}",
            absolute=True)
        if self.brand_has_pos:
            for s, k in segs:
                p = [d[f"{k}_pos"] for d in (bx, by, bz)]
                if p[0] is not None and p[1] is not None:
                    add(f"{s} avg position", p[0], p[1], p[2] if p[2] is not None else p[0],
                        higher_is_better=False, fmt=lambda v: f"{v:.1f}", absolute=True)
                    if p[2] is None:
                        rows[-1]["yoy"] = "n/a"
        if self.has_ga4:
            g, h, k = self.ga_total(c.cur), self.ga_total(c.prev), self.ga_total(c.yoy)
            add("GA4 organic sessions", g["sessions"], h["sessions"], k["sessions"])
            add("GA4 key events", g["key_events"], h["key_events"], k["key_events"])
            if g["revenue"] or h["revenue"]:
                add("GA4 organic revenue", g["revenue"], h["revenue"], k["revenue"])
        return {"cur": c.cur.label(), "prev": c.prev.label(), "yoy": c.yoy.label(), "rows": rows}

    def period_section(self, c: Compare) -> str:
        cur, prev, yoy = c.cur, c.prev, c.yoy
        x, y, z = self.gsc_total(cur), self.gsc_total(prev), self.gsc_total(yoy)
        first = date.fromisoformat(self.first_date)
        anchor = date.fromisoformat(self.anchor)
        out = [f"PERIOD COMPARISON ({c.how}): CURRENT {cur.label()} vs PREVIOUS {prev.label()}"
               f" (and vs same period last year {yoy.label()}).",
               "Format per metric: previous -> current (change) | YoY change."]
        notes = []
        if cur.end > anchor:
            notes.append(f"current period only has data through {self.anchor}")
        for nm, p in (("current", cur), ("previous", prev), ("last-year", yoy)):
            if p.start < first:
                notes.append(f"{nm} period starts before the first available data ({self.first_date})"
                             + ("; its numbers are incomplete" if p.end >= first else "; no data for it"))
        if notes:
            out.append("DATA NOTES: " + "; ".join(notes) + ".")

        def line(name, a, b, c_):
            return f"- {name}: {num(b)} -> {num(a)} ({pct(a, b)}) | YoY {pct(a, c_)}"

        out.append(line("GSC clicks", x["clicks"], y["clicks"], z["clicks"]))
        out.append(line("GSC impressions", x["impr"], y["impr"], z["impr"]))
        out.append(f"- CTR: {y['ctr']:.2f}% -> {x['ctr']:.2f}% ({x['ctr'] - y['ctr']:+.2f}pp) | YoY {x['ctr'] - z['ctr']:+.2f}pp")
        out.append(f"- Avg position: {y['pos']:.1f} -> {x['pos']:.1f} ({x['pos'] - y['pos']:+.1f}; lower is better)"
                   f" | last year {z['pos']:.1f}")
        if self.brand_daily:
            bx, by, bz = self.brand_total(cur), self.brand_total(prev), self.brand_total(yoy)
            out.append(line("Branded clicks", bx["b_clicks"], by["b_clicks"], bz["b_clicks"]))
            out.append(line("Non-branded clicks", bx["nb_clicks"], by["nb_clicks"], bz["nb_clicks"]))
            out.append(line("Branded impressions", bx["b_impr"], by["b_impr"], bz["b_impr"]))
            out.append(line("Non-branded impressions", bx["nb_impr"], by["nb_impr"], bz["nb_impr"]))
            for s, k in (("Branded", "b"), ("Non-branded", "nb")):
                out.append(f"- {s} CTR: {by[k + '_ctr']:.2f}% -> {bx[k + '_ctr']:.2f}% "
                           f"({bx[k + '_ctr'] - by[k + '_ctr']:+.2f}pp)")
                if bx[k + "_pos"] is not None and by[k + "_pos"] is not None:
                    ly = f" | last year {bz[k + '_pos']:.1f}" if bz[k + "_pos"] is not None else ""
                    out.append(f"- {s} avg position: {by[k + '_pos']:.1f} -> {bx[k + '_pos']:.1f} "
                               f"({bx[k + '_pos'] - by[k + '_pos']:+.1f}; lower is better){ly}")
            tot = bx["b_clicks"] + bx["nb_clicks"]
            if tot:
                out.append(f"- Branded share of (non-anonymised) clicks: {bx['b_clicks'] / tot * 100:.1f}%")
            hx, hy = x["clicks"] - tot, y["clicks"] - by["b_clicks"] - by["nb_clicks"]
            out.append(f"- Anonymised-query clicks (Google hides rare queries; counted in total clicks but in neither "
                       f"branded nor non-branded): {num(hy)} -> {num(hx)}")
        dx, dy = self.device_total(cur), self.device_total(prev)
        if dx:
            out.append("- Clicks by device: " + "; ".join(
                f"{k} {num(dy.get(k, {}).get('clicks', 0))} -> {num(v['clicks'])} ({pct(v['clicks'], dy.get(k, {}).get('clicks', 0))})"
                for k, v in sorted(dx.items(), key=lambda kv: -kv[1]["clicks"])))
        if self.has_ga4:
            g, h, k = self.ga_total(cur), self.ga_total(prev), self.ga_total(yoy)
            out.append(line("GA4 organic sessions", g["sessions"], h["sessions"], k["sessions"]))
            out.append(line("GA4 organic users", g["users"], h["users"], k["users"]))
            out.append(line("GA4 key events (conversions)", g["key_events"], h["key_events"], k["key_events"]))
            if g["revenue"] or h["revenue"]:
                out.append(line("GA4 organic revenue", g["revenue"], h["revenue"], k["revenue"]))
            out.append(f"- GA4 engagement rate: {h['eng_rate']:.1f}% -> {g['eng_rate']:.1f}%; "
                       f"conversion rate {h['cvr']:.2f}% -> {g['cvr']:.2f}%")
        # biggest movers between the two periods (whole months only, from monthly tables)
        if is_whole_months(cur) and is_whole_months(prev) and self.monthly["query"]:
            for dim, label in (("query", "Queries"), ("page", "Pages")):
                a, b = self._agg_monthly(dim, cur), self._agg_monthly(dim, prev)
                deltas = sorted(((a.get(k, [k, 0, 0, 0])[1] - b.get(k, [k, 0, 0, 0])[1], k) for k in set(a) | set(b)))
                lose = [t for t in deltas if t[0] < 0][:5]
                gain = [t for t in reversed(deltas) if t[0] > 0][:5]

                def fmt(d, k, dim=dim):
                    ra, rb = a.get(k, [k, 0, 0, 0]), b.get(k, [k, 0, 0, 0])
                    tag = " [branded]" if dim == "query" and self.is_branded(k) else ""
                    return f"{k}{tag} {num(rb[1])}->{num(ra[1])} ({d:+,.0f}; pos {rb[3] or '-'}->{ra[3] or '-'})"
                out.append(f"{label} gaining most clicks: " + ("; ".join(fmt(*t) for t in gain) or "none"))
                out.append(f"{label} losing most clicks: " + ("; ".join(fmt(*t) for t in lose) or "none"))
                if dim == "query":
                    nb_lose = [t for t in deltas if t[0] < 0 and not self.is_branded(t[1])][:5]
                    nb_gain = [t for t in reversed(deltas) if t[0] > 0 and not self.is_branded(t[1])][:5]
                    out.append("Non-branded queries gaining most clicks: " + ("; ".join(fmt(*t) for t in nb_gain) or "none"))
                    out.append("Non-branded queries losing most clicks: " + ("; ".join(fmt(*t) for t in nb_lose) or "none"))
            if self.monthly["ga_page"]:
                a, b = self._agg_monthly("ga_page", cur), self._agg_monthly("ga_page", prev)
                deltas = sorted(((a.get(k, [k, 0, 0])[1] - b.get(k, [k, 0, 0])[1], k) for k in set(a) | set(b)))
                out.append("GA4 landing pages gaining most sessions: " + "; ".join(
                    f"{k} ({d:+,.0f})" for d, k in reversed(deltas[-5:]) if d > 0))
                out.append("GA4 landing pages losing most sessions: " + "; ".join(
                    f"{k} ({d:+,.0f})" for d, k in deltas[:5] if d < 0))
        return "\n".join(out)

    # ------------------------------------------------------------ routing
    # Specific topics first; the broad "why" diagnostic pack last, so a question like
    # "which keywords lost rankings" keeps its rankings section within the 6-section cap.
    # English | Hinglish (romanised) | Hindi (Devanagari, no \b: matras break word boundaries)
    ROUTES = [
        (r"\b(page|url|landing|blog|article|section|categor|product|panna|panne)|पेज|पन्न|ब्लॉग|प्रोडक्ट",
         ["page_movers", "top"]),
        (r"\b(keyword|query|queries|term|rank|position|serp)|कीवर्ड|रैंक|पोजीशन|पोज़िशन",
         ["query_movers", "rankings"]),
        (r"\b(ctr|click.?through|impression)|इंप्रेशन|इम्प्रेशन|सीटीआर", ["ctr"]),
        (r"\b(brand)|ब्रांड", ["brand"]),
        (r"\b(top|best|most|highest|leading|biggest|sabse|zyada|jyada)|सबसे|टॉप", ["top"]),
        (r"\b(grow|increas|gain|improv|up\b|win|badh|badha|badhe)|बढ़|बढ", ["page_movers", "query_movers"]),
        (r"\b(day|daily|yesterday|when|din|kal\b)|दिन|कल\b", ["daily"]),
        (r"\b(why|reason|cause|declin|drop|dip|fell|fall|down|lost|loss|decreas|visib|happen|explain|"
         r"kyun|kyu|kyon|kyo|gira|giri|gir\b|girna|ghat|kam\b|wajah|neeche|kaise)"
         r"|क्यों|क्यूं|गिर|कम|घट|वजह|कारण|नीचे|कैसे",
         ["daily", "brand", "page_movers", "query_movers", "ctr"]),
    ]

    def route(self, question: str) -> tuple[str, list[str]]:
        q = question.lower()
        default = "brief" if self.brief else "wow"  # with a brief, unspecified period = meeting period
        if re.search(r"\b(yoy|year|annual|last year|same time|saal)|साल|वर्ष", q):
            cmp = "yoy"
        elif re.search(r"\b(mom|month|30 days|28 days|quarter|mahin|mahine)|महीन|मंथ", q):
            cmp = "mom"
        elif not self.brief and re.search(r"\b(this|last|past|previous)\s+week|\bwow\b", q):
            cmp = "wow"
        else:
            cmp = default
        names = ["overview"]
        if re.search(r"\b(trend|history|histor|over time|since|all time|best month|worst month|peak|season|"
                     r"growth|grown|journey|overall|so far|16 months|long term)|ट्रेंड|अब तक", q):
            names.append("monthly")
        for pattern, secs in self.ROUTES:
            if re.search(pattern, q):
                names += [s for s in secs if s not in names]
        if len(names) == 1:  # nothing matched: give a broad but bounded pack
            names += ["page_movers", "query_movers", "top"]
        return cmp, names[:6]

    def context_for(self, question: str, planner=None) -> tuple[str, list[str], str]:
        text, names, cmp, _ = self.context_and_table(question, planner)
        return text, names, cmp

    def context_and_table(self, question: str, planner=None) -> tuple[str, list[str], str, dict | None]:
        """planner(system, user) -> dict : optional LLM used only when the date parser can't
        resolve a clearly time-related question. Returns (facts, sections, label, metric table|None)."""
        anchor = date.fromisoformat(self.anchor)
        compare = parse(question, anchor)
        if compare is None and planner and needs_llm(question):
            compare = llm_plan(question, anchor, date.fromisoformat(self.first_date), planner)
        # "best month in the last 16 months" etc.: the comparison window has no data -> answer from history
        if compare and (compare.prev.end < date.fromisoformat(self.first_date) or
                        re.search(r"\b(best|worst|peak|highest|lowest)\s+(month|quarter|week)", question.lower())):
            compare = None
        header = (f"Client: {self.client}. Data available: Search Console {self.first_date} to {self.anchor}"
                  + (", GA4 organic for the same window" if self.has_ga4 else ", no GA4") +
                  ". GSC lags 2-3 days.")
        if self.brief:
            bc = self.brief["compare"]
            header += (f"\nThis meeting is about {bc.cur.label()} vs {bc.prev.label()} "
                       f"(sections labelled MEETING PERIOD).")
        # specific list questions ("top queries where clicks dropped in Nov") -> one exact focused table
        intent = focus.detect(question)
        if intent:
            cur, prev = focus.resolve_periods(self, compare, self.route(question)[0])
            built = focus.build(self, intent, cur, prev)
            if built:
                tables, ftext = built
                return (header + "\n\n" + ftext, ["focus"], f"{cur.label()} vs {prev.label()}", tables)
        if compare:
            parts = [header, self.period_section(compare)]
            names = ["period"]
            # questions about the brief period also get its page/query/ranking detail
            if self.brief and (compare.cur.start, compare.cur.end) == (self.brief["compare"].cur.start,
                                                                       self.brief["compare"].cur.end):
                _, routed = self.route(question)
                extra = [n for n in routed if n not in ("overview",)][:3] or ["page_movers", "query_movers"]
                parts += [self.sections[(n, "brief")] for n in extra if (n, "brief") in self.sections]
                names += extra
            parts.append(self.sections[("monthly", "wow")])
            names.append("monthly")
            return ("\n\n".join(parts), names,
                    compare.cur.label() + " vs " + compare.prev.label(),
                    self.filter_table(self.period_table(compare), question))
        cmp, names = self.route(question)
        text = "\n\n".join([header] + [self.sections[(n, cmp)] for n in names])
        table = None
        if cmp == "brief":  # meeting-period question: show its exact metric table too
            table = self.filter_table(self.period_table(self.brief["compare"]), question)
            text ="\n\n".join([header, self.period_section(self.brief["compare"])] +
                               [self.sections[(n, cmp)] for n in names if n != "overview"])
        label = self.cmps[cmp][2].split(" = ")[0] if cmp != "brief" else \
            f"{self.brief['compare'].cur.label()} vs {self.brief['compare'].prev.label()}"
        return text, names, label if cmp == "brief" else cmp, table

    def meta(self) -> dict:
        return {"client": self.client, "anchor": self.anchor, "fetched_at": self.snap.get("fetched_at"),
                "has_ga4": self.has_ga4, "errors": self.snap.get("errors", []),
                "demo": self.snap.get("demo", False)}
