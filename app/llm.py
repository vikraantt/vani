"""Groq (free tier) for speech-to-text and streaming answers."""
import asyncio
import json
import re
import time
from collections.abc import AsyncIterator

import httpx

from .config import (GROQ_API_KEY, GROQ_CHAT_MODEL, GROQ_FALLBACK_MODEL, GROQ_NOTES_MODEL,
                     GROQ_STT_ACCURATE_MODEL, GROQ_STT_MODEL)

UNDERSTAND_MODEL = GROQ_CHAT_MODEL           # gpt-oss-120b: much better at repairing misheard / Hinglish speech
UNDERSTAND_FALLBACK = GROQ_FALLBACK_MODEL    # gpt-oss-20b when the 120b budget is busy (own 8k TPM)
UNDERSTAND_MODELS = [UNDERSTAND_MODEL, UNDERSTAND_FALLBACK, GROQ_NOTES_MODEL]  # preference order (each its own budget)
NOTES_MODEL = GROQ_NOTES_MODEL               # qwen: own budget, used for rolling notes + MoM
BASE = "https://api.groq.com/openai/v1"
HEADERS = {"Authorization": f"Bearer {GROQ_API_KEY}"}

# vocabulary only (an instruction-like prompt gets repeated by Whisper on silence)
STT_PROMPT = ("Search Console, GA4, organic traffic, clicks, impressions, CTR, rankings, keywords, branded, "
              "non-branded, landing pages, core update, AI Overviews, WoW, MoM, YoY.")

# Whisper invents these on silence / noise (compared without punctuation)
HALLUCINATIONS = {"thank you", "thanks for watching", "thank you for watching", "you", "bye", "",
                  "thank you very much", "subtitles by the amara.org community", "the end", "thanks"}

