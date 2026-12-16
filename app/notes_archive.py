"""Previous Meeting Notes: a month-wise archive of short summaries of every client meeting.

Source of truth is the full MoM saved after each call (data/mom/MoM_<client>_<YYYY-MM-DD>_<HHMM>.md).
For each MoM a short summary is stored in a month folder, readable in Explorer too:

    data/meeting_notes/2026-12 December 2026/Organica - 10 Dec 2026 (15.01).md

A summary is written automatically right after a call's MoM, and on first open for older MoMs.
If the MoM is regenerated later, its summary is rewritten on the next open.
"""
import re
import threading
from datetime import datetime
from pathlib import Path

from . import llm
from .config import DATA_DIR, DEMO_CLIENT, INTERNAL_CLIENT, load_clients
from .meeting import MOM_DIR, _safe

NOTES_DIR = DATA_DIR / "meeting_notes"
NOTES_DIR.mkdir(exist_ok=True)

MOM_RX = re.compile(r"^MoM_(.+)_(\d{4}-\d{2}-\d{2})_(\d{4})$")
SOURCE_RX = re.compile(r"<!-- source: (MoM_[^ ]+) -->")
SECTIONS = [
    ("Key discussion points", ("Summary", "Discussion points", "Key data shared", "Observations")),
    ("Decisions made", ("Decisions taken",)),
    ("Client feedback & inputs", ("Client feedback", "Client questions & our answers")),
    ("Pending tasks & action items", ("Action items",)),
    ("Next steps & follow-ups", ("Next steps",)),
]

SUMMARY_SYS = """You condense the Minutes of Meeting of an SEO agency's client call into short notes that our team
will reread before the next call with this client. Use only what the MoM says; never invent names, owners,
dates, numbers or decisions. Keep exact numbers. Collaborative language (we/our). Markdown, exactly these
five headings in this order, 2-5 short bullets each (write "- None noted." if the MoM has nothing for one):

## Key discussion points
## Decisions made
## Client feedback & inputs
(what the client said, asked, liked, worried about or requested)
## Pending tasks & action items
(one per bullet: action — owner — due, using "TBD" where the MoM does)
## Next steps & follow-ups

No title, no intro, no closing line."""

# MoMs written with speaker tags (Phase 1 speaker-aware notes) get a priority-ordered summary instead.
SECTIONS_SPK = [
    ("🔴 High priority", ("🔴 High priority", "High priority")),
    ("Client input & feedback", ("Client input",)),
    ("Client decisions", ("Client decisions",)),
    ("Internal discussion", ("Internal discussion",)),
    ("Pending tasks & action items", ("Action items",)),
    ("Next steps & follow-ups", ("Next steps",)),
]

SUMMARY_SYS_SPK = """You condense the Minutes of Meeting of an SEO agency's client call into short notes that our team
will reread before the next call with this client. The MoM tags who said each point (**Name (Client)**,
**Our side**, ", likely"...): KEEP those tags at the start of every bullet. Use only what the MoM says; never invent
names, owners, dates, numbers or decisions. Keep exact numbers. SHORT: at most 5 bullets per heading (merge
similar points; keep the most important), each bullet under 25 words. Markdown, exactly these six headings in
this order (write "- None noted." if the MoM has nothing for one):

## 🔴 High priority
(client concerns, urgent requirements/deadlines, approvals we await, promises we made)
## Client input & feedback
## Client decisions
## Internal discussion
## Pending tasks & action items
(one per bullet: action — owner (Client / Our team) — due, "TBD" where the MoM does)
## Next steps & follow-ups

No title, no intro, no closing line."""


# Internal team calls (no client on the call) get their own summary.
SECTIONS_INT = [
    ("Key discussion points (by client / topic)", ("Summary", "Discussion by client / topic", "Key data shared")),
    ("Decisions made", ("Decisions taken",)),
    ("Blockers & risks", ("Blockers & risks",)),
    ("Pending tasks & action items", ("Action items",)),
    ("Next steps & follow-ups", ("Next steps",)),
]

SUMMARY_SYS_INT = """You condense the Minutes of Meeting of an SEO agency's INTERNAL team call (no client on the call)
into short notes the team will reread later. Use only what the MoM says; never invent names, owners, dates, numbers
or decisions. Keep exact numbers and always name the client/project a point is about. SHORT: at most 6 bullets per
heading, each under 25 words. Markdown, exactly these five headings in this order (write "- None noted." if the MoM
has nothing for one):

## Key discussion points (by client / topic)
(start each bullet with **<client or topic>:**)
## Decisions made
## Blockers & risks
## Pending tasks & action items
(one per bullet: action — owner — client/project — due, "TBD" where the MoM does)
## Next steps & follow-ups

No title, no intro, no closing line."""


def _is_speaker_mom(mom: str) -> bool:
    return "## Client input" in mom and "## Internal discussion" in mom


def _is_internal_mom(mom: str) -> bool:
    return "## Discussion by client / topic" in mom or "Minutes of Meeting: Internal Call" in mom[:300]


