"""Pre-fetch GA4 + Search Console data into a local snapshot (data/<client>.json).

This runs BEFORE the call (or on the Refresh button). During the call we never
hit Google APIs — answers come from the in-memory snapshot, which is what keeps
the live path inside the latency budget.
"""
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from .config import CLIENT_SECRET_FILE, TOKEN_FILE, snapshot_path

SCOPES = [
    "https://www.googleapis.com/auth/analytics.readonly",
    "https://www.googleapis.com/auth/webmasters.readonly",
]

HISTORY_DAYS = 485  # GSC keeps ~16 months
DIM_ROWS = 5000


# ---------------------------------------------------------------- auth
def get_creds() -> Credentials:
    creds = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
            return creds
        except RefreshError:
            creds = None
    if not CLIENT_SECRET_FILE.exists():
        raise RuntimeError(
            f"Google OAuth file not found: {CLIENT_SECRET_FILE.name}. "
            "Create a Desktop OAuth client in Google Cloud Console and save it there (see README)."
        )
    if os.getenv("RENDER") or os.getenv("HEADLESS"):
        raise RuntimeError(
            "Google token.json is missing or expired on this server. "
            "Run `app.cli auth` locally and update GOOGLE_TOKEN_JSON in Render Environment Variables."
        )
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET_FILE), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent")
    TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
    return creds


def _svc(name: str, version: str):
    return build(name, version, credentials=get_creds(), cache_discovery=False)


def list_sources() -> dict:
    """GSC sites + GA4 properties the logged-in Google account can see."""
    out = {"gsc_sites": [], "ga4_properties": [], "errors": []}
    try:
        sites = _svc("searchconsole", "v1").sites().list().execute().get("siteEntry", [])
        out["gsc_sites"] = sorted(s["siteUrl"] for s in sites)
    except Exception as e:  # noqa: BLE001
        out["errors"].append(f"GSC: {e}")
    try:
        admin = _svc("analyticsadmin", "v1beta")
        req = admin.accountSummaries().list(pageSize=200)
        while req is not None:
            resp = req.execute()
            for acc in resp.get("accountSummaries", []):
                for p in acc.get("propertySummaries", []):
                    out["ga4_properties"].append(
                        {"id": p["property"].split("/")[-1], "name": p.get("displayName"),
                         "account": acc.get("displayName")}
                    )
            req = admin.accountSummaries().list_next(req, resp)
    except Exception as e:  # noqa: BLE001
        out["errors"].append(f"GA4 Admin (enable 'Google Analytics Admin API' to list properties): {e}")
    return out


# ---------------------------------------------------------------- periods
def build_periods(anchor: date) -> dict[str, list[str]]:
    d = lambda n: (anchor - timedelta(days=n)).isoformat()  # noqa: E731
    return {
        "w0": [d(6), d(0)],          # last 7 complete days
        "w1": [d(13), d(7)],         # previous 7
        "m0": [d(27), d(0)],         # last 28
        "m1": [d(55), d(28)],        # previous 28
        "y1": [d(27 + 364), d(364)], # same 28 days last year (weekday-aligned)
    }


# ---------------------------------------------------------------- GSC
_local = threading.local()


def _tsvc(name: str, version: str):
    """One API client per worker thread (googleapiclient objects are not thread-safe)."""
    key = f"{name}_{version}"
    if not hasattr(_local, key):
        setattr(_local, key, _svc(name, version))
    return getattr(_local, key)


def _gsc_query(svc, site, start, end, dims, limit=DIM_ROWS, query_filter=None):
    body = {"startDate": start, "endDate": end, "dimensions": dims, "rowLimit": limit, "type": "web"}
    if query_filter:
        op, expr = query_filter
        body["dimensionFilterGroups"] = [{"filters": [{"dimension": "query", "operator": op, "expression": expr}]}]
    return svc.searchanalytics().query(siteUrl=site, body=body).execute().get("rows", [])


def _row(r):
    return [r["keys"][0], r["clicks"], r["impressions"], round(r["position"], 2)]


def brand_regex(terms: list[str]) -> str | None:
    """RE2 regex for GSC's includingRegex / excludingRegex query filter."""
    meta = set(r"\.^$*+?()[]{}|")
    esc = ["".join("\\" + ch if ch in meta else ch for ch in t.strip().lower()) for t in terms if t.strip()]
    return "(?i)(" + "|".join(esc) + ")" if esc else None