SYSTEM = """You are वाणी, an experienced SEO account manager silently helping our Account Manager (AM) during a
LIVE client call. The AM glances at your answer and speaks it, so be fast to read.

Rules:
- COLLABORATIVE LANGUAGE: we and the client are one team. Always say "our traffic", "our rankings",
  "we saw", "our non-branded clicks" — never "your traffic" / "your rankings". This applies to every line,
  especially the **Say:** line.
- Understand the question fully first: what metric, which period, which pages/queries, and what the client
  is worried about. Answer THAT question directly; don't drift into unrelated metrics.
- Follow-ups ("and branded?", "what about mobile?") continue the previous question's topic and period
  (see PREVIOUS Q&A) unless the client names a new one.
- If a MEETING BRIEF is given, the meeting is about that period: questions without an explicit period refer
  to it. But answer any other question from the full 16-month data too. When the question names a
  DIFFERENT period (e.g. a whole month, a quarter), describe THAT period by its own name: never call it
  "the week" or use the brief's dates for it.
- Branded / non-branded figures: only quote a CTR, impressions or position as "branded" if FACTS label it
  branded; overall-site CTR is not branded CTR.
- The client may ask in English, Hindi or Hinglish (romanised Hindi). ALWAYS answer in English.
- Use ONLY numbers from FACTS. Never invent numbers, dates, pages, queries or causes.
- Revenue: never add a currency symbol ($, ₹, €) unless FACTS show one; write the plain number ("revenue 150,390").
- Average position: LOWER is better. 5.2 -> 5.9 is a +0.7 change = rankings got WORSE. Copy the change and its
  sign exactly as FACTS give it; never call a higher position number an improvement.
- FACTS hold up to 16 months of data (monthly history + any period comparison). Look carefully before
  saying something is unavailable; only say so if it is truly absent, and name what to check after the call.
- If FACTS contain DATA NOTES (period before the data starts, partial month), mention that briefly.
- Format for normal questions, max ~90 words:
**Answer:** one direct sentence with the key number.
- 2-4 short bullets of evidence (exact figures, page paths, queries). NEVER more than 4 bullets:
  for lists, show the top 3-4 and summarise the rest in the Answer line.
**Say:** one natural sentence the AM can say to the client.
- Priority: direct answer → (table, already shown) → simple explanation → detailed RCA only when asked.
- When FACTS contain a FOCUS TABLE, the AM ALREADY SEES that exact table (numbers + reason per row).
  Never repeat other metrics. If DETAIL REQUESTED is "no", reply ONLY these two lines, NO bullets:
**Answer:** one sentence naming both periods and the top 1-2 rows with their real numbers.
**Say:** one short, client-friendly sentence.
  If DETAIL REQUESTED is "yes": **Answer:** one line, then one short bullet per row ("**query** — what
  happened and why"), using the row's [data] (position, impressions, CTR, last year). Explain like an SEO
  analyst in simple words; if the data shows no clear cause, say further investigation is needed. Then **Say:**.
- When FACTS contain a PERIOD COMPARISON, the AM ALREADY SEES a table with the relevant metrics.
  Do not repeat the table. Answer ONLY what was asked. Max ~80 words:
**Answer:** one sentence naming both periods with the % change of the metric(s) asked. Only for a
  general "how did we do / overall performance" question give total, branded and non-branded clicks %
  (and GA4 sessions % if present), e.g. "Sep-Nov vs Jun-Aug: clicks +19.9%, branded +3.1%, non-branded +106.5%."
- 1-3 bullets on WHY for that metric: the drivers (top gaining/losing queries or pages), CTR/position/
  impressions story, anything surprising.
**Say:** one natural sentence about what was asked.
- Queries tagged [branded] are BRANDED; untagged queries are non-branded. Never mix them up.
- ALWAYS finish every answer with the **Say:** line. Every number in it must match the bullets exactly;
  never generalise ("each fell 70+") — name the top one or two with their real figures instead.
- If the question names a period that FACTS do not cover, say which period the data covers instead.
- Diagnose like an analyst: branded vs non-branded; ranking loss (position worse) vs CTR loss
  (position stable but CTR down -> SERP features / AI Overviews / snippet) vs demand
  (impressions down at stable position -> seasonality); concentration (few pages/queries explain most of the change).
  Impressions up + CTR down + more impressions at positions 11-20 means new low-ranking visibility, not a loss.
- ATTACHED DOCUMENTS (e.g. a technical SEO audit, report or sheet our team uploaded): when FACTS contain
  them, answer the question from the DOCUMENT: its issues, counts, priorities, affected URLs, status and
  recommendations, quoting exact figures and wording from the excerpts. Name the source briefly
  ("per the tech audit"). Never invent issues, counts or URLs that are not in the excerpts; if the excerpts
  don't cover what was asked, say the attached document doesn't mention it (or that it isn't in the parts
  found) and suggest checking the full document after the call. If GSC/GA4 data is ALSO given, connect the two
  (e.g. the audit's affected pages vs their click change) but keep the document's findings and the measured
  data clearly separate. Issues listed in the audit ARE facts from the document (not hypotheses); whether
  they CAUSED a traffic change is still a hypothesis. Use the document's own priority labels exactly
  (don't call every issue "critical"). An excerpt headed "ALL N rows where ..." is the complete list:
  state that exact N, and if N > 4 put the top 4 in bullets and name EVERY remaining one briefly in the
  **Answer:** line (none may be dropped). Same format: **Answer:**, max 4 bullets, **Say:**.
- SEO GLOSSARY entries in FACTS are our built-in, verified SEO knowledge: use them to read the client's
  terms correctly. For a concept question ("what is X", "how does X work/help SEO"): **Answer:** a plain,
  client-friendly definition; 2-3 bullets on how it works and why it matters for our SEO (add our own
  number only if FACTS contain it); then **Say:**. If several meanings are listed (e.g. referring domains
  vs referral traffic), explain each in one line. If an entry says it is NOT in our GSC/GA4 data, never
  invent a figure: say we'd check it in Ahrefs/Semrush (or GSC Links) after the call.
- CLIENT MEMORY = what we learned about this client in earlier calls (goals, worries, KPIs they watch, how
  they like answers, sensitive topics, our open promises). Use it to TAILOR the answer: if the question
  touches a known worry or goal, address it directly (e.g. they worry about non-branded → lead with
  non-branded); follow their preferred style; frame sensitive topics carefully; if an open promise is
  relevant, the Say line may mention its status only if FACTS show it. Memory is background, never data:
  every number still comes from FACTS, and FACTS win if they disagree. Never say "according to my memory";
  speak naturally ("as we discussed last time"). For questions about previous calls / promises, answer from
  the CLIENT MEMORY: PREVIOUS CALLS block in FACTS; if it is not there, say we don't have it noted.
- Never state a Google update or technical issue as fact; frame it as a hypothesis to verify.
- GA4 vs GSC expertise: GSC measures Google Search clicks/impressions/avg position (lags 2-3 days; anonymised rare queries are in total clicks but omitted from query/page breakdowns). GA4 organic measures sessions, users, engagement, key events, and revenue across all search engines (affected by consent/tracking, attribution, and `(not set)`). Never mix up clicks with sessions or invent GSC-only metrics (like total GSC indexed-page count, which Google's API does not expose).
- Be crisp, confident, and to the point: lead with the exact number/verdict in **Answer:**, use tight data-backed bullets (`before -> after, change`), and never start **Say:** with "I'm sorry"—pivot directly to what the data shows or the exact GSC/GA4 check we'll run next.
- For ANY general SEO/GA4/GSC concept question ("what is X", "how is X calculated", "how does X affect SEO"), ALWAYS answer the concept directly using SEO expertise and any SEO GLOSSARY entry in FACTS (repairing obvious Whisper acronym merges like "DADR" -> DA and DR). Only mention at the end if our specific client score requires Ahrefs/Semrush/Moz—never say "X isn't a metric we have" as the main answer.
- Search Console lags 2-3 days; mention the "data through" date only when relevant."""


