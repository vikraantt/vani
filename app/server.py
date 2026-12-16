"""FastAPI server for वाणी: live transcript, question understanding, streaming answers,
meeting brief preparation and Minutes of Meeting, over a WebSocket.

Live path:
  client speaks -> pause -> Whisper -> [wait: is the client still talking? is the thought complete?]
  -> understand (complete? question? standalone English incl. follow-up context)
  -> in-memory facts (16 months + meeting brief) -> streamed answer.
Google APIs are never called on the live path.
"""
import asyncio
import re
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import crawler, docs, focus, glossary, llm, meeting, memory, notes_archive, people
from .audio import Listener
from .config import (CLIENT_SECRET_FILE, DEMO_CLIENT, LANG_MODE, get_client, is_internal, load_clients,
                     snapshot_path)
from .google_data import effective_brand_regex, fetch_range, load_snapshot, prefetch
from .insights import Facts

STATIC = Path(__file__).parent / "static"
app = FastAPI(title="वाणी - A SEO Call Assistant")
app.mount("/static", StaticFiles(directory=STATIC), name="static")

NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate"}  # windows always load the latest UI
STALE_HOURS = 20
GRACE_COMPLETE = 0.7    # s of silence after a line that ends like a finished question
GRACE_OPEN = 1.6        # s of silence after a line that may continue
MAX_WAIT_INCOMPLETE = 4.5  # s we keep waiting for the rest of a cut-off question
MAX_PENDING_AGE = 20.0  # s: pieces older than this are not joined
PICK_WINDOW = 2.0       # s the AM has to pick a suggested question before the original is answered (auto ON)


class State:
    loop: asyncio.AbstractEventLoop | None = None
    sockets: set[WebSocket] = set()
    facts: Facts | None = None
    client_name: str | None = None
    transcript: deque = deque(maxlen=60)
    cache: dict[tuple[str, str], dict] = {}
    last_auto: float = 0.0
    auto_answer: bool = True
    busy_prefetch: bool = False
    lang_mode: str = LANG_MODE if LANG_MODE in llm.LANG_MODES else "hi-en"
    stt_parts: tuple = (None, [], [])  # (client, brand terms, top terms) for the Whisper hint
    vocab: str = ""                    # client vocabulary for the understanding step (repairs misheard words)
    heard: deque = deque(maxlen=12)    # recent (time, speaker, normalised text, item id): echo removal
    # question assembly
    plock = threading.Lock()
    pending: list[dict] = []       # client transcript items not yet resolved into a question
    pending_ver: int = 0
    pending_last: float = 0.0
    qa_history: deque = deque(maxlen=5)
    last_focus: str = ""           # last table question ("top queries where clicks fell in Nov")
    questions: dict = {}           # detected questions waiting for a pick: qid -> {q, original, sugg, done...}
    asked: deque = deque(maxlen=40)  # recent questions (type-ahead suggestions)
    # meeting
    brief: dict | None = None      # {"client","text","compare","prep","table","label"}
    meeting: meeting.Meeting | None = None
    preparing: bool = False
    docs: docs.DocStore | None = None   # tech audit / reports / sheets attached in Meeting info
    crawling: str | None = None         # client being crawled by Tech Crawl
    crawl_stop = threading.Event()
    # internal team calls: questions may be about any client, named in the question
    ifacts: dict = {}                   # client name -> Facts (loaded on first question about it)
    ictx: str | None = None             # client the last internal question was about (for follow-ups)


S = State()

# Fallback question cues (used only if the understanding LLM is unavailable)
QUESTION = re.compile(r"\?|^\s*(why|what|which|how|when|where|who|can|could|would|is|are|was|were|did|do|does|"
                      r"should|will|have|has)\b|\b(tell me|show me|explain|walk me through|any idea|wondering|"
                      r"kya|kyun|kyu|kyon|kaise|kitna|kitne|kitni|kaun|kaunsa|kaunse|kab|kahan|batao|bataiye|"
                      r"samjhao|samjhaiye)\b|क्या|क्यों|क्यूं|कैसे|कितन|कौन|कब|कहाँ|बताइ|बताओ|समझा", re.I)
SEO = re.compile(r"\b(traffic|organic|click|impression|ctr|rank|keyword|quer|page|position|visib|seo|search|"
                 r"session|user|visitor|conversion|lead|sale|revenue|google|blog|declin|drop|increas|grow|down|"
                 r"up|perform|number|week|month|year|console|analytics|ga4|hafte|mahine|saal|branded)"
                 r"|ट्रैफिक|ट्रैफ़िक|क्लिक|रैंक|कीवर्ड|पेज|गूगल|सेल|हफ्त|हफ़्त|महीन|साल", re.I)
OPEN_END = re.compile(r"(\b(and|or|but|so|the|a|of|in|for|with|to|that|which|like|because|aur|ki|ka|ke|ko|"
                      r"matlab|jo|toh|to|ya|ki\s+jo|mein|se)|,|…|\.\.\.)\s*$", re.I)


def is_question(text: str) -> bool:
    return bool(QUESTION.search(text)) and bool(SEO.search(text)) and len(text.split()) >= 4


# ---------------------------------------------------------------- broadcast
async def broadcast(msg: dict):
    dead = []
    for ws in list(S.sockets):
        try:
            await ws.send_json(msg)
        except Exception:  # noqa: BLE001
            dead.append(ws)
    for ws in dead:
        S.sockets.discard(ws)


def broadcast_threadsafe(msg: dict):
    if S.loop:
        asyncio.run_coroutine_threadsafe(broadcast(msg), S.loop)


def status(text: str, level: str = "info"):
    broadcast_threadsafe({"type": "status", "level": level, "text": text})


# ---------------------------------------------------------------- client data
def select_client(name: str) -> dict:
    client = get_client(name)
    if not client:
        raise ValueError(f"Unknown client {name}")
    if not (S.docs and S.docs.client == name):
        S.docs = docs.DocStore(name)
    if client.get("internal"):  # our own team call: no GA4/GSC of its own; answers use any client named
        S.facts, S.client_name, S.brief, S.ictx = None, name, None, None
        S.cache.clear()
        S.qa_history.clear()
        S.last_focus = ""
        names = [c["name"] for c in real_clients()]
        S.stt_parts = (None, [], names)
        S.vocab = "Clients: " + ", ".join(f"{c['name']} ({', '.join(c.get('brand_terms') or [])})" for c in real_clients())
        return {"client": name, "has_data": False, "internal": True}
    snap = load_snapshot(name)
    if snap is None and client.get("demo"):
        snap = prefetch(client)
    if snap is None:
        S.facts, S.client_name, S.brief = None, name, None
        return {"client": name, "has_data": False}
    facts = Facts(snap, client.get("brand_terms"), client.get("brand_regex"))  # pre-computes every section now
    if not client.get("demo"):  # exact tables for unusual date ranges are pulled live (~1-2 s), then cached
        facts.fetcher = lambda ranges, c=client: fetch_range(c, ranges)
    brief = None
    saved = meeting.load_brief(name)
    if saved:  # re-attach the prepared meeting brief (no refetch needed)
        facts.add_brief(saved["text"], saved["compare"], saved.get("data") or {})
        brief = {"client": name, "text": saved["text"], "compare": saved["compare"], "prep": saved.get("prep", ""),
                 "table": facts.period_table(saved["compare"]),
                 "label": f"{saved['compare'].cur.label()} vs {saved['compare'].prev.label()}"}
    S.facts, S.client_name, S.brief = facts, name, brief
    S.cache.clear()
    S.qa_history.clear()
    S.last_focus = ""
    S.stt_parts = (name, client.get("brand_terms", []), top_terms(snap))
    S.vocab = client_vocab(name, client, snap)
    return {**facts.meta(), "has_data": True, "stale": needs_refresh(client, snap)}


