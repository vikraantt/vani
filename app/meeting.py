"""Meeting intelligence: brief preparation, rolling notes, Minutes of Meeting (MoM).

Groq's free tier allows 8k tokens/min per model, and a 1-hour transcript is ~13k tokens.
So notes are taken in small chunks DURING the meeting (every ~1,200 words, on the notes
model's own budget), and the MoM at the end is assembled from those notes: ready in
seconds after the meeting instead of minutes.
"""
import json
import threading
from datetime import date, datetime

from . import llm
from .config import DATA_DIR, GROQ_CHAT_MODEL
from .periods import Compare, Period, llm_plan, parse

MOM_DIR = DATA_DIR / "mom"
BRIEF_DIR = DATA_DIR / "briefs"
MOM_DIR.mkdir(exist_ok=True)
BRIEF_DIR.mkdir(exist_ok=True)

NOTE_CHUNK_CHARS = 5000  # ~1,250 tokens of transcript per notes call


def _safe(name: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in name).strip("_").lower()


# ---------------------------------------------------------------- brief
PREP_SYS = """You are preparing our Account Manager for a client SEO meeting. You get the meeting brief and a
full data pack for the meeting period vs the previous period (metrics, branded split, daily view, page and
query movers, ranking changes, CTR analysis, top performers). Use collaborative language (we/our), English,
and ONLY numbers from the data. Never invent numbers, causes or pages. Write markdown:

## Story in 30 seconds
3 bullets with the headline: total clicks, branded clicks, non-branded clicks, impressions, CTR, average
position, GA4 sessions and conversions, each with % change, plus the one-line reason.

## Likely client questions
8-10 items formatted exactly as:
**Q:** question the client is likely to ask
**A:** 1-2 sentences we can say, with exact numbers.
Cover: why the overall change happened, branded vs non-branded, biggest losing and winning pages, keywords that
lost or gained rankings, impressions vs clicks / CTR, GA4 sessions and conversions, the weakest day, device
split, anything unusual or concerning.

## Watch-outs
2-4 bullets: weak spots or awkward questions and how to frame them honestly and constructively.

If the pack contains CLIENT MEMORY (what we learned on earlier calls), also add at the END:
## From previous calls
- Open promises we should report on (from memory; say "status to confirm" — we don't know if done).
- Their known worries / KPIs and how today's numbers answer them (exact numbers from the data).
- How they like answers (style tips).
Also make the likely questions reflect their known worries and recurring questions."""


def plan_brief_periods(text: str, anchor: date, first: date) -> Compare | None:
    """Briefs often use day ranges and week numbers ('Week 71 (1-7 Nov 2026)'), so the
    LLM planner goes first here (no latency pressure); the regex parser is the fallback."""
    c = llm_plan(text, anchor, first, llm.chat_json) if llm.enabled() else None
    return c or parse(text, anchor)


def prepare_notes(brief_text: str, pack: str) -> str:
    return llm.chat(PREP_SYS, f"MEETING BRIEF:\n{brief_text}\n\nDATA PACK:\n{pack}",
                    model=GROQ_CHAT_MODEL, max_tokens=3500, timeout=120, wait_on_limit=75)


def save_brief(client: str, text: str, compare: Compare, data: dict, prep: str):
    js = {"client": client, "text": text, "saved_at": datetime.now().isoformat(timespec="seconds"),
          "cur": [compare.cur.start.isoformat(), compare.cur.end.isoformat()],
          "prev": [compare.prev.start.isoformat(), compare.prev.end.isoformat()],
          "how": compare.how, "data": data, "prep": prep}
    (BRIEF_DIR / f"{_safe(client)}.json").write_text(json.dumps(js), encoding="utf-8")


def load_brief(client: str) -> dict | None:
    p = BRIEF_DIR / f"{_safe(client)}.json"
    if not p.exists():
        return None
    js = json.loads(p.read_text(encoding="utf-8"))
    cur = Period(date.fromisoformat(js["cur"][0]), date.fromisoformat(js["cur"][1]))
    prev = Period(date.fromisoformat(js["prev"][0]), date.fromisoformat(js["prev"][1]))
    from .periods import last_year
    js["compare"] = Compare(cur, prev, last_year(cur), js.get("how", "meeting brief"))
    return js