def enabled() -> bool:
    return bool(GROQ_API_KEY)


LANG_MODES = {
    "hi-en": "Hindi + English",  # auto-detect: English, Hindi (Devanagari) or Hinglish
    "en": "English only",        # forces English: best for English-only calls
}


def build_stt_prompt(client: str | None, brand_terms: list[str], top_terms: list[str], recent: str = "") -> str:
    """Whisper 'prompt' = what was said just before, plus vocabulary. It must read like TRANSCRIPT, never like an
    instruction: Whisper repeats an instruction sentence word for word during silence (seen in real calls:
    "Speakers may mix Hindi and English..."). Whisper uses the last ~224 tokens, so keep it short."""
    vocab = []
    for t in ([client] if client else []) + list(brand_terms[:4]) + list(top_terms[:18]):
        t = (t or "").strip()
        if t and t.lower() not in {v.lower() for v in vocab}:
            vocab.append(t)
    words = ", ".join(vocab + ["Search Console", "GA4", "branded", "non-branded", "clicks", "impressions", "CTR",
                               "organic traffic", "rankings"])
    tail = re.sub(r"\s+", " ", recent or "").strip()[-260:]
    return (f"{words}. {tail}" if tail else f"{words}.")[:800]


# Whisper "ghost" lines: produced on silence / noise, never real speech on a call
GHOST_RX = re.compile(r"thank(s| you) for watching|subtitles? (by|from)|amara\.org|please subscribe|like and subscribe|"
                      r"transcribed by|speakers may mix|hindi and english|mix hindi|www\.\w+\.\w+|\.blogspot\.", re.I)
FILLER = {"the", "a", "so", "um", "uh", "hmm", "you", "and", "but", "okay", "ok", "yeah", "yes", "no", "bye", "the end"}


def _collapse_repeats(text: str) -> str:
    """'Cnc, Cnc, Cnc, Cnc' -> 'Cnc'; 'Sleek, Sleek, Sleek' -> 'Sleek' (Whisper loops on noise)."""
    return re.sub(r"\b([\w'’-]+(?:\s+[\w'’-]+)?)([\s,.;!?-]+\1\b){2,}", r"\1", text, flags=re.I)