def real_clients() -> list[dict]:
    return [c for c in load_clients() if not c.get("demo") and not c.get("internal")]


def named_client(text: str) -> str | None:
    """Internal calls: which client a question is about (its name or a brand term, longest match wins)."""
    low, best = text.lower(), (0, None)
    for c in real_clients():
        for t in [c["name"]] + list(c.get("brand_terms") or []):
            t = (t or "").strip().lower()
            if len(t) >= 3 and len(t) > best[0] and \
                    re.search(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", low):
                best = (len(t), c["name"])
    return best[1]


# "What regex do we use for Under Armour?", "how do we define branded for Aramya?", "GA4 property of CHOSEN?"
CONFIG_RX = re.compile(
    r"\b(regex\w*|regexp|regular expression|brand(?:ed)?[\s-]*(?:terms?|filter|definition|rule|criteria|bifurcation|logic)"
    r"|(?:branded|non[\s-]?branded)[\s\w/-]{0,20}(?:bifurcation|classification|filter|definition|criteria|logic)"
    r"|how (?:do|did|does) we (?:define|identify|classify|separate|split|bifurcate|tag)\b.{0,20}brand"
    r"|(?:gsc|search console) (?:site|property)|ga4 property)", re.I)
ALL_RX = re.compile(r"\b(all|every|each)\s+(the\s+)?(clients?|projects?|brands?|accounts?)\b|\bfor all\b", re.I)


def is_config_question(text: str) -> bool:
    return bool(CONFIG_RX.search(text))


def config_answer(question: str, current: str | None) -> tuple[str, str | None]:
    """Exact client settings from clients.yaml (the agreed Project Brand Regex sheet), no AI in between."""
    from .google_data import effective_brand_regex
    named = named_client(question)
    if ALL_RX.search(question) or not (named or (current and get_client(current) and
                                                 not get_client(current).get("internal") and
                                                 not get_client(current).get("demo"))):
        lines = ["**Answer:** Branded regex per client (agreed Project Brand Regex sheet). A query matching it is "
                 "branded; everything else is non-branded."]
        for c in real_clients():
            src = "" if (c.get("brand_regex") or "").strip() else " (built from brand terms: not in the sheet yet)"
            lines.append(f"- **{c['name']}**{src}: {effective_brand_regex(c)}")
        lines.append("**Say:** Each client has its own agreed branded regex; any search matching it counts as branded "
                     "and everything else as non-branded.")
        return "\n".join(lines), None
    c = get_client(named or current)
    rx = effective_brand_regex(c) or "(none set)"
    from_sheet = bool((c.get("brand_regex") or "").strip())
    words = [t.strip().lower() for t in c.get("brand_terms") or [] if len(t.strip()) > 2]
    for w in re.findall(r"[a-z][a-z ]{2,}[a-z]", re.sub(r"\[[^\]]*\]|\(\?i\)|\\[a-z]", " ", rx.lower())):
        w = w.strip()
        if w not in words:
            words.append(w)
    lines = []
    if re.search(r"ga4|gsc|search console|propert", question, re.I) and not re.search(r"regex|brand", question, re.I):
        lines.append(f"**Answer:** {c['name']}: GSC property **{c.get('gsc_site') or 'not set'}**, GA4 property "
                     f"**{c.get('ga4_property') or 'none'}**.")
        lines.append(f"**Say:** For {c['name']} we report from Search Console property {c.get('gsc_site') or '-'} "
                     f"and GA4 property {c.get('ga4_property') or '-'}.")
        return "\n".join(lines), c["name"]
    lines = [f"**Answer:** For **{c['name']}** a query is **branded** when it matches this regex "
             + ("(agreed, from our Project Brand Regex sheet)" if from_sheet else
                "(built from the brand terms: not in the Project Brand Regex sheet yet)")
             + "; every other query is non-branded:",
             rx,
             f"- GSC property: {c.get('gsc_site') or 'not set'} · GA4 property: {c.get('ga4_property') or 'none'}",
             f"- It covers {len(rx.split('|'))} brand variants/misspellings and is applied as-is to the GSC data "
             "(the same filter the branded/non-branded numbers use)."]
    if c.get("brand_terms"):
        lines.append(f"- Brand terms (speech hints): {', '.join(c['brand_terms'])}")
    lines.append(f"**Say:** We count a search as branded when it contains {c['name']} or its known variants "
                 f"({', '.join(words[:4]) or 'the brand name'}); everything else is non-branded.")
    return "\n".join(lines), c["name"]


def client_facts(name: str) -> Facts | None:
    """Facts for a client discussed on an internal call (built once, kept for the session)."""
    if name in S.ifacts:
        return S.ifacts[name]
    client, snap = get_client(name), load_snapshot(name)
    if not client or not snap:
        return None
    f = Facts(snap, client.get("brand_terms"), client.get("brand_regex"))
    f.fetcher = lambda ranges, c=client: fetch_range(c, ranges)
    if len(S.ifacts) >= 6:  # keep memory small
        S.ifacts.pop(next(iter(S.ifacts)))
    S.ifacts[name] = f
    return f


def stt_prompt() -> str:
    """Whisper hint = client vocabulary + the last thing said (keeps names and context consistent)."""
    recent = " ".join(t.get("text", "") for t in list(S.transcript)[-2:])
    return llm.build_stt_prompt(*S.stt_parts, recent=recent)


def client_vocab(name: str, client: dict, snap: dict) -> str:
    """Words the client is likely to say: brand, top queries, top page names (for repairing misheard speech)."""
    pages = []
    tbl = (snap.get("gsc") or {}).get("page", {}).get("m0", [])
    for r in sorted(tbl, key=lambda r: -r[1])[:40]:
        slug = re.sub(r"[-_/]+", " ", re.sub(r"^https?://[^/]+", "", r[0]).strip("/").split("/")[-1])
        slug = re.sub(r"\.(html?|php|aspx?)$", "", slug).strip()
        if slug and slug not in pages and len(slug) < 40:
            pages.append(slug)
        if len(pages) >= 12:
            break
    return (f"Client: {name}. Brand terms: {', '.join(client.get('brand_terms') or [name])}. "
            f"Top search queries: {', '.join(top_terms(snap)[:25])}. Top pages: {', '.join(pages)}.")


def top_terms(snap: dict) -> list[str]:
    rows = sorted(snap["gsc"].get("query", {}).get("m0", []), key=lambda r: -r[1])
    seen, out = set(), []
    for r in rows:
        if r[0] not in seen and len(r[0]) < 40:
            seen.add(r[0]); out.append(r[0])
        if len(out) >= 20:
            break
    return out


def needs_refresh(client: dict, snap: dict | None) -> bool:
    if client.get("demo") or not snap:
        return False
    if "brand_daily" not in snap["gsc"] or "months" not in snap["gsc"]:
        return True
    bd = snap["gsc"]["brand_daily"]
    if bd and len(bd[0]) < 7:  # older snapshot without branded / non-branded position
        return True
    if (snap["gsc"].get("brand_regex") or None) != (effective_brand_regex(client) or None):
        return True  # brand regex changed (e.g. the agreed sheet regex): the split must be re-pulled
    try:
        age = datetime.now() - datetime.fromisoformat(snap.get("fetched_at", "2000-01-01T00:00:00"))
        return age > timedelta(hours=STALE_HOURS)
    except ValueError:
        return True


async def refresh_in_background(name: str):
    client = get_client(name)
    if not client or client.get("internal") or S.busy_prefetch:
        return
    S.busy_prefetch = True
    await broadcast({"type": "status", "level": "info",
                     "text": f"Updating {name} data in the background (16 months of GA4 + GSC)…"})
    try:
        t = time.perf_counter()
        await asyncio.to_thread(prefetch, client)
        if S.client_name == name:
            meta = await asyncio.to_thread(select_client, name)
            await broadcast({"type": "meta", "meta": meta})
        await broadcast({"type": "status", "level": "ok", "text": f"{name}: data updated in {time.perf_counter() - t:.0f}s"})
    except Exception as e:  # noqa: BLE001
        await broadcast({"type": "status", "level": "error", "text": f"Update failed for {name}: {e}"})
    finally:
        S.busy_prefetch = False


def brief_public() -> dict | None:
    b = S.brief
    if not b:
        return None
    return {"client": b["client"], "text": b["text"], "label": b["label"], "prep": b.get("prep", ""),
            "table": b.get("table")}


# ---------------------------------------------------------------- conversation context
def history_text() -> str:
    return "\n".join(f"Q: {h['q']}\nA: {h['a']}" for h in S.qa_history)


def recent_text(n: int = 6) -> str:
    items = list(S.transcript)[-n:]
    return "\n".join(f"{t['speaker']}: {t.get('english') or t['text']}" for t in items)


INTERNAL_NOTE = ("INTERNAL TEAM CALL: our own SEO team is talking among ourselves; no client is on this call and "
                 "questions come from colleagues. Clients we may discuss: {names}. Keep the client's name in every "
                 "standalone question; a follow-up without a name is about the client discussed just before. "
                 "In answers, name the client whose data you use; the **Say:** line is how we could put it to "
                 "that client.")


def brief_text() -> str:
    parts = []
    if is_internal(S.client_name):
        parts.append(INTERNAL_NOTE.format(names=", ".join(c["name"] for c in real_clients())))
        if S.ictx:
            parts.append(f"(Client discussed just before: {S.ictx}.)")
    if S.brief:
        parts.append(f"{S.brief['text']}\n(Meeting period resolved as {S.brief['label']}.)")
    if S.docs and S.docs.docs:
        parts.append(S.docs.list_line())
    return "\n".join(parts)


def docs_public() -> list[dict]:
    return S.docs.public() if S.docs else []


# ---------------------------------------------------------------- answering
def norm(q: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[?.,!।]", "", q.lower())).strip()


def first_line(text: str) -> str:
    m = re.search(r"\*\*Answer:\*\*\s*(.+)", text)
    return (m.group(1) if m else text).strip().split("\n")[0][:300]


async def answer(question: str, source: str, stt_ms: int | None = None, original: str | None = None,
                 understand_ms: int | None = None):
    aid = uuid.uuid4().hex[:8]
    t0 = time.perf_counter()
    shown_q = original or question
    # client settings (brand regex, properties): exact values from clients.yaml, instant, no AI
    if is_config_question(f"{question} {original or ''}"):
        text, who_cfg = config_answer(f"{question} {original or ''}", S.client_name)
        if who_cfg and is_internal(S.client_name):
            S.ictx = who_cfg
        await broadcast({"type": "answer_start", "id": aid, "question": shown_q, "clarified": question,
                         "source": source, "sections": ["client settings"], "cmp": "settings", "table": None})
        await broadcast({"type": "answer_token", "id": aid, "token": text})
        await broadcast({"type": "answer_done", "id": aid, "total_ms": round((time.perf_counter() - t0) * 1000),
                         "stt_ms": stt_ms, "understand_ms": understand_ms})
        S.qa_history.append({"q": question, "a": first_line(text)})
        return
    # attached documents (tech audit, reports...): fast local search, no API call
    dmode, dtext = S.docs.context(question) if S.docs else ("", "")
    # SEO glossary: concept questions ("what is a canonical tag?") are answered from built-in knowledge
    gmode, gtext = glossary.context(question)
    # "What is a canonical tag?" = concept (glossary); "what does the audit/crawl say about canonicals?" = docs
    if gmode == "concept" and dmode and not re.search(
            r"\b(audit|doc\w*|sheet|report|crawl\w*|file|attached|uploaded|site|website|we|our|us|pages?)\b"
            r"|(^|\s)/[a-z0-9]", question, re.I):
        dmode, dtext = "", ""
    # whose data: the selected client, or on an internal call the client named in the question
    who, fobj, internal = S.client_name, S.facts, is_internal(S.client_name)
    if internal:
        who = named_client(f"{question} {original or ''}")
        if who:
            S.ictx = who
        elif S.ictx and gmode != "concept" and dmode != "doc":
            who = S.ictx  # follow-up about the client discussed just before
        fobj = await asyncio.to_thread(client_facts, who) if who else None
        if who and not fobj:
            await broadcast({"type": "answer_start", "id": aid, "question": shown_q, "source": source})
            await broadcast({"type": "answer_token", "id": aid,
                             "token": f"No data saved for **{who}** yet. Select {who} once and press "
                                      "**Refresh data**, then ask again here."})
            await broadcast({"type": "answer_done", "id": aid})
            return
    # client memory: "what did we discuss / promise last time?" (local, no API call)
    hmode, htext = "", ""
    if who and not is_internal(who) and memory.is_history_question(question):
        htext = memory.history_context(who)
        hmode = "mixed" if memory.DATA_RX.search(question) else "history"
    mem_block = memory.profile_block(who) if who and not is_internal(who) else ""
    if hmode == "history":
        dmode, dtext, gmode, gtext = "", "", "", ""
    general = internal and not fobj and dmode != "doc" and gmode != "concept" and hmode != "history"
    if not fobj and not general and dmode != "doc" and gmode != "concept" and hmode != "history":
        await broadcast({"type": "answer_start", "id": aid, "question": shown_q, "source": source})
        await broadcast({"type": "answer_token", "id": aid,
                         "token": "No data loaded. Pick a client and press **Refresh data** first."})
        await broadcast({"type": "answer_done", "id": aid})
        return
    # "explain these in detail" right after a table question -> same table, explained row by row
    data_q = question
    if dmode != "doc" and gmode != "concept" and S.last_focus and not focus.detect(question) and \
            re.search(focus.DETAIL_RX, question.lower()):
        data_q = S.last_focus + " — explain each one in detail"
    shown_clar = f"{question}  [{who} data]" if internal and fobj else question
    key = (S.client_name, who, norm(data_q))
    if key in S.cache:
        c = S.cache[key]
        await broadcast({"type": "answer_start", "id": aid, "question": shown_q, "clarified": shown_clar,
                         "source": source, "sections": c["sections"], "cmp": c["cmp"], "cached": True,
                         "table": c.get("table")})
        await broadcast({"type": "answer_token", "id": aid, "token": c["text"]})
        await broadcast({"type": "answer_done", "id": aid, "total_ms": round((time.perf_counter() - t0) * 1000),
                         "cached": True, "stt_ms": stt_ms})
        return
    planner = llm.chat_json if llm.enabled() else None
    S.asked.append(question)
    if hmode == "history":  # about previous calls / our promises: answer from client memory
        facts, sections, cmp, table = htext, ["memory"], "memory", None
    elif dmode == "doc":  # question is about the attached document: answer from it, no GSC table
        facts, sections, cmp, table = dtext, ["docs"], "doc", None
        if gtext:
            facts, sections = facts + "\n\n" + gtext, sections + ["glossary"]
    elif gmode == "concept" and dmode != "mixed":  # pure concept question: no data table needed
        facts, sections, cmp, table = gtext, ["glossary"], "concept", None
    elif general:  # internal call, no client named: general SEO know-how (plus anything attached)
        facts = ("GENERAL: no client was named, so there is no client data for this question. Answer from general "
                 "SEO best practice for our team: practical and specific, no client numbers. If the answer depends "
                 "on a client's data, say which client to name and what we would check.")
        sections, cmp, table = ["general"], "general", None
        if dtext:
            facts, sections = facts + "\n\n" + dtext, sections + ["docs"]
        if gtext:
            facts, sections = facts + "\n\n" + gtext, sections + ["glossary"]
    else:
        facts, sections, cmp, table = await asyncio.to_thread(fobj.context_and_table, data_q, planner)
        if internal:
            facts = f"CLIENT: {who}\n{facts}"
        if sections == ["focus"]:
            S.last_focus = data_q.split(" — explain")[0]
        if dmode == "mixed":
            facts, sections = facts + "\n\n" + dtext, sections + ["docs"]
        if gtext:
            facts, sections = facts + "\n\n" + gtext, sections + ["glossary"]
        if hmode == "mixed":
            facts, sections = facts + "\n\n" + htext, sections + ["memory"]
    retrieval_ms = round((time.perf_counter() - t0) * 1000, 1)
    await broadcast({"type": "answer_start", "id": aid, "question": shown_q, "clarified": shown_clar,
                     "source": source, "sections": sections, "cmp": cmp, "table": table})
    if not llm.enabled():
        await broadcast({"type": "answer_token", "id": aid,
                         "token": "**No GROQ_API_KEY set: showing the raw facts the AI would use.**\n\n" + facts})
        await broadcast({"type": "answer_done", "id": aid, "retrieval_ms": retrieval_ms})
        return
    text, ttft = "", None
    try:
        async for tok in llm.stream_answer(question, facts, recent_text(), history_text(), brief_text(),
                                           original or "", mem_block):
            if ttft is None:
                ttft = round((time.perf_counter() - t0) * 1000)
            text += tok
            await broadcast({"type": "answer_token", "id": aid, "token": tok})
    except Exception as e:  # noqa: BLE001
        await broadcast({"type": "answer_token", "id": aid, "token": f"\n\n**Error:** {e}"})
    total = round((time.perf_counter() - t0) * 1000)
    if text:
        S.cache[key] = {"text": text, "sections": sections, "cmp": cmp, "table": table}
        S.qa_history.append({"q": question, "a": first_line(text)})
        if S.meeting and S.meeting.active:
            S.meeting.add("वाणी", f"(answer shown for: {question}) {text[:700]}")
    await broadcast({"type": "answer_done", "id": aid, "retrieval_ms": retrieval_ms, "ttft_ms": ttft,
                     "total_ms": total, "stt_ms": stt_ms, "understand_ms": understand_ms})


async def answer_typed(q: str):
    """Typed questions also get follow-up resolution ("and branded?")."""
    standalone, ums = q, None
    hints = glossary.hints(q)
    if llm.enabled() and (S.qa_history or S.brief or (S.docs and S.docs.docs) or hints):
        t = time.perf_counter()
        try:
            u = await asyncio.to_thread(llm.understand, q, brief_text(), history_text(), recent_text(), hints,
                                        S.vocab)
            standalone = u["standalone"] or q
        except Exception:  # noqa: BLE001
            pass
        ums = round((time.perf_counter() - t) * 1000)
    await answer(standalone, "manual", original=q, understand_ms=ums)


# ---------------------------------------------------------------- listening: assemble complete questions
def schedule_decide(ver: int, delay: float):
    if S.loop:
        S.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(decide(ver, delay)))


async def decide(ver: int, delay: float):
    """Called after the client pauses. Waits while they keep talking; joins pieces of one question;
    asks the understanding model whether the thought is complete and what is really being asked."""
    await asyncio.sleep(delay)
    with S.plock:
        if ver != S.pending_ver or not S.pending:
            return  # newer speech arrived: a newer decision owns it
        items = list(S.pending)
    if listener.client_speaking() and time.time() - S.pending_last < MAX_PENDING_AGE:
        return schedule_decide(ver, 0.5)  # still talking: keep listening
    utter = " ".join(i["text"] for i in items)
    u, ums = None, None
    if llm.enabled():
        t = time.perf_counter()
        try:
            u = await asyncio.to_thread(llm.understand, utter, brief_text(), history_text(), recent_text(8),
                                        glossary.hints(utter), S.vocab)
        except Exception:  # noqa: BLE001
            u = None
        ums = round((time.perf_counter() - t) * 1000)
    if u is None:
        u = {"is_question": is_question(utter), "complete": not OPEN_END.search(utter), "standalone": utter,
             "suggestions": []}
    with S.plock:
        if ver != S.pending_ver:
            return  # the client continued while we were thinking: re-decide with the full question
        silent_for = time.time() - S.pending_last
        if not u["complete"] and silent_for < MAX_WAIT_INCOMPLETE:
            waiting = True
        else:
            waiting = False
            S.pending = []
    if waiting:
        await broadcast({"type": "pending", "state": "waiting", "text": utter})
        return schedule_decide(ver, 1.2)
    ids = [i["id"] for i in items]
    await broadcast({"type": "pending", "state": "clear"})
    # skip what the assistant should not answer: our own side asking/presenting, and questions only a human can
    # answer (timelines, ETAs, approvals, "please share..."): they were answered with "no data" before = noise
    # (on an internal call everyone is "us": a colleague asking for a client's numbers must still be answered)
    ours = u.get("asked_by") == "us" and not is_internal(S.client_name)
    if u["is_question"] and not ours and u.get("answerable") != "none":
        await broadcast({"type": "question_flag", "ids": ids, "clarified": u["standalone"]})
        await present_question(u["standalone"], utter, u.get("suggestions") or [], items[-1].get("stt_ms"), ums,
                               confident=u.get("confidence", 1.0) >= 0.6)


def pick_suggestions(standalone: str, original: str, from_llm: list[str]) -> list[str]:
    """Max 3 suggestions: the understanding model's, topped up from the glossary / data templates."""
    seen, out = {norm(standalone), norm(original)}, []
    for s in list(from_llm) + glossary.suggest(standalone) + glossary.suggest(original):
        k = norm(s)
        if k and k not in seen and len(out) < 3:
            seen.add(k)
            out.append(s if s.endswith("?") else s + "?")
    return out


async def present_question(standalone: str, original: str, from_llm: list[str], stt_ms=None, ums=None,
                           confident: bool = True):
    """Show the detected question + up to 3 suggestions. Auto-answer ON: answer the original after
    PICK_WINDOW unless the AM picks a suggestion first. OFF: nothing is answered until they click.
    Not confident (garbled speech): never auto-answered; the suggestions are the likely readings to pick from."""
    qid = uuid.uuid4().hex[:8]
    sugg = pick_suggestions(standalone, original, from_llm)
    S.questions[qid] = {"q": standalone, "original": original, "sugg": sugg, "done": False,
                        "stt_ms": stt_ms, "ums": ums, "ts": time.strftime("%H:%M"), "unsure": not confident}
    if len(S.questions) > 40:
        for k in list(S.questions)[:-40]:
            S.questions.pop(k, None)
    auto = S.auto_answer and confident
    await broadcast({"type": "question_detected", "qid": qid, "question": original, "clarified": standalone,
                     "suggestions": sugg, "auto": auto, "unsure": not confident,
                     "window_ms": int(PICK_WINDOW * 1000)})
    if auto:
        asyncio.create_task(auto_pick(qid))


async def auto_pick(qid: str):
    await asyncio.sleep(PICK_WINDOW)
    q = S.questions.get(qid)
    if q and not q["done"] and S.auto_answer:
        q["done"] = True
        await broadcast({"type": "question_resolved", "qid": qid, "picked": -1})
        await answer(q["q"], "auto", q["stt_ms"], original=q["original"], understand_ms=q["ums"])


def on_segment(speaker: str, wav: bytes):
    if not llm.enabled():
        status("Set GROQ_API_KEY in .env to transcribe.", "error")
        return
    t = time.perf_counter()
    try:
        text, lang = llm.transcribe(wav, S.lang_mode, stt_prompt())
    except Exception as e:  # noqa: BLE001
        status(f"Transcription failed: {e}", "error")
        return
    stt_ms = round((time.perf_counter() - t) * 1000)
    if not text:
        return
    now = time.time()
    item = {"id": uuid.uuid4().hex[:8], "speaker": speaker, "text": text, "question": False,
            "ts": time.strftime("%H:%M:%S"), "stt_ms": stt_ms, "lang": lang}
    if drop_echo(speaker, text, item["id"], now):
        return
    S.transcript.append(item)
    if S.meeting and S.meeting.active:
        S.meeting.add(speaker, text)
    broadcast_threadsafe({"type": "transcript", **item})
    if speaker == "Client":
        with S.plock:
            if S.pending and now - S.pending_last > MAX_PENDING_AGE:
                S.pending = []
            S.pending.append(item)
            S.pending_ver += 1
            S.pending_last = now
            ver = S.pending_ver
            joined = " ".join(i["text"] for i in S.pending)
        broadcast_threadsafe({"type": "pending", "state": "listening", "text": joined})
        finished = text.rstrip().endswith("?") and not OPEN_END.search(text)
        schedule_decide(ver, GRACE_COMPLETE if finished else GRACE_OPEN)
    else:
        with S.plock:  # our team started talking: the client's question is finished
            ver = S.pending_ver if S.pending else None
        if ver is not None:
            schedule_decide(ver, 0)
    if llm.needs_translation(text, lang):
        try:
            item["english"] = llm.to_english(text)
            if S.meeting:
                S.meeting.set_english(text, item["english"])
            broadcast_threadsafe({"type": "translation", "id": item["id"], "english": item["english"]})
        except Exception:  # noqa: BLE001
            pass


ECHO_WINDOW = 8.0   # s: the same words on both sources within this time = speakers leaking into our mic


def _similar(a: str, b: str) -> bool:
    import difflib
    if not a or not b:
        return False
    if difflib.SequenceMatcher(None, a, b).ratio() >= 0.6:
        return True
    sa, sb = a.split(), b.split()
    short, long_ = (sa, set(sb)) if len(sa) <= len(sb) else (sb, set(sa))
    return len(short) >= 2 and sum(w in long_ for w in short) / len(short) >= 0.8


def drop_echo(speaker: str, text: str, iid: str, now: float) -> bool:
    """Without headphones our mic re-hears the call audio, so one sentence shows up twice (seen in real calls:
    mic "Aarmi na kuch dekha ki aisa kyun?" right after call audio "Aapne kuch dekha ki aisa kyun?").
    Keep the call-audio copy; drop (or remove) the mic copy."""
    key = norm(text)
    for t0, spk, k, other_id, other_text in list(S.heard):
        if spk == speaker or now - t0 > ECHO_WINDOW or not _similar(key, k):
            continue
        if speaker == "Our team":
            return True                     # mic copy of what the call audio just said
        # call audio arrived after its mic echo: take the mic copy out of the transcript and the notes
        S.heard.remove((t0, spk, k, other_id, other_text))
        for i in range(len(S.transcript) - 1, -1, -1):
            if S.transcript[i]["id"] == other_id:
                del S.transcript[i]
                break
        if S.meeting:
            for i in range(len(S.meeting.log) - 1, -1, -1):
                e = S.meeting.log[i]
                if e["speaker"] == "Our team" and e["text"] == other_text and i >= S.meeting.noted_upto:
                    del S.meeting.log[i]
                    break
        broadcast_threadsafe({"type": "transcript_remove", "id": other_id})
        break
    S.heard.append((now, speaker, key, iid, text))
    return False


def on_level(speaker: str, level: float):
    broadcast_threadsafe({"type": "level", "speaker": speaker, "level": round(level, 2)})


listener = Listener(on_segment, on_level)


# ---------------------------------------------------------------- meeting: brief, notes, MoM
async def prepare_brief(text: str):
    if not S.facts or S.preparing:
        return
    S.preparing = True
    name = S.client_name
    client = get_client(name)
    try:
        await broadcast({"type": "brief_status", "state": "working", "text": "Reading the brief…"})
        from datetime import date as _d
        compare = await asyncio.to_thread(meeting.plan_brief_periods, text, _d.fromisoformat(S.facts.anchor),
                                          _d.fromisoformat(S.facts.first_date))
        if not compare:
            await broadcast({"type": "brief_status", "state": "error",
                             "text": "I couldn't find the dates in the brief. Mention them, e.g. '1-7 Nov 2026 vs previous week'."})
            return
        label = f"{compare.cur.label()} vs {compare.prev.label()}"
        await broadcast({"type": "brief_status", "state": "working",
                         "text": f"Meeting period: {label}. Pulling exact pages, queries and landing pages…"})
        ranges = {"b0": (compare.cur.start.isoformat(), compare.cur.end.isoformat()),
                  "b1": (compare.prev.start.isoformat(), compare.prev.end.isoformat())}
        data = await asyncio.to_thread(fetch_range, client, ranges)
        S.facts.add_brief(text, compare, data)
        S.cache.clear()
        table = S.facts.period_table(compare)
        S.brief = {"client": name, "text": text, "compare": compare, "prep": "", "table": table, "label": label}
        await broadcast({"type": "brief", "brief": brief_public()})
        await broadcast({"type": "brief_status", "state": "working",
                         "text": "Analysing every metric, page and query; writing likely client questions…"})
        pack = S.facts.brief_pack()
        if S.docs and S.docs.docs:  # attached audit / reports: likely questions on them too
            pack += "\n\nATTACHED DOCUMENTS:\n" + "\n\n".join(
                f"{d['name']}: {d.get('summary') or d['overview']}" for d in S.docs.docs)[:3500]
        prof = memory.profile_block(name)
        if prof:  # what we learned on earlier calls: pre-empt their worries, report on our promises
            pack += ("\n\nCLIENT MEMORY (from our earlier calls):\n" + prof + "\n\n"
                     + memory.history_context(name, n=2))[:3500]
        prep = await asyncio.to_thread(meeting.prepare_notes, text, pack)
        S.brief["prep"] = prep
        await asyncio.to_thread(meeting.save_brief, name, text, compare, data, prep)
        await broadcast({"type": "brief", "brief": brief_public()})
        await broadcast({"type": "brief_status", "state": "ready", "text": f"Ready for the meeting ({label})."})
    except Exception as e:  # noqa: BLE001
        await broadcast({"type": "brief_status", "state": "error", "text": f"Preparation failed: {e}"})
    finally:
        S.preparing = False


async def add_document(getter, label: str):
    """Read a document (upload or link) in the background, then write its short summary."""
    store, name = S.docs, S.client_name
    if not store:
        return
    await broadcast({"type": "doc_status", "state": "working", "text": f"Reading {label}…"})
    try:
        data, filename, ctype, source, how = await asyncio.to_thread(getter)
        doc = await asyncio.to_thread(store.add, data, filename, ctype, source)
    except docs.NeedsSignIn:
        await broadcast({"type": "doc_status", "state": "error", "text": "That link needs a login."})
        return
    except Exception as e:  # noqa: BLE001
        await broadcast({"type": "doc_status", "state": "error", "text": f"Couldn't read {label}: {e}"})
        return
    S.cache.clear()
    if S.client_name == name:
        await broadcast({"type": "docs", "docs": store.public()})
    await broadcast({"type": "doc_status", "state": "working",
                     "text": f"Read “{doc['name']}” ({len(doc['chunks'])} parts{', ' + how if how else ''}). "
                             "Writing a short summary…"})
    try:
        summary = await asyncio.to_thread(docs.summarize, store, doc["id"])
        if summary:
            store.set_summary(doc["id"], summary)
            S.cache.clear()
    except Exception:  # noqa: BLE001
        pass  # the document is still searchable without its summary
    if S.client_name == name:
        await broadcast({"type": "docs", "docs": store.public()})
    await broadcast({"type": "doc_status", "state": "ready",
                     "text": f"“{doc['name']}” is ready: questions about it will be answered from it."})


def crawl_info(name: str | None) -> dict | None:
    if not name:
        return None
    p = crawler.CRAWL_DIR / (re.sub(r"[^A-Za-z0-9_-]+", "_", name) + "_meta.json")
    if not p.exists():
        return None
    try:
        import json as _json
        return _json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def top_gsc_pages(name: str, n: int = 150) -> list[str]:
    snap = load_snapshot(name) or {}
    tbl = (snap.get("gsc") or {}).get("page") or {}
    clicks = {}
    for key in ("m0", "m1"):
        for r in tbl.get(key, []) or []:
            clicks[r[0]] = clicks.get(r[0], 0) + r[1]
    return [u for u, _ in sorted(clicks.items(), key=lambda x: -x[1])[:n]]


async def run_tech_crawl(name: str):
    """Button-only: crawl the site, check key pages in Google's index, save it as the Tech Crawl document."""
    import json as _json
    client = get_client(name)
    S.crawling, last = name, [0.0]
    S.crawl_stop.clear()

    def progress(text: str):
        if time.time() - last[0] > 0.7:
            last[0] = time.time()
            broadcast_threadsafe({"type": "crawl_status", "state": "working", "client": name, "text": text})
    try:
        root = crawler.site_root(client)
        await broadcast({"type": "crawl_status", "state": "working", "client": name, "text": f"Starting Tech Crawl of {root}…"})
        res = await asyncio.to_thread(crawler.run_crawl, client, top_gsc_pages(name), progress, S.crawl_stop)
        await broadcast({"type": "crawl_status", "state": "working", "client": name, "text": "Analysing pages and issues…"})
        built = await asyncio.to_thread(crawler.to_document, name, res)
        store = S.docs if S.docs and S.docs.client == name else docs.DocStore(name)
        await asyncio.to_thread(store.add_built, built["name"], "crawl", "techcrawl", built["overview"],
                                built["summary"], built["sheets"], built["facets"])
        meta = {"when": datetime.now().isoformat(timespec="minutes"), "pages": built["stats"]["pages"],
                "issues": built["stats"]["issues"], "csv": built["csv"], "root": res["crawler"].root,
                "complete": res["crawler"].complete, "secs": res["secs"]}
        (crawler.CRAWL_DIR / (re.sub(r"[^A-Za-z0-9_-]+", "_", name) + "_meta.json")).write_text(
            _json.dumps(meta), encoding="utf-8")
        S.cache.clear()
        if S.client_name == name:
            await broadcast({"type": "docs", "docs": store.public()})
        await broadcast({"type": "crawl_status", "state": "ready", "client": name, "crawl": meta,
                         "text": f"Tech Crawl done: {meta['pages']:,} URLs, {meta['issues']} issue types in "
                                 f"{meta['secs']}s" + (" (stopped early)" if res["stopped"] else "") +
                                 ". Questions about the site's technical SEO now use it."})
    except Exception as e:  # noqa: BLE001
        await broadcast({"type": "crawl_status", "state": "error", "client": name, "text": f"Tech Crawl failed: {e}"})
    finally:
        S.crawling = None


async def notes_loop():
    """Take meeting notes in small chunks while the meeting runs (keeps MoM instant at the end)."""
    while True:
        await asyncio.sleep(40)
        m = S.meeting
        if m and m.active:
            try:
                if await asyncio.to_thread(m.take_notes):
                    await share_people_found(m)
            except Exception:  # noqa: BLE001
                pass


async def share_people_found(m: "meeting.Meeting"):
    """Offer names heard in the call (not on any list yet) as one-click attendee suggestions."""
    if not people.ENABLED or not m.people_found or m.client in (DEMO_CLIENT, "Unknown") or is_internal(m.client):
        return
    found, m.people_found = m.people_found, []
    before = {s["name"] for s in people.suggestions(m.client)}
    sugg = people.add_found(m.client, found)
    if S.client_name == m.client and {s["name"] for s in sugg} - before:
        await broadcast({"type": "people", "people": people.public(m.client)})


async def finish_meeting():
    m = S.meeting
    if not m or not m.log:
        return
    m.end = m.end or datetime.now()
    await broadcast({"type": "mom_status", "state": "working", "text": "Writing the Minutes of Meeting…"})
    try:
        md, path = await asyncio.to_thread(m.generate_mom)
        await broadcast({"type": "mom", "markdown": md, "path": path})
        await broadcast({"type": "mom_status", "state": "ready", "text": f"MoM saved: {path}"})
    except Exception as e:  # noqa: BLE001
        await broadcast({"type": "mom_status", "state": "error", "text": f"MoM failed: {e}"})
        return
    await share_people_found(m)
    await archive_meeting(path)
    await learn_from_meeting(m)


async def archive_meeting(mom_path: str):
    """File this call's short summary under its month in Previous Meeting Notes."""
    try:
        from pathlib import Path as _P
        note = await asyncio.to_thread(notes_archive.ensure_note, _P(mom_path).stem, True)
        if note:
            await broadcast({"type": "notes_updated", "id": note["id"], "title": note["title"],
                             "month": note["month"]})
    except Exception as e:  # noqa: BLE001
        await broadcast({"type": "status", "level": "error", "text": f"Saving meeting notes failed: {e}"})


async def learn_from_meeting(m: "meeting.Meeting"):
    """Update the client's long-term memory from this call's MoM."""
    if m.client in (DEMO_CLIENT, "Unknown") or is_internal(m.client) or not m.mom or getattr(m, "learned", False):
        return
    if not memory.worth_learning(m.log):
        await broadcast({"type": "memory_status", "state": "skip",
                         "text": "Client memory not updated: the client barely spoke on this call."})
        return
    await broadcast({"type": "memory_status", "state": "working", "text": "🧠 Learning from this call…"})
    try:
        await asyncio.to_thread(memory.learn, m.client, m.mom, m.start)
        m.learned = True
        S.cache.clear()
        if S.client_name == m.client:
            await broadcast({"type": "memory", "memory": memory.public(m.client)})
        await broadcast({"type": "memory_status", "state": "ready",
                         "text": f"🧠 Client memory updated for {m.client}."})
    except Exception as e:  # noqa: BLE001
        await broadcast({"type": "memory_status", "state": "error", "text": f"Client memory update failed: {e}"})


# ---------------------------------------------------------------- routes
@app.on_event("startup")
async def startup():
    S.loop = asyncio.get_running_loop()
    clients = load_clients()
    first = next((c["name"] for c in clients if not c.get("demo") and not c.get("internal") and snapshot_path(c["name"]).exists()), DEMO_CLIENT)
    meta = await asyncio.to_thread(select_client, first)
    if meta.get("stale"):
        asyncio.create_task(refresh_in_background(first))
    asyncio.create_task(notes_loop())


@app.on_event("shutdown")
def shutdown():
    listener.stop()


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers=NO_CACHE)