def month_windows(anchor: date, first: date) -> list[tuple[str, str, str]]:
    """(label 'YYYY-MM', start, end) for each month from `first` to anchor, clipped to the data."""
    out, y, m = [], first.year, first.month
    while (y, m) <= (anchor.year, anchor.month):
        start = max(date(y, m, 1), first)
        nxt = date(y + (m == 12), m % 12 + 1, 1)
        end = min(nxt - timedelta(days=1), anchor)
        out.append((f"{y}-{m:02d}", start.isoformat(), end.isoformat()))
        y, m = nxt.year, nxt.month
    return out


def effective_brand_regex(client: dict) -> str | None:
    """The client's agreed brand regex (clients.yaml brand_regex, from the Project Brand Regex sheet) wins;
    otherwise one is built from brand_terms."""
    return (client.get("brand_regex") or "").strip() or brand_regex(client.get("brand_terms") or [])


def fetch_gsc(site: str, brand_terms: list[str] | None = None, brand_rx: str | None = None) -> dict:
    today = date.today()
    hist_start = (today - timedelta(days=HISTORY_DAYS)).isoformat()
    svc = _tsvc("searchconsole", "v1")
    daily_rows = _gsc_query(svc, site, hist_start, today.isoformat(), ["date"], 25000)
    if not daily_rows:
        raise RuntimeError(f"Search Console returned no data for {site}")
    daily = sorted(_row(r) for r in daily_rows)
    anchor = date.fromisoformat(daily[-1][0])
    first = date.fromisoformat(daily[0][0])
    periods = build_periods(anchor)
    months = month_windows(anchor, first)
    rx = brand_rx or brand_regex(brand_terms or [])
    end = anchor.isoformat()

    # Every job is independent: run them in parallel (GSC allows ~1,200 queries/min per site).
    jobs: dict[tuple, tuple] = {}
    for dim in ("query", "page"):
        for p, (s, e) in periods.items():
            jobs[("period", dim, p)] = (s, e, [dim], DIM_ROWS, None)
        for label, s, e in months:
            jobs[("month", dim, label)] = (s, e, [dim], 2000 if dim == "query" else 1000, None)
    jobs[("device",)] = (hist_start, end, ["date", "device"], 25000, None)
    if rx:
        jobs[("brand", "b")] = (hist_start, end, ["date"], 25000, ("includingRegex", rx))
        jobs[("brand", "nb")] = (hist_start, end, ["date"], 25000, ("excludingRegex", rx))

    def run(args):
        s, e, dims, limit, flt = args
        return _gsc_query(_tsvc("searchconsole", "v1"), site, s, e, dims, limit, flt)

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = dict(zip(jobs, pool.map(run, jobs.values())))

    out = {"anchor": end, "periods": periods, "daily": daily, "query": {}, "page": {},
           "monthly": {"query": {}, "page": {}}, "months": [[m[0], m[1], m[2]] for m in months],
           "device_daily": [], "brand_daily": [], "brand_regex": rx}
    for key, rows in results.items():
        if key[0] == "period":
            out[key[1]][key[2]] = [_row(r) for r in rows]
        elif key[0] == "month":
            out["monthly"][key[1]][key[2]] = [_row(r) for r in rows]
        elif key[0] == "device":
            out["device_daily"] = sorted([r["keys"][0], r["keys"][1].lower(), r["clicks"], r["impressions"],
                                          round(r["position"], 2)] for r in rows)
    if rx:  # [date, b clicks, b impr, nb clicks, nb impr, b position, nb position]
        b = {r["keys"][0]: r for r in results[("brand", "b")]}
        nb = {r["keys"][0]: r for r in results[("brand", "nb")]}
        for d in sorted(set(b) | set(nb)):
            out["brand_daily"].append([d, b[d]["clicks"] if d in b else 0, b[d]["impressions"] if d in b else 0,
                                       nb[d]["clicks"] if d in nb else 0, nb[d]["impressions"] if d in nb else 0,
                                       round(b[d]["position"], 2) if d in b else 0,
                                       round(nb[d]["position"], 2) if d in nb else 0])
    return out


# ---------------------------------------------------------------- GA4
ORGANIC = {"filter": {"fieldName": "sessionDefaultChannelGroup",
                      "stringFilter": {"value": "Organic Search"}}}


def _ga4_report(svc, prop, start, end, dims, metrics, limit=100000):
    body = {
        "dateRanges": [{"startDate": start, "endDate": end}],
        "dimensions": [{"name": d} for d in dims],
        "metrics": [{"name": m} for m in metrics],
        "dimensionFilter": ORGANIC,
        "limit": limit,
    }
    if dims and dims[0] != "date":
        body["orderBys"] = [{"metric": {"metricName": metrics[0]}, "desc": True}]
    resp = svc.properties().runReport(property=f"properties/{prop}", body=body).execute()
    rows = []
    for r in resp.get("rows", []):
        keys = [v["value"] for v in r.get("dimensionValues", [])]
        vals = [float(v["value"]) for v in r.get("metricValues", [])]
        rows.append(keys + vals)
    return rows


