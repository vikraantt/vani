# वाणी - A SEO Call Assistant: build history

This is a record of everything built so far, why each decision was made, and what is still open.
How to *use* the tool is in `README.md`. This file is about *how it was built*.

- **Built:** 9 December 2026.
- **Location:** `C:\Users\hp\seo-call-assistant`
- **Runtime:** Python 3.14 in `.venv`.

---

## 1. The goal

A **free** assistant that Account Managers keep open on MS Teams client calls. It:
1. listens to the client (English / Hindi / Hinglish);
2. spots SEO questions;
3. answers them in **English** within ~1–2 seconds, using the client's own **GA4 + Google Search Console**
   data, worded as a ready-to-say sentence ("we/our");
4. stays **hidden from screen share**;
5. writes the Minutes of Meeting at the end.

### Hard constraints
- **Must cost nothing.** Everything runs on free tiers.
- **Laptop:** i7-6600U with no GPU, so speech-to-text and the LLM can't run locally.
- **Secrets stay in `.env`, `client_secret.json`, `token.json` and `token_drive.json`.** They are never
  printed or shared.

---

## 2. Core architecture (and why)

| Decision | Why |
|---|---|
| **Groq free tier** for Whisper STT (`whisper-large-v3-turbo`) and the LLMs | Free and very fast. Each model has its own 8k tokens/min budget. |
| **Windows WASAPI speaker loopback** (`soundcard` library) to capture Teams audio | A Teams bot needs Azure and admin rights, which aren't free. Loopback works with any call app. |
| **Pre-fetch GA4/GSC into `data/<client>.json` before calls** | Google APIs are slow (20–60 s). **No Google API calls run during the live call.** That's the key latency rule. |
| **Pre-computed fact sections in memory, a keyword router, streamed answers and an answer cache** | Lookup takes under 5 ms, and the first words appear in about 1 s. |
| **Deterministic tables; the LLM only narrates** | The LLM misranked and miscounted numbers, so Python computes every number. |
| **FastAPI + WebSocket** server and an HTML UI | Simple, local and live. |
| **pywebview sidebar** with `WDA_EXCLUDEFROMCAPTURE` | Always on top and invisible to Teams screen share and recordings. |

### LLM models (current)
- **Answers:** `openai/gpt-oss-120b`, falling back to `gpt-oss-20b`, then `qwen/qwen3.8-27b`.
- **"Understand" step** (joining split questions, follow-ups, suggestions): `gpt-oss-20b`.
- **Rolling notes, MoM and document summaries:** qwen (`NOTES_MODEL`).
- Llama 3.3 70B was used at first and later retired.

---

## 3. Versions, in the order they were built

### v1: live loop
- Audio capture (`app/audio.py`): speaker loopback plus an optional mic, with pause-based segmentation.
- Whisper transcription, question detection and streamed answers (`app/llm.py`, `app/server.py`).
- Google OAuth and pre-fetch (`app/google_data.py`), and a CLI (`app/cli.py`: `auth`, `list`,
  `prefetch --all`, `facts`, `ask`).
- Synthetic demo client for testing without Google (`app/demo.py`).
- `clients.yaml` holds the client list (GA4 property, GSC site, brand terms).
- **Name chosen by the user:** "वाणी" (Devanagari), shown top-left.
- **Languages:** Whisper auto-detects Hindi/English. The answer LLM reads Hindi directly, so no
  translation step slows the critical path.

### v2: the "brain"
- **16 months of data:**
  - daily branded vs non-branded clicks (GSC regex filter);
  - device split by day;
  - monthly query and page tables;
  - GA4 landing-page tables.
- `app/periods.py` parses any period phrase. The user's convention: "last quarter" means the last 3
  complete months vs the 3 before.
- `app/insights.py`:
  - pre-computes WoW / MoM / YoY, movers, rankings (best/worst month), CTR and branded split;
  - routes each question to the right fact section.
- Exact metric tables are rendered in code. Rankings are pre-computed because the LLM got them wrong.

### v3: meetings
- **Meeting brief box.** The AM describes the meeting (e.g. "Week 71 vs previous week").
  - Vani pulls that exact range from GSC/GA4 and writes prep notes: a 30-second story, likely questions
    and watch-outs.
  - The brief is saved per client in `data/briefs`. It never stops Vani from answering other questions.
- **Auto MoM on "Stop listening".** Rolling notes during the call; the result is saved in
  `data/mom/*.md` with Copy and Regenerate buttons.