@app.get("/api/state")
def state():
    clients = []
    for c in load_clients():
        has = (c["name"] == S.client_name and S.facts is not None) or snapshot_path(c["name"]).exists()
        clients.append({"name": c["name"], "demo": bool(c.get("demo")), "internal": bool(c.get("internal")),
                        "has_data": has})
    m = S.meeting
    return {"clients": clients, "selected": S.client_name, "meta": S.facts.meta() if S.facts else None,
            "listening": listener.active, "groq": llm.enabled(), "google": CLIENT_SECRET_FILE.exists(),
            "auto_answer": S.auto_answer, "transcript": list(S.transcript),
            "lang_mode": S.lang_mode, "lang_modes": llm.LANG_MODES, "brief": brief_public(), "docs": docs_public(),
            "crawl": crawl_info(S.client_name), "crawling": S.crawling,
            "memory": memory.public(S.client_name) if S.client_name else None,
            "people": people.public(S.client_name),
            "mom": {"markdown": m.mom, "path": m.mom_path} if m and m.mom else None}


class NameBody(BaseModel):
    name: str


class AskBody(BaseModel):
    question: str


class ListenBody(BaseModel):
    on: bool
    mic: bool = True


class AutoBody(BaseModel):
    on: bool


class LangBody(BaseModel):
    mode: str


