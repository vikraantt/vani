"""Attendees: who is on the call and which side they are on (client / our team).

Phase 1 of speaker-aware notes (no Teams / Fireflies needed):
- our team is entered once for all clients   -> data/people/_our_team.json
- each client's people are remembered        -> data/people/<client>.json
- names heard during a call (or found in past MoMs) are offered as one-click suggestions.

Switch the whole feature off with SPEAKER_NOTES=0 in .env (notes go back to the previous format).
"""
import json
import os
import re
import threading

from . import llm
from .config import DATA_DIR

ENABLED = os.getenv("SPEAKER_NOTES", "1").strip() != "0"

PEOPLE_DIR = DATA_DIR / "people"
PEOPLE_DIR.mkdir(exist_ok=True)
TEAM_FILE = PEOPLE_DIR / "_our_team.json"
_lock = threading.Lock()
_pending: dict[str, dict[str, str]] = {}   # client -> {name: side} suggestions not yet accepted

PEOPLE_LINE_RX = re.compile(r"^\s*\**PEOPLE:?\**:?\s*(.*)$", re.I | re.M)


def _safe(name: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in name).strip("_").lower()


def clean(name: str) -> str:
    name = re.sub(r"\s+", " ", re.sub(r"[^\w .'\-]", "", name or "", flags=re.U)).strip(" .-'")
    return name[:40]


def _key(name: str) -> str:
    return clean(name).lower()