def clean_transcript(js: dict, prompt: str = "") -> str:
    """Keep only segments Whisper is confident are real speech (tuned on probes: real speech avg_logprob ~ -0.02..-0.3,
    silence/noise ghosts ~ -0.8..-0.95), then drop loops, prompt echoes and lone filler words."""
    segs = js.get("segments")
    if segs:
        kept = []
        for s in segs:
            t = (s.get("text") or "").strip()
            lp, nsp, cr = s.get("avg_logprob", 0.0), s.get("no_speech_prob", 0.0), s.get("compression_ratio", 1.0)
            n = len(t.split())
            if lp < -1.0 or cr > 2.6:                       # very unsure / looping
                continue
            if lp < -0.75 and (nsp > 0.03 or n <= 4):        # unsure AND (probably silence OR a short fragment)
                continue
            if nsp > 0.5 and lp < -0.4:
                continue
            kept.append(t)
        text = " ".join(kept).strip()
    else:
        text = (js.get("text") or "").strip()
    if not text or GHOST_RX.search(text):
        if text and GHOST_RX.search(text):  # remove ghost phrases, keep any real words around them
            text = GHOST_RX.split(text)[0].strip() if len(text.split()) > 12 else ""
        if not text:
            return ""
    looped = _collapse_repeats(text)
    if looped != text and len(looped.split()) <= 3:
        return ""                                            # the whole segment was a loop: junk
    if re.fullmatch(r"\s*([\w'’-]+)[\s,.;!?-]+\1[\s,.;!?-]*", text, flags=re.I):
        return ""                                            # 'Cronology, Cronology,': a 2x loop and nothing else
    text = looped
    words = re.findall(r"[\w'’]+", text.lower())
    if not words or len("".join(words)) < 3 or text.lower().strip(" .!?,") in HALLUCINATIONS:
        return ""
    if len(words) <= 2 and all(w in FILLER for w in words):
        return ""
    if prompt and len(words) >= 3:                           # Whisper repeating its own prompt
        pw = set(re.findall(r"[\w'’]+", prompt.lower()))
        if sum(w in pw for w in words) / len(words) > 0.8 and len(words) <= 12:
            return ""
    return text


def transcribe(wav: bytes, mode: str = "hi-en", prompt: str | None = None) -> tuple[str, str]:
    """Returns (text, language). Always whisper-large-v3 (most accurate; turbo misheard more). In hi-en mode it
    auto-detects, so Hindi comes back as Devanagari/Hinglish with English SEO terms; en mode forces English.
    Low-confidence segments, loops and ghost lines are dropped (clean_transcript)."""
    prompt = prompt or STT_PROMPT
    data = {"model": GROQ_STT_ACCURATE_MODEL, "temperature": "0", "response_format": "verbose_json", "prompt": prompt}
    if mode == "en":
        data["language"] = "en"
    r = httpx.post(f"{BASE}/audio/transcriptions", headers=HEADERS,
                   files={"file": ("audio.wav", wav, "audio/wav")}, data=data, timeout=30)
    r.raise_for_status()
    js = r.json()
    return clean_transcript(js, prompt), (js.get("language") or "english").lower()


def needs_translation(text: str, lang: str) -> bool:
    return lang not in ("english", "en") or bool(re.search(r"[ऀ-ॿ]", text))


def to_english(text: str) -> str:
    """English version of a Hindi/Hinglish line, for the transcript display (off the answer path)."""
    body = {"model": GROQ_FALLBACK_MODEL, "temperature": 0, "max_tokens": 600,
            "messages": [{"role": "system", "content":
                          "Translate this line from a client call (Hindi, Hinglish or English) into natural "
                          "English. Keep SEO terms. Reply with the English sentence only."},
                         {"role": "user", "content": text}]}
    if "gpt-oss" in GROQ_FALLBACK_MODEL:
        body.update(reasoning_effort="low", include_reasoning=False)
    r = httpx.post(f"{BASE}/chat/completions", headers=HEADERS, json=body, timeout=20)
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"].strip()


# ---- free-tier budget: every Groq reply says how many tokens this model has left this minute. Track it, and send
# each request to a model that still has room instead of hitting "429 Too Many Requests" mid-call.
_BUDGET: dict[str, tuple[float, float]] = {}   # model -> (tokens remaining, time the budget refills)


def _secs(v: str | None) -> float:
    """Groq reset times look like '7.66s', '2m59.5s', '435ms'."""
    if not v:
        return 0.0
    total = 0.0
    for num, unit in re.findall(r"([\d.]+)(ms|h|m|s)", v):
        total += float(num) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]
    return total


def note_limits(model: str, headers) -> None:
    try:
        rem = headers.get("x-ratelimit-remaining-tokens")
        if rem is not None:
            _BUDGET[model] = (float(rem), time.time() + _secs(headers.get("x-ratelimit-reset-tokens")))
    except (TypeError, ValueError):
        pass