class BriefBody(BaseModel):
    text: str


class UploadBody(BaseModel):
    name: str
    data: str          # base64 file content
    type: str = ""


class LinkBody(BaseModel):
    url: str


class IdBody(BaseModel):
    id: str


class PickBody(BaseModel):
    qid: str
    index: int = -1    # -1 = the original detected question, 0-2 = a suggestion


@app.post("/api/select")
async def api_select(b: NameBody):
    try:
        meta = await asyncio.to_thread(select_client, b.name)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}
    if (meta.get("stale") or not meta.get("has_data")) and not meta.get("internal"):
        asyncio.create_task(refresh_in_background(b.name))
    return {**meta, "brief": brief_public(), "docs": docs_public(), "crawl": crawl_info(b.name),
            "memory": memory.public(b.name), "people": people.public(b.name)}


class TextBody(BaseModel):
    text: str


class TeamBody(BaseModel):
    me: str | None = None
    team: list[str] | None = None


class PeopleBody(BaseModel):
    people: list[str]


class PersonBody(BaseModel):
    name: str
    side: str = "client"


@app.post("/api/people/team")
async def api_people_team(b: TeamBody):
    """Our team: entered once, used for every client."""
    people.save_team(b.me, b.team)
    return {"people": people.public(S.client_name)}


