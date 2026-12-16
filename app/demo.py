"""Synthetic snapshot so the assistant can be tried without Google access.

Fictional outdoor-gear brand "Northpeak". Story baked into the data: the last
~10 days lost clicks while impressions rose, mostly from two blog pages losing
rankings plus a CTR squeeze on a head term. All numbers are made up.
"""
import math
import random
from datetime import date, datetime, timedelta

from .google_data import HISTORY_DAYS, build_periods

DOMAIN = "https://www.northpeak-demo.com"

PAGES = [  # path, share of clicks, recent multiplier (w0), position
    ("/", 0.16, 0.97, 2.1),
    ("/blog/best-hiking-boots-for-beginners", 0.09, 0.52, 6.8),
    ("/blog/how-to-layer-for-winter-hiking", 0.07, 0.61, 7.4),
    ("/collections/hiking-boots", 0.08, 0.95, 5.2),
    ("/collections/rain-jackets", 0.06, 1.04, 6.1),
    ("/collections/backpacks", 0.05, 1.10, 7.9),
    ("/products/summit-gtx-boot", 0.04, 0.98, 4.3),
    ("/blog/waterproof-vs-water-resistant", 0.04, 1.35, 5.6),
    ("/blog/trail-running-shoes-guide", 0.035, 0.90, 9.2),
    ("/collections/sleeping-bags", 0.03, 1.18, 8.4),
    ("/blog/camping-checklist", 0.03, 0.99, 6.6),
    ("/products/storm-shell-jacket", 0.025, 1.02, 5.9),
    ("/collections/trekking-poles", 0.02, 0.93, 10.4),
    ("/blog/how-to-clean-hiking-boots", 0.02, 1.06, 4.8),
    ("/pages/size-guide", 0.015, 1.0, 3.9),
]
QUERIES = [  # query, share, recent multiplier, position, recent position, impression mult
    ("northpeak", 0.10, 0.98, 1.1, 1.1, 1.0),
    ("northpeak boots", 0.035, 0.97, 1.3, 1.3, 1.0),
    ("best hiking boots for beginners", 0.05, 0.45, 4.2, 8.9, 0.95),
    ("hiking boots", 0.045, 0.72, 5.1, 5.3, 1.38),
    ("how to layer for winter hiking", 0.035, 0.58, 3.6, 7.2, 0.9),
    ("winter hiking layers", 0.02, 0.66, 5.0, 8.1, 0.92),
    ("rain jacket women", 0.03, 1.03, 6.2, 6.0, 1.05),
    ("waterproof vs water resistant", 0.03, 1.40, 4.9, 3.1, 1.2),
    ("hiking backpack 30l", 0.02, 1.12, 8.1, 7.0, 1.1),
    ("trail running shoes", 0.02, 0.88, 11.3, 12.0, 1.3),
    ("camping checklist", 0.02, 1.0, 6.4, 6.3, 1.0),
    ("sleeping bag for winter", 0.018, 1.2, 9.0, 7.8, 1.15),
    ("how to clean hiking boots", 0.017, 1.05, 4.4, 4.2, 1.0),
    ("trekking poles", 0.015, 0.92, 10.1, 10.8, 1.0),
    ("best rain jacket", 0.015, 0.80, 7.2, 7.1, 1.45),
    ("summit gtx boot review", 0.012, 1.0, 3.0, 3.1, 1.0),
    ("hiking gear list", 0.01, 0.95, 12.5, 13.0, 1.6),
    ("best hiking boots", 0.01, 0.70, 14.2, 18.5, 1.9),
]


def _daily_clicks(d: date, anchor: date, rnd: random.Random) -> tuple[float, float, float]:
    t = (d - (anchor - timedelta(days=HISTORY_DAYS))).days
    season = 1 + 0.18 * math.sin((d.timetuple().tm_yday - 300) / 365 * 2 * math.pi)
    week = 0.78 if d.weekday() >= 5 else 1.0
    trend = 0.85 + 0.30 * t / HISTORY_DAYS
    clicks = 1500 * season * week * trend * rnd.uniform(0.93, 1.07)
    impr = clicks * 28 * rnd.uniform(0.95, 1.05)
    pos = 11.5 + rnd.uniform(-0.4, 0.4)
    days_ago = (anchor - d).days
    if days_ago < 10:  # the recent "incident"
        clicks *= 0.80
        impr *= 1.09
        pos += 0.9
    return round(clicks), round(impr), round(pos, 2)


def _period_weight(p: str) -> float:
    return {"w0": 1.0, "m0": 0.45}.get(p, 0.0)  # how much of the incident each period contains


def build_demo_snapshot(name: str) -> dict:
    rnd = random.Random(42)
    anchor = date.today() - timedelta(days=3)
    periods = build_periods(anchor)
    daily, ga_daily = [], []
    for i in range(HISTORY_DAYS, -1, -1):
        d = anchor - timedelta(days=i)
        c, im, pos = _daily_clicks(d, anchor, rnd)
        daily.append([d.isoformat(), c, im, pos])
        s = c * rnd.uniform(1.05, 1.15)
        ga_daily.append([d.isoformat(), round(s), round(s * 0.82), round(s * 0.61),
                         round(s * 0.021), round(s * 0.021 * 74, 2)])
    by_date = {r[0]: r for r in daily}

    def total(p):
        s, e = date.fromisoformat(periods[p][0]), date.fromisoformat(periods[p][1])
        return sum(by_date[(s + timedelta(days=k)).isoformat()][1] for k in range((e - s).days + 1))

    q_rows, p_rows, ga_rows = {}, {}, {}
    for p in periods:
        tot, w = total(p), _period_weight(p)
        p_rows[p], ga_rows[p], q_rows[p] = [], [], []
        for path, share, mult, pos in PAGES:
            m = 1 + (mult - 1) * w
            c = tot * share * m * rnd.uniform(0.96, 1.04)
            ctr = 0.045 * (1.4 if pos < 4 else 1.0)
            impr = c / ctr * (1.06 if w and mult < 0.8 else 1.0)
            ppos = round(pos + (2.8 * w if mult < 0.7 else (-0.6 * w if mult > 1.2 else 0)) + rnd.uniform(-0.2, 0.2), 1)
            p_rows[p].append([DOMAIN + path, round(c), round(impr), ppos])
            sess = c * 1.1
            ga_rows[p].append([path, round(sess), round(sess * 0.84), round(sess * 0.02)])
        for q, share, mult, pos, rpos, imult in QUERIES:
            m = 1 + (mult - 1) * w
            c = tot * share * m * rnd.uniform(0.96, 1.04)
            base_ctr = 0.30 if pos < 1.5 else 0.12 if pos < 4 else 0.05 if pos < 8 else 0.015
            impr = tot * share / base_ctr * (1 + (imult - 1) * w)
            qpos = round(pos + (rpos - pos) * w + rnd.uniform(-0.15, 0.15), 1)
            q_rows[p].append([q, round(c), round(impr), qpos])
        ga_rows[p].sort(key=lambda r: -r[1])

    return {
        "client": name,
        "demo": True,
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "anchor": anchor.isoformat(),
        "periods": periods,
        "gsc": {"daily": daily, "query": q_rows, "page": p_rows},
        "ga4": {"daily": ga_daily, "page": ga_rows},
        "errors": [],
    }