def clear_brief(client: str):
    p = BRIEF_DIR / f"{_safe(client)}.json"
    if p.exists():
        p.unlink()


# ---------------------------------------------------------------- notes + MoM
NOTES_SYS = """You take notes for an SEO agency's client call. Transcript speakers:
- "Client" = the call audio (the client side; may also include our remote colleagues),
- "Our team" = our account manager's microphone,
- "वाणी" = data-backed answers our assistant showed our account manager (only "said" if our team repeated it).
From this transcript chunk write concise markdown notes under these headings, omitting empty ones:
Discussion | Client questions & our answers | Data points shared | Decisions | Client feedback |
Action items (one per line: action — owner if stated — due date if stated).
Use collaborative language (we/our). Keep exact numbers. Do not invent anything not in the transcript."""

MOM_SYS = """You write the Minutes of Meeting (MoM) for an SEO agency's client call, from the meeting notes
(and brief). Professional, concise, collaborative language (we/our). Do NOT invent names, owners, dates or
decisions: if an owner or due date was not stated write "TBD"; if a section has nothing write "None noted."
Markdown, exactly these sections:

# Minutes of Meeting: <client>
**Date:** ... | **Time:** start-end (duration) | **Meeting focus:** <from brief, or inferred>
**Attendees:** Client team; our team (add names only if mentioned)

## Summary
3-5 bullets.
## Discussion points
## Client questions & our answers
A table: | # | Client question | Our answer |  — list EVERY question the client asked, in order, including
simple/opening ones ("how were overall clicks?") and Hindi/Hinglish ones (translated to English).
## Key data shared
Bullets with the exact numbers discussed.
## Observations
## Decisions taken
## Client feedback
## Action items
A table: | # | Action | Owner | Due |
## Next steps"""


# ---- speaker-aware versions (Phase 1: who said what, by side, with priorities). SPEAKER_NOTES=0 turns them off.
SPEAKER_RULES = """WHO SAID WHAT (most important):
- Lines from "<name> (Our team, our mic)" are certainly our team, said by that person.
- "Call audio" mixes the client side with any remote colleagues of ours. Decide each point's side from the
  content and the attendee list: the client talks about "our website/business/team", asks, requests, approves,
  complains, decides on their side; our team explains, presents, proposes, promises deliverables.
- Name a person only if they speak and are named in the talk (addressed, introduce themselves, or obvious from
  the attendee list, e.g. the only client person listed). Never invent a name.
- Tag every bullet at its start: **Name (Client)**, **Name (Our team)**, **Client side**, or **Our side**.
  Add ", likely" inside the brackets when the side or name is inferred, e.g. **Ayush (Client, likely)**."""

NOTES_SYS_SPK = """You take notes for an SEO agency's client call. You get the attendee list and a transcript chunk.
""" + SPEAKER_RULES + """
Write concise markdown notes under these headings, omitting empty ones:
High priority (client concerns/complaints, urgent requirements or deadlines, approvals we are waiting on,
promises we made to the client) | Client input (requirements, feedback, concerns, suggestions, approvals) |
Client decisions (commitments, confirmations) | Internal discussion (our explanations, strategies, suggestions) |
Client questions & our answers | Data points shared |
Action items (one per line: action — owner name or side — due date if stated).
"वाणी" lines are data our assistant showed us (only "said" if our team repeated it).
Keep exact numbers. Do not invent anything not in the transcript.
Last line, exactly: PEOPLE: Name=client; Name=ours  (every person NAMED in this chunk whose side is clear;
write "PEOPLE: none" if nobody was named)."""