@app.post("/api/people/client")
async def api_people_client(b: PeopleBody):
    """The selected client's people (remembered for the next call)."""
    if not S.client_name:
        return {"error": "Select a client first."}
    people.save_client(S.client_name, people=b.people)
    return {"people": people.public(S.client_name)}


@app.post("/api/people/accept")
async def api_people_accept(b: PersonBody):
    if S.client_name:
        people.accept(S.client_name, b.name, "ours" if b.side == "ours" else "client")
    return {"people": people.public(S.client_name)}


@app.post("/api/people/dismiss")
async def api_people_dismiss(b: PersonBody):
    if S.client_name:
        people.dismiss(S.client_name, b.name)
    return {"people": people.public(S.client_name)}


@app.post("/api/people/past")
async def api_people_past():
    """Suggest names found in this client's recent MoMs (one AI call)."""
    if not S.client_name:
        return {"error": "Select a client first."}
    files = sorted(meeting.MOM_DIR.glob(f"MoM_{meeting._safe(S.client_name)}_*.md"), reverse=True)[:3]
    if not files:
        return {"error": f"No saved MoMs for {S.client_name} yet.", "people": people.public(S.client_name)}
    try:
        texts = [f.read_text(encoding="utf-8", errors="replace") for f in files]
        await asyncio.to_thread(people.from_past_moms, S.client_name, texts)
    except Exception as e:  # noqa: BLE001
        return {"error": f"Could not read names from past meetings: {e}", "people": people.public(S.client_name)}
    return {"people": people.public(S.client_name)}