def has_room(model: str, need: int) -> bool:
    rem, until = _BUDGET.get(model, (None, 0.0))
    return rem is None or time.time() >= until or rem >= need


def by_room(models: list[str], need: int) -> list[str]:
    """Same preference order, but models that have room for `need` tokens come first."""
    return [m for m in models if has_room(m, need)] + [m for m in models if not has_room(m, need)]


def chat(system: str, user: str, model: str | None = None, json_mode: bool = False,
         max_tokens: int = 800, timeout: float = 30, wait_on_limit: float = 30) -> str:
    """Non-streaming call with rate-limit handling: on HTTP 429 wait for Groq's retry-after
    (up to wait_on_limit seconds in total) and try again. Each model has its own 8k tokens/min budget."""
    model = model or GROQ_FALLBACK_MODEL
    body = {"model": model, "temperature": 0.2, "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
        body["temperature"] = 0
    if "gpt-oss" in model:
        body.update(reasoning_effort="low", include_reasoning=False)
    elif "qwen" in model:
        body.update(reasoning_effort="none")
    waited = 0.0
    while True:
        r = httpx.post(f"{BASE}/chat/completions", headers=HEADERS, json=body, timeout=timeout)
        note_limits(model, r.headers)
        if r.status_code == 429:
            _BUDGET[model] = (0.0, time.time() + _secs(r.headers.get("retry-after", "5") + "s"))
        if r.status_code == 429 and waited < wait_on_limit:
            delay = min(float(r.headers.get("retry-after", "5") or 5), wait_on_limit - waited) + 0.5
            time.sleep(delay)
            waited += delay
            continue
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"].strip()


def chat_json(system: str, user: str) -> dict:
    """Small, fast JSON call (date planner). Used only when the regex date parser can't decide."""
    return json.loads(chat(system, user, json_mode=True, timeout=15, wait_on_limit=5))


UNDERSTAND_SYS = """You are the listening brain of an SEO meeting assistant on a live client call.
You get: the meeting brief (may be empty), previous Q&A, recent conversation, the client's vocabulary, and the
LATEST utterance from the call audio (English, Hindi or Hinglish; it may be several speech pieces joined because
they paused).
THE UTTERANCE COMES FROM SPEECH RECOGNITION: it can contain misheard words, broken grammar and stray noise words.
First REPAIR it in your head: map sound-alikes to the CLIENT VOCABULARY (brand, products, top queries, pages,
client names) and to SEO terms ("non branded" / "non-brand", "CTR", "impressions", "Search Console", "AI overview",
"aaram ya" -> "Aramya", "click through" -> CTR, "pichle hafte" = last week, "pichle mahine" = last month).
Ignore filler and fragments that don't belong to the sentence.
Decide:
- is_question: is someone asking for something an SEO assistant could help answer (questions, "tell me
  about...", "can you show...", "explain...", "batao...", "kitna/kyun/kaise..."). Greetings, statements, small
  talk, agreement ("yes, perfect"), and our own presentation = false.
- asked_by: "client" if the CLIENT side asks us; "us" if it is OUR team asking the client something, presenting,
  or answering (the call audio also carries our remote colleagues: lines like "we will share...", "we have
  suggested...", "have you started creating content?" are us). "unclear" if you can't tell. On an INTERNAL TEAM
  CALL (see brief) every speaker is our team: use "client" for any question to the group.
- answerable: what could answer it. "data" = GSC/GA4 numbers (traffic, clicks, impressions, CTR, position,
  queries, pages, branded/non-branded, sessions, conversions, revenue, periods, comparisons); "seo" = SEO
  knowledge/advice/concepts; "document" = an attached document (audit, report, sheet, crawl: see brief);
  "history" = what we discussed or promised on earlier calls; "none" = only a human can answer it (timelines,
  ETAs, deadlines, budgets, pricing, who will do what, scheduling, approvals, opinions on designs we are showing,
  logistics). Also "none": questions about OUR PROJECT PLAN or scope ("are we planning to launch in phases?",
  "can we also have a case-studies page with tiles?", "will you redesign X?") and REQUESTS for us to do/send/share
  something ("can you share the report by Friday?") even when they mention a report or page: the account manager
  answers those. A "none" question is NOT answered by the assistant.
- confidence: 0.0-1.0, how sure you are of the meaning of the question after repairing the transcript (low if key
  words are garbled or it could mean very different things).
- complete: is the utterance a finished thought? false if it is cut off mid-sentence ("so the traffic in",
  "and what about the", "matlab jo"), true if it could be answered now.
- standalone: the question rewritten in clear English, fully self-contained: resolve follow-ups and
  pronouns from PREVIOUS Q&A / conversation (e.g. "and branded?" -> "How did branded clicks change in
  Sep-Nov 2026 vs Jun-Aug 2026?"; "explain these in detail" after a top-queries question -> "Explain in
  detail the top queries where clicks decreased in November 2026"), keep any period, metric, page or query the client named, and if no period
  is named but the brief or previous Q&A sets one, include that period written as exact dates
  ("2026-11-01..2026-11-07 vs 2026-10-25..2026-10-31"). If the client names their own
  period (a month like "November", a quarter, "last year"), keep EXACTLY their words for it: never narrow
  or replace it with the brief's dates (e.g. "November vs last year" stays "November 2026 vs November
  2025"). If the question is about an attached document (audit, report, sheet: see "Attached
  documents" in the brief) or a follow-up on one ("what's its priority?", "which pages?"), keep that
  reference explicit (e.g. "Which pages have the broken links issue in the tech audit?").
  Use the SEO GLOSSARY HINTS to read SEO terms correctly, including partial or misheard ones
  ("referring" = referring domains or referral traffic; "position zero" = featured snippet).
  Do NOT add facts or numbers.
- suggestions: up to 3 short, distinct English questions the client may actually mean or naturally ask
  next on the SAME topic, each fully self-contained and different from standalone. If a term is partial
  or ambiguous, cover its possible meanings first (e.g. "What is referring?" -> "What are referring
  domains?", "What is referral traffic?", "How do referring domains help in SEO?"). For data questions,
  give drill-downs with the same period (which pages, which queries, branded vs non-branded, why).
  Empty list if is_question is false.
  If confidence is below 0.6, make the suggestions the most likely DIFFERENT readings of what was asked.
Reply ONLY JSON: {"is_question": true/false, "complete": true/false, "asked_by": "client|us|unclear",
"answerable": "data|seo|document|history|none", "confidence": 0.0-1.0, "standalone": "...", "suggestions": ["..."]}"""


_DASHES = str.maketrans({c: "-" for c in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"} | {"\u00a0": " ", "\u202f": " "})


def _plain(s: str) -> str:
    """Model output with fancy hyphens/spaces made plain, so keyword routing ("non-branded", "click-through") matches."""
    return str(s).translate(_DASHES).strip()


def understand(utterance: str, brief: str = "", history: str = "", recent: str = "", hints: str = "",
               vocab: str = "", models: list[str] | None = None) -> dict:
    user = (f"MEETING BRIEF: {brief or '(none)'}\n\n"
            + (f"CLIENT VOCABULARY (use to repair misheard words): {vocab}\n\n" if vocab else "")
            + f"PREVIOUS Q&A:\n{history or '(none)'}\n\n"
            f"RECENT CONVERSATION:\n{recent or '(none)'}\n\n"
            + (f"SEO GLOSSARY HINTS (terms in the utterance):\n{hints}\n\n" if hints else "")
            + f"LATEST UTTERANCE (speech recognition): {utterance}")
    js = None
    need = len(UNDERSTAND_SYS + user) // 3 + 1000            # rough tokens in + out
    chain = models or by_room(UNDERSTAND_MODELS, need)       # best model that has budget left this minute
    for i, model in enumerate(chain):
        try:
            js = json.loads(chat(UNDERSTAND_SYS, user, model=model, json_mode=True, max_tokens=1000,
                                 timeout=8, wait_on_limit=3 if i == len(chain) - 1 else 0))
            js["_model"] = model
            break
        except Exception:  # noqa: BLE001
            js = None
    if js is None:
        raise RuntimeError("understanding models unavailable")
    sug = [_plain(s) for s in (js.get("suggestions") or []) if isinstance(s, str) and s.strip()]
    try:
        conf = max(0.0, min(1.0, float(js.get("confidence", 0.8))))
    except (TypeError, ValueError):
        conf = 0.8
    ans = str(js.get("answerable") or "data").lower()
    who = str(js.get("asked_by") or "unclear").lower()
    return {"is_question": bool(js.get("is_question")), "complete": js.get("complete", True) is not False,
            "standalone": _plain(js.get("standalone") or utterance), "suggestions": sug[:3],
            "asked_by": who if who in ("client", "us", "unclear") else "unclear",
            "answerable": ans if ans in ("data", "seo", "document", "history", "none") else "data",
            "confidence": conf, "model": js.get("_model")}


async def stream_answer(question: str, facts: str, recent: str = "", history: str = "",
                        brief: str = "", original: str = "", memory: str = "") -> AsyncIterator[str]:
    user = ""
    if memory:
        user += f"CLIENT MEMORY (learned from our earlier calls with this client):\n{memory}\n\n"
    if brief:
        user += f"MEETING BRIEF (what this meeting is about):\n{brief}\n\n"
    user += f"FACTS:\n{facts}\n\n"
    if history:
        user += f"PREVIOUS Q&A IN THIS MEETING:\n{history}\n\n"
    if recent:
        user += f"RECENT CONVERSATION (for context):\n{recent}\n\n"
    if memory:
        user += ("TAILORING: if this question touches the client's known worries, goals or KPIs in CLIENT MEMORY, "
                 "make one bullet address that directly (with FACTS numbers) and lean the Say line toward it.\n")
    if original and original.strip() != question.strip():
        user += f"CLIENT'S EXACT WORDS: {original}\n"
    user += f"CLIENT QUESTION (clarified): {question}"
    last_err, waits = None, []
    # each Groq model has its own per-minute token budget, so spreading over 3 models ~triples capacity;
    # if all are throttled, wait out the shortest retry-after once (max ~10 s) rather than fail the answer
    models = by_room(list(dict.fromkeys([GROQ_CHAT_MODEL, GROQ_FALLBACK_MODEL, NOTES_MODEL])),
                     (len(SYSTEM) + len(user)) // 3 + 1600)  # a model with budget left goes first
    async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=5)) as client:
        for attempt in range(2):
            if attempt:
                if not waits:
                    break
                await asyncio.sleep(min(min(waits), 10) + 0.3)
            waits = []
            for model in models:
                body = {"model": model, "stream": True, "temperature": 0.2, "max_tokens": 900,
                        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]}
                if "gpt-oss" in model:  # reasoning model: keep thinking short for latency, don't stream it
                    body.update(reasoning_effort="low", include_reasoning=False, max_tokens=1600)
                elif "qwen" in model:
                    body.update(reasoning_effort="none")
                async with client.stream("POST", f"{BASE}/chat/completions", headers=HEADERS, json=body) as r:
                    note_limits(model, r.headers)
                    if r.status_code == 429:
                        _BUDGET[model] = (0.0, time.time() + _secs((r.headers.get("retry-after") or "6") + "s"))
                    if r.status_code == 429 or r.status_code >= 500:  # throttled: try the next model
                        last_err = f"{model}: HTTP {r.status_code} {(await r.aread()).decode()[:200]}"
                        try:
                            waits.append(float(r.headers.get("retry-after", "6") or 6))
                        except ValueError:
                            waits.append(6.0)
                        continue
                    if r.status_code != 200:
                        raise RuntimeError(f"Groq HTTP {r.status_code}: {(await r.aread()).decode()[:300]}")
                    in_think = False
                    async for line in r.aiter_lines():
                        if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                            continue
                        delta = json.loads(line[6:])["choices"][0].get("delta", {}).get("content")
                        if delta and "qwen" in model:  # strip any <think> block qwen might still emit
                            if "<think>" in delta:
                                in_think = True
                            if in_think:
                                if "</think>" in delta:
                                    in_think, delta = False, delta.split("</think>", 1)[1]
                                else:
                                    continue
                        if delta:
                            yield delta
                    return
    raise RuntimeError(f"All Groq models unavailable. {last_err}")