def _kind(mom: str) -> tuple[list, str]:
    if _is_internal_mom(mom):
        return SECTIONS_INT, SUMMARY_SYS_INT
    if _is_speaker_mom(mom):
        return SECTIONS_SPK, SUMMARY_SYS_SPK
    return SECTIONS, SUMMARY_SYS


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(mid: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(mid, threading.Lock())


def _client_names() -> dict[str, str]:
    try:
        return {_safe(c["name"]): c["name"] for c in load_clients()}
    except Exception:  # noqa: BLE001
        return {}


def _parse(path: Path, names: dict[str, str]) -> dict | None:
    m = MOM_RX.match(path.stem)
    if not m:
        return None
    slug = m.group(1)
    if slug == _safe(DEMO_CLIENT):
        return None
    try:
        when = datetime.strptime(m.group(2) + m.group(3), "%Y-%m-%d%H%M")
    except ValueError:
        return None
    client = "Internal Call" if slug == _safe(INTERNAL_CLIENT) else names.get(slug)
    if not client:  # client removed from clients.yaml: take it from the MoM title
        try:
            head = path.read_text(encoding="utf-8", errors="replace")[:300]
            t = re.search(r"#\s*Minutes of Meeting:\s*(.+)", head)
            client = t.group(1).strip() if t else ""
        except OSError:
            client = ""
        client = client or slug.replace("_", " ").title()
    return {"id": path.stem, "client": client, "when": when, "path": path}


def _note_path(info: dict) -> Path:
    w = info["when"]
    folder = NOTES_DIR / w.strftime("%Y-%m %B %Y")
    name = re.sub(r'[<>:"/\\|?*]', "", info["client"]).strip() or "Client"
    return folder / f"{name} - {w.day} {w:%b %Y} ({w:%H.%M}).md"


def _title(info: dict) -> str:
    w = info["when"]
    return f"{info['client']} – {w.day} {w:%b}"


def _mom_only(text: str) -> str:
    """The MoM without the appended full transcript."""
    return text.split("\n## Full transcript", 1)[0].rsplit("\n---", 1)[0] if "## Full transcript" in text else text


def _sections(md: str) -> dict[str, str]:
    out, cur, buf = {}, None, []
    for line in md.splitlines():
        h = re.match(r"^##\s+(.+?)\s*$", line)
        if h:
            if cur:
                out[cur] = "\n".join(buf).strip()
            cur, buf = h.group(1), []
        elif cur:
            buf.append(line)
    if cur:
        out[cur] = "\n".join(buf).strip()
    return out


def _fallback(mom: str) -> str:
    """No AI available: copy the matching MoM sections as they are."""
    secs = _sections(mom)
    parts = []
    for head, sources in _kind(mom)[0]:
        body = "\n\n".join(secs[s] for s in sources if secs.get(s) and "none noted" not in secs[s].lower())
        parts.append(f"## {head}\n{body or '- None noted.'}")
    return "\n\n".join(parts)


def _summarise(mom: str) -> str:
    text = mom[:14000]  # stays well inside the free tier's 8k tokens/min
    err = None
    sys = _kind(mom)[1]
    for model in (llm.NOTES_MODEL, llm.GROQ_FALLBACK_MODEL):
        try:
            md = llm.chat(sys, text, model=model, max_tokens=2000, timeout=90, wait_on_limit=60).strip()
            if md.count("## ") >= 4 and "next steps" in md.lower():
                if sys is SUMMARY_SYS_SPK:
                    from . import people
                    md = people.normalize_tags(md)
                return md
        except Exception as e:  # noqa: BLE001
            err = e
    if err:
        print(f"[notes] summary via AI failed ({err}); using MoM sections")
    return _fallback(mom)


def _find(mid: str) -> dict | None:
    if not MOM_RX.match(mid or ""):
        return None
    p = MOM_DIR / f"{mid}.md"
    return _parse(p, _client_names()) if p.is_file() else None


def ensure_note(mid: str, force: bool = False) -> dict | None:
    """Return the note for a MoM id, writing (or rewriting, if the MoM is newer) its summary when needed."""
    info = _find(mid)
    if not info:
        return None
    note = _note_path(info)
    with _lock(mid):
        stale = not note.is_file() or note.stat().st_mtime < info["path"].stat().st_mtime
        if force or stale:
            mom = _mom_only(info["path"].read_text(encoding="utf-8", errors="replace"))
            w = info["when"]
            body = _summarise(mom)
            note.parent.mkdir(parents=True, exist_ok=True)
            note.write_text(f"# {info['client']} – {w.day} {w:%b %Y}, {w:%H:%M}\n<!-- source: {mid}.md -->\n\n"
                            f"{body}\n", encoding="utf-8")
    text = note.read_text(encoding="utf-8")
    summary = SOURCE_RX.sub("", text.split("\n", 1)[1] if "\n" in text else "").strip()
    w = info["when"]
    return {"id": mid, "client": info["client"], "title": _title(info), "month": w.strftime("%B %Y"),
            "date": f"{w.day} {w:%b %Y}", "time": w.strftime("%H:%M"), "summary": summary, "note_path": str(note),
            "mom": _mom_only(info["path"].read_text(encoding="utf-8", errors="replace")),
            "mom_path": str(info["path"])}


def list_notes() -> list[dict]:
    """Month folders (newest first), each with its meetings (newest first)."""
    names = _client_names()
    months: dict[str, dict] = {}
    for p in MOM_DIR.glob("MoM_*.md"):
        info = _parse(p, names)
        if not info:
            continue
        w = info["when"]
        key = w.strftime("%Y-%m")
        mo = months.setdefault(key, {"key": key, "label": w.strftime("%B %Y"), "meetings": []})
        note = _note_path(info)
        mo["meetings"].append({"id": info["id"], "client": info["client"], "title": _title(info),
                               "date": f"{w.day} {w:%b %Y}", "time": w.strftime("%H:%M"), "sort": w.isoformat(),
                               "ready": note.is_file() and note.stat().st_mtime >= p.stat().st_mtime})
    out = sorted(months.values(), key=lambda m: m["key"], reverse=True)
    for mo in out:
        mo["meetings"].sort(key=lambda x: x["sort"], reverse=True)
        mo["count"] = len(mo["meetings"])
    return out