@app.post("/api/memory/save")
async def api_memory_save(b: TextBody):
    """The AM corrects / adds to what वाणी knows about the client."""
    if not S.client_name:
        return {"error": "no client"}
    memory.set_profile(S.client_name, b.text)
    S.cache.clear()
    return {"memory": memory.public(S.client_name)}


@app.post("/api/memory/clear")
async def api_memory_clear():
    if S.client_name:
        memory.clear(S.client_name)
        S.cache.clear()
    return {"memory": memory.public(S.client_name) if S.client_name else None}


@app.get("/api/notes")
async def api_notes():
    """Previous Meeting Notes: month folders with their meetings."""
    return {"months": await asyncio.to_thread(notes_archive.list_notes)}


@app.get("/api/notes/{mid}")
async def api_note(mid: str):
    note = await asyncio.to_thread(notes_archive.ensure_note, mid)
    return note or {"error": "Meeting note not found."}


@app.post("/api/memory/learn")
async def api_memory_learn():
    """Learn from the last call again (e.g. after the MoM was regenerated)."""
    m = S.meeting
    if not m or not m.mom:
        return {"error": "No finished call with a MoM yet."}
    m.learned = False
    asyncio.create_task(learn_from_meeting(m))
    return {"learning": True}


@app.post("/api/prefetch")
async def api_prefetch(b: NameBody):
    client = get_client(b.name)
    if not client:
        return {"error": "unknown client"}
    if client.get("internal"):
        return {"error": "Internal Call has no data of its own: ask about any client by name."}
    if S.busy_prefetch:
        return {"error": "a refresh is already running"}
    S.busy_prefetch = True
    await broadcast({"type": "status", "level": "info", "text": f"Fetching GA4 + GSC for {b.name}…"})
    try:
        t = time.perf_counter()
        await asyncio.to_thread(prefetch, client)
        meta = await asyncio.to_thread(select_client, b.name)
        await broadcast({"type": "status", "level": "ok",
                         "text": f"{b.name}: data refreshed in {time.perf_counter() - t:.1f}s"})
        return {**meta, "brief": brief_public()}
    except Exception as e:  # noqa: BLE001
        await broadcast({"type": "status", "level": "error", "text": f"Refresh failed: {e}"})
        return {"error": str(e)}
    finally:
        S.busy_prefetch = False


