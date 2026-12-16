"""Client memory: what we have learned about each client from past calls.

After every call (right after the MoM is written), the notes model reads the MoM and updates a
short per-client profile: goals, worries, the KPIs they watch, how they like answers, sensitive
topics, business context, our open promises and the relationship mood. Each meeting also gets a
2-3 line summary + the client's questions. Stored in data/memory/<client>.json.

Live use (no extra API call): the profile goes into every answer prompt so answers address what
this client cares about; "what did we discuss / promise last time?" is answered from the meeting log.
Nothing is trained: the model stays the same, it just reads this memory every time.
"""
import json
import re
from datetime import datetime

from . import llm
from .config import DATA_DIR

MEM_DIR = DATA_DIR / "memory"
MEM_DIR.mkdir(exist_ok=True)

PROFILE_MAX = 2200   # chars (~550 tokens): keeps every answer inside Groq's free per-minute budget
KEEP_MEETINGS = 15
MIN_CLIENT_LINES = 3  # don't "learn" from a call where the client barely spoke

SECTIONS = ["Goals & priorities", "Worries & concerns", "KPIs they watch", "How they like answers",
            "Sensitive topics", "Business context", "Our open promises", "Relationship & mood"]

LEARN_SYS = f"""You maintain an SEO agency's long-term memory about ONE client, so our account manager
understands how this client thinks on future calls. You get the CURRENT MEMORY (may be empty) and the
Minutes of Meeting (MoM) of the call that just ended (with the client's questions).
If the MoM tags speakers (**Name (Client)**, **Our side**...), learn the client's goals, worries, KPIs, preferences
and mood ONLY from points tagged Client / Client side; use Our team points only for "Our open promises".
Keep client people's names where they help (e.g. "Ayush (Client) owns approvals").

Return JSON: {{"profile": "...", "meeting": {{"focus": "...", "summary": "...", "client_questions": ["..."],
"mood": "..."}}}}

"profile" = the UPDATED memory as markdown with exactly these headings (## heading), short bullets
(max 5 per section, each under 20 words), omit a section's bullets if nothing is known ("- (nothing yet)"):
{chr(10).join('## ' + s for s in SECTIONS)}

Rules:
- Merge: keep earlier points that are still true, add new ones, update changed ones, drop ones the MoM
  shows are resolved or no longer relevant. A worry already in CURRENT MEMORY that comes up again in this
  MoM is marked "(recurring)"; never mark anything recurring on the first call we remember.
- Preferences (style, language) only when the client stated them or clearly showed them more than once;
  don't generalise from a single question.
- Learn how the client THINKS: what they worry about (e.g. "anxious about non-branded decline"), what
  they push for, what reassures them, which metrics they always ask about, whether they want numbers,
  short answers, Hindi/Hinglish, reasons, next steps.
- "Our open promises": action items OUR team owns, with due date if stated and the call date
  (e.g. "Fix 404s on /collections pages — due 15 Dec (from 10 Dec call)"). Remove ones the MoM says are done.
- Business context: launches, seasonality, migrations, budgets, competitors, team changes they mentioned.
- Only facts stated or clearly shown in the MoM or the current memory. Never invent. Never store
  metric numbers that will go stale (no "clicks are 2,190"); store the meaning ("worried clicks fell in Nov 2026").
- Write in English, neutral and professional (no judgemental words about people).
- Whole profile under {PROFILE_MAX} characters.
"meeting": focus = one line; summary = 2-3 sentences of what was discussed and decided; client_questions
= the client's questions in short English (max 10); mood = one or two words (e.g. "satisfied", "concerned")."""


def _safe(name: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in name).strip("_").lower()


def _path(client: str):
    return MEM_DIR / f"{_safe(client)}.json"


def load(client: str) -> dict:
    p = _path(client)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return {"client": client, "profile": "", "meetings": [], "updated": None}


def save(client: str, mem: dict):
    mem["updated"] = datetime.now().isoformat(timespec="seconds")
    _path(client).write_text(json.dumps(mem, ensure_ascii=False, indent=1), encoding="utf-8")


def set_profile(client: str, text: str) -> dict:
    """The AM edits / corrects the memory by hand."""
    mem = load(client)
    mem["profile"] = text.strip()[:PROFILE_MAX * 2]
    save(client, mem)
    return mem


def clear(client: str):
    p = _path(client)
    if p.exists():
        p.unlink()


def public(client: str) -> dict:
    m = load(client)
    return {"profile": m.get("profile", ""), "updated": m.get("updated"),
            "meetings": [{"date": x.get("date"), "focus": x.get("focus"), "mood": x.get("mood")}
                         for x in m.get("meetings", [])][-KEEP_MEETINGS:]}