def fetch_ga4(prop: str, periods: dict, anchor: str) -> dict:
    svc = _svc("analyticsdata", "v1beta")
    start = (date.fromisoformat(anchor) - timedelta(days=HISTORY_DAYS)).isoformat()
    metrics = ["sessions", "totalUsers", "engagedSessions", "keyEvents", "totalRevenue"]
    try:
        raw = _ga4_report(svc, prop, start, anchor, ["date"], metrics)
    except Exception:  # older properties may reject keyEvents/revenue
        metrics = ["sessions", "totalUsers", "engagedSessions"]
        raw = _ga4_report(svc, prop, start, anchor, ["date"], metrics)
    daily = []
    for r in raw:
        d = r[0]
        vals = r[1:] + [0.0] * (5 - len(r[1:]))
        daily.append([f"{d[:4]}-{d[4:6]}-{d[6:]}", *vals])
    daily.sort()
    page_metrics = ["sessions", "totalUsers", "keyEvents"] if "keyEvents" in metrics else ["sessions", "totalUsers"]
    pages = {}
    for p, (s, e) in periods.items():
        rows = _ga4_report(svc, prop, s, e, ["landingPage"], page_metrics, limit=1000)
        pages[p] = [r + [0.0] * (4 - len(r)) for r in rows]
    # 16 months of organic landing pages by month, in ONE request (top 300 per month kept)
    monthly: dict[str, list] = {}
    for r in _ga4_report(svc, prop, start, anchor, ["yearMonth", "landingPage"], page_metrics, limit=60000):
        ym = f"{r[0][:4]}-{r[0][4:]}"
        rows = monthly.setdefault(ym, [])
        if len(rows) < 300:
            rows.append(r[1:] + [0.0] * (4 - len(r[1:])))
    return {"daily": daily, "page": pages, "monthly_page": monthly}


# ---------------------------------------------------------------- exact ranges (meeting brief)
def fetch_range(client: dict, ranges: dict[str, tuple[str, str]]) -> dict:
    """Query/page (GSC) and landing-page (GA4) tables for arbitrary date ranges, e.g. the
    brief's 'Week 71 (1-7 Nov)' and the week before. Called once when the brief is prepared."""
    if client.get("demo"):
        return {"query": {}, "page": {}, "ga_page": {}}
    site, prop = client["gsc_site"], client.get("ga4_property")
    jobs = []
    for key, (s, e) in ranges.items():
        jobs += [("query", key, s, e), ("page", key, s, e)]
        if prop:
            jobs.append(("ga_page", key, s, e))

    def run(job):
        kind, key, s, e = job
        if kind == "ga_page":
            try:
                rows = _ga4_report(_tsvc("analyticsdata", "v1beta"), str(prop), s, e, ["landingPage"],
                                   ["sessions", "totalUsers", "keyEvents"], limit=1000)
            except Exception:  # noqa: BLE001
                rows = []
            return [r + [0.0] * (4 - len(r)) for r in rows]
        return [_row(r) for r in _gsc_query(_tsvc("searchconsole", "v1"), site, s, e, [kind], DIM_ROWS)]

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(run, jobs))
    out = {"query": {}, "page": {}, "ga_page": {}}
    for (kind, key, _, _), rows in zip(jobs, results):
        out[kind][key] = rows
    return out


# ---------------------------------------------------------------- snapshot
def prefetch(client: dict) -> dict:
    """Fetch everything for one client and save the snapshot. Returns it."""
    if client.get("demo"):
        from .demo import build_demo_snapshot
        snap = build_demo_snapshot(client["name"])
    else:
        errors = []
        gsc = fetch_gsc(client["gsc_site"], client.get("brand_terms"), effective_brand_regex(client))
        ga4 = {"daily": [], "page": {}}
        if client.get("ga4_property"):
            try:
                ga4 = fetch_ga4(str(client["ga4_property"]), gsc["periods"], gsc["anchor"])
            except Exception as e:  # noqa: BLE001
                errors.append(f"GA4: {e}")
        snap = {
            "client": client["name"],
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
            "anchor": gsc.pop("anchor"),
            "periods": gsc.pop("periods"),
            "gsc": gsc,
            "ga4": ga4,
            "errors": errors,
        }
    snapshot_path(client["name"]).write_text(json.dumps(snap), encoding="utf-8")
    return snap


def load_snapshot(name: str) -> dict | None:
    p = snapshot_path(name)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None