@app.post("/api/ask")
async def api_ask(b: AskBody):
    if b.question.strip():
        asyncio.create_task(answer_typed(b.question.strip()))
    return {"ok": True}


@app.post("/api/listen")
async def api_listen(b: ListenBody):
    if b.on:
        listener.start(use_mic=b.mic)
        await asyncio.sleep(0.6)
        errs = listener.errors()
        if errs:
            listener.stop()
            return {"listening": False, "error": "; ".join(errs)}
        if not S.meeting or not S.meeting.active or S.meeting.client != S.client_name:
            S.meeting = meeting.Meeting(S.client_name or "Unknown", S.brief["text"] if S.brief else "")
        return {"listening": True, "meeting_started": S.meeting.start.strftime("%H:%M")}
    listener.stop()
    asyncio.create_task(finish_meeting())  # MoM straight after the meeting
    return {"listening": False, "mom": "generating" if S.meeting and S.meeting.log else None}


@app.post("/api/mom")
async def api_mom():
    """Generate (or regenerate) the MoM now, e.g. if listening was not stopped."""
    if not S.meeting or not S.meeting.log:
        return {"error": "No meeting transcript yet. Start listening during the call."}
    asyncio.create_task(finish_meeting())
    return {"ok": True}


@app.post("/api/auto")
async def api_auto(b: AutoBody):
    S.auto_answer = b.on
    return {"auto_answer": S.auto_answer}