def worth_learning(log: list[dict]) -> bool:
    return sum(1 for e in log if e.get("speaker") == "Client" and len(e.get("text", "")) > 15) >= MIN_CLIENT_LINES


def learn(client: str, mom_md: str, when: datetime) -> dict:
    """Update the client's memory from the MoM of the call that just ended (one notes-model call)."""
    mem = load(client)
    user = (f"CLIENT: {client}\nCALL DATE: {when.strftime('%d %b %Y')}\n\n"
            f"CURRENT MEMORY:\n{mem.get('profile') or '(empty: first call we remember)'}\n\n"
            f"MINUTES OF MEETING:\n{mom_md[:9000]}")
    js, err = None, None
    for model in (llm.NOTES_MODEL, llm.GROQ_FALLBACK_MODEL):
        try:
            js = json.loads(llm.chat(LEARN_SYS, user, model=model, json_mode=True, max_tokens=2500,
                                     timeout=90, wait_on_limit=120))
            break
        except Exception as e:  # noqa: BLE001  (bad JSON or model error: try the other model)
            err = e
    if js is None:
        raise RuntimeError(f"could not update client memory: {err}")
    profile = (js.get("profile") or "").strip()
    if profile:
        mem["profile"] = profile[:PROFILE_MAX * 2]
    mt = js.get("meeting") or {}
    mem.setdefault("meetings", []).append({
        "date": when.strftime("%Y-%m-%d"), "time": when.strftime("%H:%M"),
        "focus": str(mt.get("focus", ""))[:200], "summary": str(mt.get("summary", ""))[:900],
        "client_questions": [str(q)[:200] for q in (mt.get("client_questions") or [])][:10],
        "mood": str(mt.get("mood", ""))[:40]})
    mem["meetings"] = mem["meetings"][-KEEP_MEETINGS:]
    save(client, mem)
    return mem


# ---------------------------------------------------------------- live use (local, no API call)
HISTORY_RX = re.compile(
    r"\b(last|previous|earlier|past|pichl\w*|pichh\w*|pehl\w*|pahl\w*)\s+(call|meeting|discussion|time|baar|week'?s? call|session)"
    r"|\b(we|you|u|team)\s+(had\s+)?(promised|committed|said you would|agreed)"
    r"|\b(promis\w*|commitment|action items?|follow.?ups?|pending (tasks?|items?)|open items?)\b"
    r"|\b(discussed|talked about|baat (hui|ki)|discuss (kiya|hua))\b"
    r"|\b(last time we|kya hua tha|you said last)\b", re.I)
DATA_RX = re.compile(r"\b(clicks?|impressions?|traffic|position|rank\w*|ctr|sessions?|revenue|conversions?|"
                     r"keywords?|quer(y|ies)|pages?|users?|branded)\b", re.I)


def is_history_question(q: str) -> bool:
    return bool(HISTORY_RX.search(q))


def profile_block(client: str) -> str:
    """Compact memory for the answer prompt."""
    m = load(client)
    prof = (m.get("profile") or "").strip()
    if not prof:
        return ""
    lines = [l for l in prof.splitlines() if l.strip() and "(nothing yet)" not in l]
    text = "\n".join(lines)[:PROFILE_MAX]
    last = (m.get("meetings") or [])[-1:] or []
    if last:
        x = last[0]
        text += f"\nLast call ({x['date']}): {x.get('focus', '')}. Mood: {x.get('mood', '') or 'n/a'}."
    return text


def history_context(client: str, n: int = 4) -> str:
    """Past meetings for 'what did we discuss / promise last time?'."""
    m = load(client)
    ms = (m.get("meetings") or [])[-n:]
    if not ms and not m.get("profile"):
        return ("CLIENT MEMORY: no previous calls with this client are remembered yet (memory starts from "
                "calls recorded with वाणी).")
    out = ["CLIENT MEMORY: PREVIOUS CALLS (most recent last):"]
    for x in ms:
        out.append(f"- {x['date']} | focus: {x.get('focus', '')} | mood: {x.get('mood', '')}\n  "
                   f"summary: {x.get('summary', '')}\n  client asked: " + "; ".join(x.get("client_questions", [])))
    prom = re.search(r"## Our open promises\n(.*?)(\n## |\Z)", m.get("profile", ""), re.S)
    if prom and prom.group(1).strip():
        out.append("OUR OPEN PROMISES (from memory):\n" + prom.group(1).strip())
    return "\n".join(out)