- **Pause joining.** When the client pauses mid-question, the parts are joined into one question.
- **Follow-ups** ("and branded?", "aur keywords?") are resolved by the understand step.
- **Wording:** always collaborative "we/our".

### v4: answer style (the user's rule)
- **Order:** direct answer → relevant table → simple explanation → detailed RCA **only when asked**.
- **Never dump every metric** for a specific question.
- `app/focus.py` builds the top-N query/page tables plus a **reason per row** in code. Reasons come from
  position, impressions, CTR and the same period last year.
- "Explain these in detail" gives a short analysis of each row.
- **UI:**
  - only the current answer is visible; older ones sit behind **🕘 Previous asked questions**;
  - theme: light green + light maroon (the user's choice).

### v5: Documents (Meeting info → 📎 Documents)
- **Inputs:** upload PDF / .docx / .xlsx / .csv / .txt (or drag-drop), or paste a Google Doc / Sheet /
  Slides / Drive link or any web page.
- **Processing** (`app/docs.py`): extract once, split into ~900-character chunks, write a qwen summary
  ("What वाणी understood"), and store per client in `data/docs/<client>.json`.
- **Live search is local only:**
  - BM25 with SEO synonyms;
  - exact sheet-row filters on column values (Priority / Status / Issue…) with a numbered
    "COMPLETE LIST: ALL N rows" header, so nothing is dropped or miscounted;
  - "main issues" maps to the top priority levels;
  - lookup of any URL path mentioned in the question;
  - small documents are included in full.
- **Private Google files** use a separate read-only Drive sign-in (`token_drive.json`).
- **Routing:** pure GSC/GA4 questions never go to documents. Mixed questions combine both.
- **Fixes made while testing:**
  - a "2026" in a document's name triggered doc routing;
  - the summary invented a priority the document didn't state;
  - the LLM dropped the 5th row of a list.

### v6: SEO glossary and question suggestions (the user's spec)
- **Glossary:** ~232 SEO terms in `app/glossary_data.py`, with a definition, how it works and why it
  matters for each.
  - **Kinds:** `c` concept, `m` metric in our data, `x` third-party metric (not in GSC/GA4), `-` issue.
  - **Permanent:** it ships with the code. Custom terms go in `data/glossary_custom.json`.
- `app/glossary.py`:
  - **Term matching:** exact phrases, word families, IDF weights and weak words.
  - **Concept context:** concept questions are answered from the glossary in about 1 s.
  - For backlinks, DA and similar third-party metrics, it says they aren't in our data instead of
    inventing numbers.
- **Detected-question cards:** every client question shows **up to 3 suggestions** (e.g. "What is
  referring?" offers referring domains, referral traffic, and how referring domains help SEO).
  - **Auto-answer ON:** a 2-second pick window. Click (or press 1/2/3) to answer a suggestion. Otherwise
    the original question is answered.
  - **Auto-answer OFF:** show only. The AM clicks (0 = original, 1–3 = a suggestion) to answer.
- **Type-ahead:** up to 3 suggestions while typing, local only (10–70 ms), with no LLM call.
- **Testing:** `/api/simulate` injects a client utterance without a real call.

### v7: 🕷 Tech Crawl, and the rename
- **The button** sits next to Refresh data and runs **only when clicked**. Click again to stop.
- **The user's rule:** never crawl on their behalf.
- **Crawler** (`app/crawler.py`):
  - **Fetching:** httpx with 6 parallel requests; retries on 429 and 503.
  - **robots.txt:** checked as Googlebot.
  - **Sitemaps:** sitemap indexes and .gz files are followed.
  - **Pages:** up to 1,500 (`crawl_max_pages` in `clients.yaml` overrides this), starting from the
    homepage, the top GSC pages and the sitemap URLs. Parameter URLs are counted but not crawled.
  - **Data per page:** status, redirect chain, title, meta description, robots, canonical, H1/H2, word
    count, links and depth, images without alt, JSON-LD types, hreflang, Open Graph and mixed content.
  - **Index check:** Search Console URL Inspection on up to 120 key pages.
  - **Issue list:** 404s, redirect chains, noindex, duplicate or missing titles and descriptions,
    canonical problems, thin content, possible orphan pages, sitemap errors, missing Product schema,
    pages not indexed, and more.
  - **Output:** a "Tech Crawl" document in DocStore (summary + Issues sheet + Pages sheet) plus
    `data/crawl/<client>_pages.csv` and `_issues.csv`.
- **Bugs found in the one test crawl, and fixed:**
  - redirecting URL variants were flagged as duplicates and "not indexed" (now only real 200 pages are
    parsed and inspected);
  - the robots.txt advice suggested unblocking cart/checkout (a note now says that blocking them is
    normal).
  - The test results were deleted afterwards.
- **Rename:** "वाणी - **A** SEO Call Assistant" (capital A) in the UI, title, launchers and README.

### v8 (10 Dec 2026): data fixes and client memory
- **Non-branded position:** branded/non-branded average position (impression-weighted), CTR and
  impressions are now pre-fetched and shown, so "average position of non-branded queries" works.
  - **Cause:** the pre-fetch got the position from GSC but discarded it.
  - Older snapshots refresh themselves the first time each client is selected.
- **🧠 Client memory** (`app/memory.py`), from the user's request that the tool should understand how the
  client thinks from future calls:
  - **What it learns:** after each MoM, the notes model updates a per-client profile (goals, worries,
    KPIs, answer style, sensitive topics, business context, our open promises, mood) plus a summary of each
    meeting.
  - **How it's used:** in every answer (tailoring), for "last call / promises" questions, and in the
    meeting brief prep.
  - **Controls:** the AM can edit it or make Vani forget it in Meeting info.
  - It skips calls where the client barely spoke.
- **Fixes found while testing:**
  - "overall performance in November" was routed to the Tech Crawl document (the data-word list lacked
    performance and month words);
  - the LLM got the position sign wrong ("-0.6" for a worse ranking);
  - the LLM added a "$" to revenue.
- **Tested:** with a synthetic MoM on Kilig. The test memory was cleared afterwards.
- **Agreed brand regexes** (the user's request, from the Project_Brand_Regex sheet):
  - `brand_regex` was added for 15 clients in `clients.yaml` and is used verbatim for the GSC split and
    query tagging; the old fuzzy misspelling match is off for them.
  - All clients were re-pulled, and Google accepted every regex.
  - Just Herbs, Kilig, Organica and Jo Mercer aren't in the sheet, so they keep `brand_terms`.
  - TennisShop UAE's "secondary branded" (product brands) row is not applied.
- **O+ brand theme:** the UI colours now follow opositive.io (Kadence palette).
  - Red `#CC1F2B`: the site's accessible shade of the logo red `#ED2939`.
  - Ink `#1A202C`, muted `#6B7280`, lines `#E2E8F0`, backgrounds `#F7FAFC`/`#EDF2F7`, pale pink `#FFF3F3`.
  - The O+ logo (`app/static/opositive-logo.png`) is pinned top-right of the header.
- **The language picker shows only the 🗣 emoji.**
  - A transparent native select sits on top of the emoji, so the dropdown and tooltip still give the full names.
- **🗂 Previous Meeting Notes:** new module `app/notes_archive.py`, with `GET /api/notes` and `GET /api/notes/{id}`.
  - Each MoM gets a 5-part short summary: discussion, decisions, client feedback, pending tasks, next steps.
  - The summary is written by the notes model. If it fails, the matching MoM sections are copied instead.
  - Summaries are filed as `data/meeting_notes/<YYYY-MM Month YYYY>/<Client> - <d Mon YYYY> (HH.MM).md`.
  - The summary is written automatically after each call. Older MoMs get one when first opened, and a
    summary is rewritten if its MoM is newer.
  - In the UI the path goes months → meetings → summary, with breadcrumbs, a client filter, Copy and Full MoM.
- **Speaker-aware notes, Phase 1 (TRIAL; the user may ask to remove it):** new module `app/people.py`.
  - **Attendee storage:**
    - Our team is stored once in `data/people/_our_team.json`, with "me" being the mic owner.
    - Client people are stored per client in `data/people/<client>.json`.
  - **Endpoints:** `/api/people/team|client|accept|dismiss|past`.
  - **How speakers are labelled:**
    - The mic is labelled with the user's name.
    - Call audio is labelled "client side + any remote colleagues".
    - The notes model gets the attendee list and tags each bullet. Its `PEOPLE:` line feeds the name suggestions.
  - **New prompts:** `NOTES_SYS_SPK` and `MOM_SYS_SPK`, with sections High priority, Client input, Client decisions,
    Internal discussion, Q&A with "Asked by", Action items with Side, and Next steps.
  - **Tag clean-up:** `people.normalize_tags` puts every tag into one style.
  - **Other changes:**
    - Previous Meeting Notes uses a 6-section priority summary for these MoMs.
    - The memory learner uses only Client-tagged points.
  - **Tested** by replaying the Organica 10 Dec transcript. It found Ayush, Blanka, Dori, Akhil and Sveen as
    client people, and the summary came out at 6 sections in 4 s.
  - **Rollback:**
    - Quick: put `SPEAKER_NOTES=0` in `.env`.
    - Full: restore the pre-change files from `C:\Users\hp\seo-call-assistant-backups\before_speaker_notes_2026-12-10\`
      and delete `app/people.py` and `data/people/`.
- **⧉ Mini Vani:** a second pywebview window (`/mini` → `app/static/mini.html`, `Api.open_mini` in overlay.py).
  - **Defaults chosen by the user ("go with your recommendations"):**
    - the main window hides while Mini is open;
    - Mini jumps to an auto-answer;
    - quick questions show when there's no live call;
    - there's no typing box.
  - **How it works:**
    - It uses the same WebSocket events and `/api/pick` / `/api/ask`, so the AI engine is unchanged.
    - New: `GET /api/mini`, which returns the recent detected questions.
    - It gets the same display affinity as the sidebar (hidden from screen share).
    - Its position is saved in `data/mini_window.json`.
    - Closing Mini shows the main window again.
  - **Icon:** ⧉, because 🪟 isn't in Windows 10's emoji font.
- **🏢 Internal Call (11 Dec 2026):** `INTERNAL_CLIENT` in config.py, the first entry in the client list.
  - **Answers:** `named_client()` finds the client named in a question (longest name or brand-term match).
    `client_facts()` builds that client's Facts once and keeps up to 6 in memory. `S.ictx` keeps follow-ups on
    the same client, and `brief_text()` tells the understand model to keep the client's name in the
    standalone question. No client named → "GENERAL" facts (best-practice answer, no numbers).
  - **Notes:** `INTERNAL_NOTES_SYS` / `INTERNAL_MOM_SYS` in meeting.py, and `SECTIONS_INT` / `SUMMARY_SYS_INT`
    in notes_archive.py. Speaker tags, attendee suggestions and client-memory learning are off for internal calls.
  - **UI:** `body.internal` hides Refresh, Tech Crawl, prep, Attendees and Client memory. It shows client-named
    example questions, and transcript "Client" is labelled "Colleagues".
  - **Tested:** Aramya non-branded → "and branded?" follow-up resolved to Aramya Nov vs Oct; Novo NZ page
    losers table; a fake internal transcript gave a correct MoM and note. Test MoMs were deleted afterwards.
- **UI/UX rebuild (11 Dec 2026):** the user found the UI cluttered. The rebuild changed only CSS and markup; every element ID
  and all JS behaviour are unchanged. Backup of the old UI: `seo-call-assistant-backups\before_ui_rebuild_2026-12-11\`.
  - **Brand:** Vani logo (stacked VA/NI, white on black) as favicon and window icon; black top bar, maroon
    accent `#8a1219`. The O+ logo stays top-right on a white pill.
  - **Header groups, in order:** client + ↻ Refresh + 🕷 Tech Crawl → data-status dots → a big round
    Start listening button, with the level meter shown only while live, and ⧉ Mini → Auto-answer switch, Our mic,
    language → (sidebar) Always on top / Hide from screen share.
  - **Meeting bar:** pill tabs (📝 Meeting info, 🗂 Past notes, 📄 MoM). Panels are white cards.
  - **Answer card:** `md()` tags the `**Answer:**` line as `p.ans` (larger) and `**Say:**` as `p.say` (a highlighted
    "🗣 Say" callout), in both windows. Tables have rounded borders; timing chips are muted.
  - **Other:** an empty-state "Ready for the call" with 3 steps; the 💡 examples button sits in the ask bar; the MoM
    and Notes dialogs have dark title bars; Mini Vani uses the same theme.
- **Client-settings answers (11 Dec 2026):** "what regex do we use for Under Armour" used to fail because the answer
  model only received GSC/GA4 facts, never clients.yaml.
  - `is_config_question()` / `config_answer()` in server.py now answer questions about the regex, brand terms, branded
    rule or GSC/GA4 property. The reply is the exact value from clients.yaml (the Project Brand Regex sheet), with no AI
    and an instant response.
  - Which client: the one named in the question, else the selected client. If the question says "all/every client",
    or no client is selected, the reply lists every client.
  - Data questions ("branded clicks last month", "top branded keywords") are not matched and still go to the data.
- **IQ upgrade (11 Dec 2026):** the user said the tool "takes random words" and asked for better question detection
  and answering, all on free tools. Backup of the old code: `seo-call-assistant-backups\before_iq_upgrade_2026-12-11\`.
  - **Cleaner hearing (llm.py):**
    - Whisper always uses whisper-large-v3.
    - The prompt is now vocabulary only, built by `build_stt_prompt()`: client name, brand terms, top queries,
      page slugs, and the last few lines said. Instruction sentences were removed because Whisper read them back
      as speech.
    - `clean_transcript()` drops segments with low confidence (avg_logprob / no_speech_prob / compression_ratio,
      tuned on probes), ghost phrases ("Thank you for watching", amara.org), loops ("Cnc, Cnc, Cnc", "X, X"),
      lone filler words and prompt echoes.
  - **Echo removal (server.py):** `drop_echo()` removes the mic copy of the client's voice when it arrives within 8 s
    of the call-audio copy.
  - **Smarter understanding:**
    - The understand step moved to gpt-oss-120b, with 20b and qwen as fallbacks, and now receives the client
      vocabulary (`client_vocab()`), so misheard brand and query words are repaired.
    - It returns `asked_by` (client/us), `answerable` (data/seo/document/history/none) and `confidence`.
    - Not answered: questions from our own side (except on Internal Calls, where everyone is "us"), and "none"
      questions (timelines, ETAs, budget, project plan or scope, "please share…").
    - Below 0.6 confidence the card shows "Not sure I heard it right" and is not auto-answered.
    - Fancy Unicode hyphens are made plain (`_plain`) so keyword routing still matches.
  - **Rate limits:** `note_limits()` reads Groq's remaining-token headers and `by_room()` puts a model with budget
    left first, for both understanding and answers.
  - **Measured** with `tests/eval_understand.py` (26 real or garbled call lines, `tests/understand_cases.json`;
    use `--pause 6` to stay under limits and `--old <backup>` to compare):
    - Old brain: 20/26 (77%).
    - New brain: 26/26 (100%), with about 1 run in 2 missing the bare fragment "In the last quarter, branded,
      non-branded".
    - Average time 1.2s old vs 1.5s new.
    - Junk filter: 9/10 junk lines dropped, 6/6 real lines kept.
- **Phase 2 ideas, not built:**
  - Microsoft Graph: calendar attendees, and the Teams transcript with exact speaker names. This needs IT admin
    consent and only works for meetings we host.
  - Or the Fireflies API: the user's Fireflies account exists but is unused, and no calendar is connected.

---

## 4. File map

| File | Purpose |
|---|---|
| `app/server.py` | FastAPI + WebSocket live loop: answer routing, cache, suggestions/pick flow, docs and crawl endpoints |
| `app/llm.py` | Groq Whisper, streamed answers, SYSTEM prompt, the understand step (standalone question + suggestions) |
| `app/audio.py` | Speaker loopback + mic capture, pause segmentation |
| `app/google_data.py` | OAuth, GA4/GSC pre-fetch |
| `app/insights.py` | Pre-computed fact sheets and question router |
| `app/periods.py` | Period phrase parser |
| `app/focus.py` | Deterministic top-N tables with per-row reasons |
| `app/meeting.py` | Meeting brief, rolling notes, MoM |
| `app/memory.py` | Client memory learned from every call |
| `app/docs.py` | Document reading, chunking, summaries, DocStore search |
| `app/glossary_data.py`, `app/glossary.py` | SEO glossary, term matching, suggestions, type-ahead |
| `app/crawler.py` | Tech Crawl |
| `app/overlay.py` | pywebview sidebar hidden from screen capture |
| `app/static/index.html` | The on-call UI |
| `app/demo.py` | Synthetic demo client |
| `app/cli.py`, `app/config.py` | CLI commands and settings |
| `clients.yaml` | Client list (GA4 property, GSC site, brand terms, optional `site_url`, `crawl_max_pages`) |
| `Start Vani Sidebar.bat` | Launcher for calls |
| `Start SEO Assistant.bat`, `run.ps1` | Browser-mode launchers |
| `data/` | Pre-fetched snapshots, briefs, docs, MoMs, crawl CSVs |

---

## 5. Still open / next steps
- **Test on a real Teams call** end to end (loopback audio → detection → suggestions → answers → MoM).
- **Publish the Google OAuth consent screen.** In Testing mode, the login expires every 7 days and
  `app.cli auth` has to be run again.
- **Jo Mercer:** GSC returns 403. Google access needs to be granted for that property.
- **Optional:** add Aramya's brand misspellings to `brand_terms` in `clients.yaml`.
- **Optional:** the README's "Free-tier limits" section still mentions Llama 3.3; the current models are
  gpt-oss-120b, gpt-oss-20b and qwen.