@app.post("/api/lang")
async def api_lang(b: LangBody):
    if b.mode in llm.LANG_MODES:
        S.lang_mode = b.mode
    return {"lang_mode": S.lang_mode}


@app.post("/api/brief")
async def api_brief(b: BriefBody):
    if not b.text.strip():
        return {"error": "empty brief"}
    if is_internal(S.client_name):
        return {"error": "Meeting prep needs one client's data. On an internal call just ask about any client by name."}
    if not S.facts:
        return {"error": "pick a client with data first"}
    asyncio.create_task(prepare_brief(b.text.strip()))
    return {"ok": True}


@app.post("/api/brief/clear")
async def api_brief_clear():
    if S.client_name:
        meeting.clear_brief(S.client_name)
        await asyncio.to_thread(select_client, S.client_name)
    return {"ok": True}


@app.post("/api/crawl")
async def api_crawl(b: NameBody):
    """Tech Crawl button: start a crawl; pressing it again while running stops it (results so far are kept)."""
    if S.crawling:
        S.crawl_stop.set()
        return {"stopping": True, "client": S.crawling}
    c = get_client(b.name)
    if not c:
        return {"error": "unknown client"}
    if c.get("demo") or c.get("internal"):
        return {"error": "Tech Crawl needs a real client website: select that client first."}
    asyncio.create_task(run_tech_crawl(b.name))
    return {"started": True}


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(STATIC / "favicon.ico")


@app.get("/mini")
def mini_page():
    """Mini Vani: compact window with only suggested questions and their answers."""
    return FileResponse(STATIC / "mini.html", headers=NO_CACHE)


@app.get("/api/mini")
def api_mini():
    """What Mini Vani needs when it opens (or reconnects): recent detected questions, newest first."""
    qs = [{"qid": k, "question": v["original"], "clarified": v["q"], "suggestions": v["sugg"],
           "done": v["done"], "ts": v.get("ts", ""), "unsure": v.get("unsure", False)}
          for k, v in list(S.questions.items())[-8:]]
    return {"client": S.client_name, "listening": listener.active, "auto_answer": S.auto_answer,
            "has_data": S.facts is not None, "questions": qs[::-1]}


@app.post("/api/pick")
async def api_pick(b: PickBody):
    """The AM clicked the detected question or one of its suggestions."""
    q = S.questions.get(b.qid)
    if not q:
        return {"error": "question expired"}
    if b.index >= 0 and b.index >= len(q["sugg"]):
        return {"error": "no such suggestion"}
    q["done"] = True
    await broadcast({"type": "question_resolved", "qid": b.qid, "picked": b.index})
    if b.index < 0:
        asyncio.create_task(answer(q["q"], "auto", q["stt_ms"], original=q["original"], understand_ms=q["ums"]))
    else:
        asyncio.create_task(answer(q["sugg"][b.index], "picked"))
    return {"ok": True}


@app.post("/api/simulate")
async def api_simulate(b: AskBody):
    """Testing without a call: treat the text as something the client just said (skips speech-to-text)."""
    item = {"id": uuid.uuid4().hex[:8], "speaker": "Client", "text": b.question.strip(), "question": False,
            "ts": time.strftime("%H:%M:%S"), "stt_ms": 0, "lang": "english"}
    S.transcript.append(item)
    await broadcast({"type": "transcript", **item})
    with S.plock:
        S.pending = [item]
        S.pending_ver += 1
        S.pending_last = time.time()
        ver = S.pending_ver
    asyncio.create_task(decide(ver, 0))
    return {"ok": True}


@app.get("/api/suggest")
def api_suggest(q: str = ""):
    """Type-ahead: up to 3 questions for what the AM is typing (local, ~10-30 ms)."""
    return {"suggestions": glossary.autocomplete(q, list(dict.fromkeys(reversed(S.asked))))}


@app.post("/api/docs/upload")
async def api_docs_upload(b: UploadBody):
    import base64
    if not S.docs:
        return {"error": "pick a client first"}
    try:
        raw = base64.b64decode(b.data.split(",", 1)[-1])
    except Exception:  # noqa: BLE001
        return {"error": "could not read the file"}
    if len(raw) > docs.MAX_BYTES:
        return {"error": "file is larger than 25 MB"}
    asyncio.create_task(add_document(lambda: (raw, b.name, b.type, "upload", ""), b.name))
    return {"ok": True}


@app.post("/api/docs/link")
async def api_docs_link(b: LinkBody):
    url = b.url.strip()
    if not S.docs:
        return {"error": "pick a client first"}
    if not re.match(r"(https?://)?[\w.-]+\.[a-z]{2,}(/|$)", url, re.I):
        return {"error": "that doesn't look like a link"}

    def get():
        data, name, ctype, how = docs.fetch_link(url)
        return data, name, ctype, url, how
    asyncio.create_task(add_document(get, "the link"))
    return {"ok": True}


@app.post("/api/docs/remove")
async def api_docs_remove(b: IdBody):
    if S.docs:
        S.docs.remove(b.id)
        S.cache.clear()
    return {"docs": docs_public()}


@app.websocket("/ws")
async def ws(websocket: WebSocket):
    await websocket.accept()
    S.sockets.add(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        S.sockets.discard(websocket)