def _read(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _uniq(names) -> list[str]:
    out, seen = [], set()
    for n in names or []:
        n = clean(n)
        if n and _key(n) not in seen:
            seen.add(_key(n)); out.append(n)
    return out


# ---------------------------------------------------------------- storage
def load_team() -> dict:
    d = _read(TEAM_FILE, {})
    return {"me": clean(d.get("me", "")), "team": _uniq(d.get("team", []))}


def save_team(me: str | None = None, team: list[str] | None = None) -> dict:
    with _lock:
        d = load_team()
        if me is not None:
            d["me"] = clean(me)
        if team is not None:
            d["team"] = _uniq(team)
        _write(TEAM_FILE, d)
        return d


def _client_file(client: str):
    return PEOPLE_DIR / f"{_safe(client)}.json"


def load_client(client: str) -> dict:
    d = _read(_client_file(client), {})
    return {"people": _uniq(d.get("people", [])), "dismissed": _uniq(d.get("dismissed", []))}


def save_client(client: str, people: list[str] | None = None, dismissed: list[str] | None = None) -> dict:
    with _lock:
        d = load_client(client)
        if people is not None:
            d["people"] = _uniq(people)
        if dismissed is not None:
            d["dismissed"] = _uniq(dismissed)
        _write(_client_file(client), d)
        return d


# ---------------------------------------------------------------- roster for prompts
def _known(client: str) -> set[str]:
    t, c = load_team(), load_client(client)
    names = ([t["me"]] if t["me"] else []) + t["team"] + c["people"] + c["dismissed"]
    out = set()
    for n in names:
        out.add(_key(n))
        out.add(_key(n).split(" ")[0])   # "Ayush Sharma" also covers "Ayush"
    return out


def me_name() -> str:
    return load_team()["me"]


def roster_text(client: str) -> str:
    t, c = load_team(), load_client(client)
    me = t["me"] or "our account manager"
    ours = [f"{me} (on our mic)"] + [n for n in t["team"] if _key(n) != _key(t["me"])]
    lines = ["ATTENDEE LIST (kept by our team; not everyone listed is on every call):",
             f"- Our team: {', '.join(ours)}",
             f"- Client ({client}): {', '.join(c['people']) if c['people'] else '(no names listed yet)'}"]
    return "\n".join(lines)


def speaker_label(speaker: str) -> str:
    """How a transcript source is shown to the notes model."""
    if speaker == "Our team":
        return f"{me_name() or 'Our account manager'} (Our team, our mic)"
    if speaker == "Client":
        return "Call audio (client side + any remote colleagues of ours)"
    return speaker


_TAG_RX = re.compile(r"\*\*\s*(our|client)\s+(side|team)\s*\(([^)*]+)\)\s*\*\*:?", re.I)
_SIDE_RX = re.compile(r"\*\*\s*(our|client)\s+side\s*\*\*:?", re.I)
_NAMED_RX = re.compile(r"\*\*\s*([^*()\n]{1,40}?)\s*\(\s*(client|our team)\s*(,\s*likely)?\s*\)\s*\*\*:?", re.I)


def normalize_tags(md: str) -> str:
    """One tag style everywhere: **Name (Client)**: / **Name (Our team, likely)**: / **Client side**: / **Our side**:"""
    def named(m):
        side = "Our team" if m.group(1).lower() == "our" else "Client"
        inner = m.group(3).strip()
        likely = ", likely" if "likely" in inner.lower() else ""
        name = clean(re.sub(r"(?i)\b(via\s+\S+|likely)\b|,", "", inner))
        if not name or name.lower().startswith("via"):
            return f"**{side.split()[0] if side == 'Client' else 'Our'} side**:"
        return f"**{name} ({side}{likely})**:"

    def side(m):
        return "**Our side**:" if m.group(1).lower() == "our" else "**Client side**:"

    def tidy(m):
        s = "Our team" if m.group(2).lower().startswith("our") else "Client"
        return f"**{clean(m.group(1))} ({s}{', likely' if m.group(3) else ''})**:"

    md = re.sub(r"\*\*\s*(our|client) side \(via ([^)]+)\)\s*\*\*:?",
                lambda m: f"**{'Our' if m.group(1).lower() == 'our' else 'Client'} side (via {m.group(2).strip()})**:",
                md, flags=re.I)
    md = _TAG_RX.sub(lambda m: m.group(0) if m.group(3).lower().startswith("via") else named(m), md)
    md = _SIDE_RX.sub(side, md)
    return _NAMED_RX.sub(tidy, md)


# ---------------------------------------------------------------- suggestions
def split_people_line(notes: str) -> tuple[str, list[tuple[str, str]]]:
    """Remove the 'PEOPLE: Ayush=client; Rahul=ours' line the notes model adds; return (notes, people)."""
    found = []
    for m in PEOPLE_LINE_RX.finditer(notes):
        for part in re.split(r"[;,]", m.group(1)):
            if "=" not in part:
                continue
            name, side = part.split("=", 1)
            side = side.strip().lower()
            side = "ours" if side.startswith(("our", "us", "internal", "team")) else "client" if side.startswith("client") else ""
            name = clean(name)
            if name and side and name.lower() not in ("none", "unknown", "client", "our team"):
                found.append((name, side))
    return PEOPLE_LINE_RX.sub("", notes).rstrip(), found


def add_found(client: str, found: list[tuple[str, str]]) -> list[dict]:
    """Queue names not yet on any list; return the client's current suggestions."""
    known = _known(client)
    with _lock:
        pend = _pending.setdefault(client, {})
        for name, side in found:
            k = _key(name)
            if k not in known and k.split(" ")[0] not in known and k not in {_key(x) for x in pend}:
                pend[name] = side
    return suggestions(client)


def suggestions(client: str) -> list[dict]:
    known = _known(client)
    pend = _pending.get(client, {})
    for n in [n for n in pend if _key(n) in known]:
        pend.pop(n, None)
    return [{"name": n, "side": s} for n, s in pend.items()]


def accept(client: str, name: str, side: str) -> None:
    name = clean(name)
    if not name:
        return
    if side == "ours":
        save_team(team=load_team()["team"] + [name])
    else:
        save_client(client, people=load_client(client)["people"] + [name])
    _pending.get(client, {}).pop(name, None)


def dismiss(client: str, name: str) -> None:
    _pending.get(client, {}).pop(name, None)
    save_client(client, dismissed=load_client(client)["dismissed"] + [name])


PAST_SYS = """From these Minutes of Meeting of an SEO agency's calls with one client, list the PEOPLE named in them
and which side each is on: "client" (works for the client company) or "ours" (works for the SEO agency).
Only real person names that appear in the text; never invent. Skip a name if the side is unclear.
Return JSON: {"people": [{"name": "...", "side": "client"|"ours"}]}"""


def from_past_moms(client: str, mom_texts: list[str]) -> list[dict]:
    """One AI call over the client's recent MoMs -> suggestions."""
    text = "\n\n=====\n\n".join(t.split("## Full transcript")[0][:6000] for t in mom_texts)[:16000]
    if not text.strip():
        return suggestions(client)
    js = json.loads(llm.chat(PAST_SYS, text, model=llm.NOTES_MODEL, json_mode=True, max_tokens=800,
                             timeout=60, wait_on_limit=60))
    found = [(p.get("name", ""), "ours" if str(p.get("side", "")).startswith("our") else "client")
             for p in js.get("people", []) if isinstance(p, dict)]
    return add_found(client, found)


def internal_roster() -> str:
    """Internal calls: everyone is our team."""
    t = load_team()
    others = [n for n in t["team"] if n and n != t["me"]]
    return (f"ON OUR MIC: {t['me'] or 'our account manager'}\n"
            "OUR TEAM LIST (for spelling names only; not everyone listed is on this call): "
            + (", ".join(dict.fromkeys(others)) if others else "(none listed)"))


def public(client: str | None) -> dict:
    from .config import is_internal
    if is_internal(client):  # internal call: no client side, attendee box not needed
        return {"enabled": False, "me": "", "team": [], "client": [], "suggestions": []}
    t = load_team()
    c = load_client(client) if client else {"people": [], "dismissed": []}
    return {"enabled": ENABLED, "me": t["me"], "team": t["team"], "client": c["people"],
            "suggestions": suggestions(client) if client else []}