MOM_SYS_SPK = """You write the Minutes of Meeting (MoM) for an SEO agency's client call, from speaker-tagged meeting
notes (and brief, attendee list). Professional, concise, collaborative language (we/our). Keep the speaker tags
from the notes (**Name (Client)**, **Our side**, ", likely" etc.) at the start of every bullet. Do NOT invent names,
owners, dates or decisions: if an owner or due date was not stated write "TBD"; if a section has nothing write
"None noted." Merge duplicates. Markdown, exactly these sections:

# Minutes of Meeting: <client>
**Date:** ... | **Time:** start-end (duration) | **Meeting focus:** <from brief, or inferred>
**Attendees:** Client: <names heard in the call, else "client team"> · Our team: <names heard, else "our team">

## Summary
3-5 bullets.
## 🔴 High priority
Client concerns and complaints, urgent requirements and deadlines, approvals we are waiting on, promises we made.
## Client input
Requirements, feedback, concerns, suggestions and approvals from the client.
## Client decisions
Commitments, confirmations and decisions by the client.
## Internal discussion
Our explanations, strategies and suggestions.
## Client questions & our answers
A table: | # | Asked by | Client question | Our answer |  — EVERY question the client asked, in order,
including simple/opening ones and Hindi/Hinglish ones (translated to English).
## Key data shared
Bullets with the exact numbers discussed.
## Action items
A table: | # | Action | Owner | Side | Due |  (Side = Client or Our team)
## Next steps"""


# ---- internal team calls (no client on the call): own notes + MoM format
INTERNAL_NOTES_SYS = """You take notes for an INTERNAL call of an SEO agency's own team (no client is on the call).
Transcript speakers:
- "Colleagues (call audio)" = teammates on the call,
- "<name> (our mic)" = the person running this assistant,
- "वाणी" = data-backed answers our assistant showed (only "said" if someone repeated it).
The team usually discusses several clients/projects. From this transcript chunk write concise markdown notes
under these headings, omitting empty ones:
Discussion by client / topic (a "### <client or topic>" sub-heading per client/project, bullets under it) |
Decisions | Blockers & risks | Questions raised & answers | Data points shared |
Action items (one per line: action — owner if stated — client/project — due date if stated).
Name a person only if they are named in the talk. Keep exact numbers. Do not invent anything not in the transcript."""

INTERNAL_MOM_SYS = """You write the Minutes of Meeting (MoM) for an INTERNAL call of an SEO agency's own team (no client
on the call), from the meeting notes. Professional and concise. Do NOT invent names, owners, dates or decisions: if an
owner or due date was not stated write "TBD"; if a section has nothing write "None noted." Merge duplicates.
Markdown, exactly these sections:

# Minutes of Meeting: Internal Call
**Date:** ... | **Time:** start-end (duration) | **Meeting focus:** <from the brief, or inferred>
**Attendees:** <the person on our mic, plus ONLY names actually spoken/addressed in the notes; the OUR TEAM list is
just for spelling and is not proof someone attended; else "our team">

## Summary
3-5 bullets.
## Discussion by client / topic
A "### <client or topic>" sub-heading per client/project discussed, 1-5 bullets each.
## Decisions taken
## Blockers & risks
## Questions raised & answers
## Key data shared
Bullets with the exact numbers discussed (name the client for each).
## Action items
A table: | # | Action | Owner | Client / project | Due |
## Next steps"""


def _speaker_mode() -> bool:
    from . import people
    return people.ENABLED


class Meeting:
    def __init__(self, client: str, brief_text: str = ""):
        from .config import is_internal
        self.client = client
        self.internal = is_internal(client)
        self.brief_text = brief_text
        self.start = datetime.now()
        self.end: datetime | None = None
        self.log: list[dict] = []
        self.notes: list[str] = []
        self.noted_upto = 0
        self.lock = threading.Lock()
        self.mom: str | None = None
        self.mom_path: str | None = None
        self.people_found: list[tuple[str, str]] = []   # names the notes model heard, with their side

    @property
    def active(self) -> bool:
        return self.end is None

    def add(self, speaker: str, text: str, english: str | None = None):
        self.log.append({"t": datetime.now().strftime("%H:%M:%S"), "speaker": speaker, "text": text,
                         "english": english})

    def set_english(self, text: str, english: str):
        for e in reversed(self.log):
            if e["text"] == text and not e.get("english"):
                e["english"] = english
                return

    @staticmethod
    def _fmt(entries: list[dict], labels: bool = False, internal: bool = False) -> str:
        from . import people
        out = []
        for e in entries:
            if internal:
                who = {"Client": "Colleagues (call audio)",
                       "Our team": f"{people.me_name() or 'Me'} (our mic)"}.get(e["speaker"], e["speaker"])
            else:
                who = people.speaker_label(e["speaker"]) if labels else e["speaker"]
            line = f"[{e['t']}] {who}: {e['text']}"
            if e.get("english"):
                line += f"  (English: {e['english']})"
            out.append(line)
        return "\n".join(out)

    def take_notes(self, force: bool = False) -> bool:
        """Summarise the not-yet-noted transcript once it is big enough (or at the end)."""
        with self.lock:
            pending = self.log[self.noted_upto:]
            size = sum(len(e["text"]) for e in pending)
            if not pending or (not force and size < NOTE_CHUNK_CHARS):
                return False
            # cap a chunk so one call stays well inside the per-minute token budget
            chunk, total = [], 0
            for e in pending:
                chunk.append(e)
                total += len(e["text"])
                if total >= NOTE_CHUNK_CHARS * 1.6:
                    break
            if self.internal:
                from . import people
                notes = llm.chat(INTERNAL_NOTES_SYS, f"{people.internal_roster()}\n\nTRANSCRIPT CHUNK:\n"
                                 f"{self._fmt(chunk, internal=True)}", model=llm.NOTES_MODEL, max_tokens=1600,
                                 timeout=90, wait_on_limit=90)
            elif _speaker_mode():
                from . import people
                user = f"{people.roster_text(self.client)}\n\nTRANSCRIPT CHUNK:\n{self._fmt(chunk, labels=True)}"
                notes = llm.chat(NOTES_SYS_SPK, user, model=llm.NOTES_MODEL, max_tokens=1700,
                                 timeout=90, wait_on_limit=90)
                notes, found = people.split_people_line(notes)
                notes = people.normalize_tags(notes)
                self.people_found.extend(found)
            else:
                notes = llm.chat(NOTES_SYS, self._fmt(chunk), model=llm.NOTES_MODEL, max_tokens=1500,
                                 timeout=90, wait_on_limit=90)
            self.notes.append(notes)
            self.noted_upto += len(chunk)
            return True

    def generate_mom(self) -> tuple[str, str]:
        self.end = self.end or datetime.now()
        while self.take_notes(force=True):  # flush everything not yet noted
            pass
        dur = int((self.end - self.start).total_seconds() // 60)
        meta = (f"Client: {self.client}\nDate: {self.start.strftime('%d %b %Y')}\n"
                f"Time: {self.start.strftime('%H:%M')}-{self.end.strftime('%H:%M')} ({dur} min)\n"
                f"Meeting brief: {self.brief_text or '(none given)'}\n")
        body = "\n\n---\n\n".join(self.notes) if self.notes else "(no discussion was captured)"
        if self.internal:
            from . import people
            md = llm.chat(INTERNAL_MOM_SYS, f"{meta}{people.internal_roster()}\n\nMEETING NOTES (in order):\n{body}",
                          model=llm.NOTES_MODEL, max_tokens=4000, timeout=120, wait_on_limit=120)
        elif _speaker_mode():
            from . import people
            md = llm.chat(MOM_SYS_SPK, f"{meta}{people.roster_text(self.client)}\n\nMEETING NOTES (in order):\n{body}",
                          model=llm.NOTES_MODEL, max_tokens=4000, timeout=120, wait_on_limit=120)
            md = people.normalize_tags(md)
        else:
            md = llm.chat(MOM_SYS, f"{meta}\nMEETING NOTES (in order):\n{body}", model=llm.NOTES_MODEL,
                          max_tokens=3500, timeout=120, wait_on_limit=120)
        path = MOM_DIR / f"MoM_{_safe(self.client)}_{self.start.strftime('%Y-%m-%d_%H%M')}.md"
        transcript = "\n\n---\n\n## Full transcript\n\n" + self._fmt(self.log, internal=self.internal)
        path.write_text(md + transcript, encoding="utf-8")
        self.mom, self.mom_path = md, str(path)
        return md, str(path)
