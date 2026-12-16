# वाणी - A SEO Call Assistant (GA4 + Search Console, live on Teams calls)

**On calls, double-click `Start Vani Sidebar`.** It opens a sidebar on the right edge of the screen that
stays above Teams and is **invisible to Teams screen share and recordings** (Windows "exclude from capture").
Clients can speak **English, Hindi or Hinglish**; answers are always in English. The language selector
(🗣) switches between "Hindi + English" (auto-detect) and "English only".
Note: because the sidebar is excluded from capture, your own screenshots won't show it either.

Listens to the client on a Teams / Meet / Zoom call, spots SEO questions, and shows a
data-backed answer with a ready-to-say sentence within ~1-2 seconds. Free stack.

```
BEFORE the call (slow, ~20-60 s)            DURING the call (fast, ~1-2 s)
Google APIs ──► data/<client>.json          Speakers (Teams audio) ─► Whisper (Groq)
                    │                                                     │
                    ▼                                          question detected?
          pre-computed fact sheets  ◄── lookup (<5 ms) ◄──────────────────┘
          (WoW / MoM / YoY, movers,                   │
           rankings, CTR, branded)                    ▼
                                      Llama 3.3 70B (Groq), streamed ─► screen
```

Google APIs are never called while the call is live. That's what keeps answers fast.

## One-time setup

### 1. Groq key (free): speech-to-text and AI answers
1. Sign up at https://console.groq.com and create an API key.
2. Open `.env` in this folder and set `GROQ_API_KEY=...`

### 2. Google access (free): GA4 and Search Console
1. Go to https://console.cloud.google.com and create a project (e.g. "seo-call-assistant").
2. **APIs & Services → Library** and enable:
   - Google Search Console API
   - Google Analytics Data API
   - Google Analytics Admin API (optional, used by `list` to show property IDs)
3. **APIs & Services → OAuth consent screen**: choose *External*, fill in the app name, and add
   your own Google account under **Test users**.
4. **APIs & Services → Credentials → Create credentials → OAuth client ID → Desktop app**.
   Download the JSON and save it in this folder as `client_secret.json`.
5. Log in once (a browser window opens). Use the Google account that has access to your clients' GA4 and GSC:
   ```powershell
   .\.venv\Scripts\python.exe -m app.cli auth
   .\.venv\Scripts\python.exe -m app.cli list
   ```
   > While the app is in "Testing" mode, Google expires the login after 7 days; run `auth` again when that happens.

### 3. Add clients
Edit `clients.yaml` using the IDs from `list`.
- **Branded split:** set `brand_regex` to the agreed regex from the **Project_Brand_Regex** sheet. It's used
  exactly as written for the branded/non-branded split and for tagging queries. Use single quotes in YAML,
  e.g. `brand_regex: 'rangita|rangitha'`. When the regex changes, that client's data re-downloads itself
  the next time you select it.
- **Fallback:** clients without a regex use `brand_terms`.

Then pull data:
```powershell
.\.venv\Scripts\python.exe -m app.cli prefetch --all
```

## Using it on a call
```powershell
.\run.ps1
```
1. Pick the client and check that the badge says data was fetched today (press **Refresh data** if not).
2. Join the Teams call and press **Start listening**. The client's voice is captured from your speakers.
   - **Wear headphones** so your mic doesn't pick up the client's voice a second time.
   - Tick **Also my mic** if you also want your own words in the transcript.
3. Detected questions are answered automatically. Click any transcript line to answer it, or type a question.
4. Each answer shows timings: speech→text, data lookup, time to first words.

### 🏢 Internal Call (our own team calls)
Pick **🏢 Internal Call (our team)**, the first entry in the client list, for calls with no client on them.
- **Answers:** name a client in the question ("Which Novo NZ pages lost clicks last month?") and Vani answers
  from that client's saved GA4 + GSC data; the answer is marked *[Novo NZ data]*. A follow-up without a name
  ("and branded?") stays on the same client. Questions that name no client get general SEO answers, and
  glossary and attached documents work as usual.
- **Notes and MoM:** written for the team (no client side). The sections are *Discussion by client / topic*,
  *Decisions*, *Blockers & risks*, and *Action items* with an Owner and a Client / project column. The call is
  filed in 🗂 Previous Meeting Notes as **Internal Call – <date>**.
- **Hidden in this mode:** Refresh data, Tech Crawl, meeting prep, Attendees and Client memory. Client memory
  isn't updated from internal calls.
- **Transcript:** call audio is labelled **Colleagues**.
- A client with no saved data yet: select it once and press **Refresh data**.

### Before the meeting: Meeting brief
Click **Meeting brief** and describe the meeting, e.g. *"In this meeting, we will discuss Week 71
(1–7 November 2026) vs. the previous week."* and press **Prepare for meeting** (about 10–15 s). Vani pulls the
exact pages, queries and landing pages for that range and writes prep notes: a 30-second story, likely
client questions with answers, and watch-outs. Questions without a period then refer to the brief's dates.
Any other question still uses the full 16-month data. The brief is saved per client until you click **Clear brief**.
Prepare a few minutes before the call: preparation uses part of Groq's per-minute token budget.

### Documents: tech audit, reports, sheets
In **Meeting info → 📎 Documents**, upload a file (PDF, Word .docx, Excel .xlsx, CSV, TXT; or drag it onto
the box) or paste a link (Google Doc / Sheet / Slides / Drive, or any web page) and press **Add link**.
Vani reads it once (2-3 s), writes a short summary (**What वाणी understood**) and keeps it for that client
until you remove it (✕). Questions about it are answered from the document. For example:
- "What are the main issues in the tech audit?"
- "Which pages have broken links?" (follow-up: "what's its priority?")
- "Which issues are still open?"
- "tech audit mein page speed ke baare mein kya likha hai?"

For a sheet, naming a column value ("critical and high priority", "open", "Indexing") returns **every**
matching row. Mixed questions ("did the noindex issue affect product clicks in November?") combine the
document with GSC/GA4 data. If the document doesn't cover something, the answer says so instead of
guessing. If the meeting brief is prepared after the documents are added, the prep notes cover them too.
- Google links shared as "Anyone with the link" are read directly. A **private** Google file opens a
  one-time Google sign-in (read-only Drive access, saved in `token_drive.json`). If it says the Drive API
  is disabled, enable "Google Drive API" in the same Google Cloud project as your GA4/GSC access.
- Old formats (.xls, .doc, .ppt) and scanned-image PDFs can't be read; save them as .xlsx/.docx/text PDF.

### 🧠 Client memory: Vani learns how each client thinks
After every call (**Stop listening** → MoM), Vani reads the MoM and updates that client's memory:
- **Goals & priorities:** what they push for (e.g. "more sales from Google, not just traffic").
- **Worries & concerns:** marked *(recurring)* when they come up again on a later call.
- **KPIs they watch:** the metrics they always ask about.
- **How they like answers:** e.g. short, one clear number.
- **Sensitive topics.**
- **Business context:** launches, sales, migrations.
- **Our open promises:** with due dates.
- **Relationship & mood.**

Each call also gets a short summary plus the client's questions. On the **next** calls:
- **Every answer is tailored:** if the question touches a known worry or KPI, the answer addresses it, e.g.
  "overall performance" leads with revenue for a client who cares about revenue. Numbers still come only
  from GSC/GA4.
- **Questions about past calls are answered from memory:** "what did we discuss last time?", "what did we
  promise?", "pichli meeting mein kya baat hui thi?"
- **Meeting brief prep notes** add a *From previous calls* section: promises to report on, their known
  worries, and style tips.

See and correct it in **Meeting info → 🧠 Client memory**:
- **✏ Edit / add notes:** correct it or add your own notes (e.g. "CEO joins monthly calls; wants revenue first").
- **Forget:** clears everything learned about that client.

Saved in `data\memory\<client>.json`. It only learns from calls where the client actually spoke, and it
never stores numbers that go stale. Nothing is "trained": the AI model stays the same, it just reads this
memory each time.

### 🕷 Tech Crawl (button next to Refresh data)
Runs **only when you click it**, for example before a call or once a week. Click it again to stop early;
pages crawled so far are kept. Vani then:
- **Reads robots.txt and all XML sitemaps:** sitemap indexes and .gz files.
- **Crawls the site:** from the homepage, the sitemaps and our top Search Console pages, up to **1,500
  pages**. To change the limit, add `crawl_max_pages: 3000` under the client in `clients.yaml`.
  Parameter URLs (`?color=…`) are counted, not crawled.
- **Records for each page:** status code and redirect chain, title, meta description, meta robots /
  X-Robots-Tag, canonical, H1/H2, word count, internal links and depth, images without alt, structured
  data types, hreflang, mixed content and response time.
- **Checks key pages in Google's index:** up to 120 of them, with Search Console URL Inspection.
- **Lists the issues:** 404s, redirect chains, noindex, duplicate or missing titles and descriptions,
  canonical problems, thin content, possible orphan pages, sitemap errors, missing Product schema, pages
  Google hasn't indexed, and more.

The result appears in **Meeting info → Documents** as "Tech Crawl — site (date)". A new crawl replaces
the old one. Questions such as "what issues did the crawl find?", "which pages are missing meta
descriptions?", "is robots.txt blocking anything important?", "how many URLs are in our sitemap?",
"are our key pages indexed?" or "what's the title of /collections/x?" are answered from it.
- **Time:** about 2 minutes for 1,500 pages, plus 3–4 minutes for the Google index check, so about
  6 minutes in total. The badge shows when the site was last crawled and turns amber after 7 days.
- **Full lists:** `data\crawl\<client>_pages.csv` and `_issues.csv`, for Excel.
- **Limit:** links and text that only appear after JavaScript runs aren't seen. That's why orphan pages are
  reported as "possible".
- **Override the site address:** add `site_url: "https://www.example.com/"` under the client.

### Detected questions, suggestions and Auto-answer
When the client asks something, a card shows **their question** plus up to **3 suggested questions**.
Example: "What is referring?" offers *What are referring domains?*, *What is referral traffic?* and
*How do referring domains help in SEO?*.
- **Auto-answer ON** (green switch): a countdown bar runs for 2 s. Click a suggestion (or press **1/2/3**)
  to answer that instead. Otherwise the client's original question is answered automatically.
- **Auto-answer OFF:** Vani only listens. It shows the question and suggestions and answers nothing
  until you click one (or press **0** for the original, **1-3** for a suggestion).
- **Typing:** up to 3 matching questions appear above the box as you type. Click one, or use ↑/↓ + Enter.
  Tab copies the highlighted one into the box to edit it. Typed questions are always answered: you asked.

### SEO glossary (built-in knowledge)
Vani knows ~230 SEO terms: definitions, how each works, and why it matters for SEO. The list covers
crawling/indexing, status codes, Core Web Vitals, schema, links, local SEO, GA4 metrics, AI search and
more. It uses them to understand partial or misheard terms ("referring", "position zero", "canonical kya
hota hai"). It answers concept questions directly. For third-party metrics (backlinks, referring domains,
DA), it says those aren't in our GSC/GA4 data instead of inventing numbers. The knowledge is permanent (it
ships with the tool). To add or override terms, create `data\glossary_custom.json`:
```json
[{"term": "Crawl trap", "aliases": "spider trap|infinite urls", "kind": "-",
  "definition": "...", "how": "...", "seo": "...", "related": "crawl budget|faceted navigation"}]
```
`kind`: `c` concept, `m` metric in our data, `x` metric from other tools, `-` issue. Restart the sidebar
after editing.

### During the meeting
- If the client pauses mid-question, Vani waits (the "waiting for the rest…" indicator) and joins the parts.
- Follow-ups such as "and branded?" or "aur keywords?" are understood from the earlier Q&A (shown as "understood as").
- Answers use "we/our" wording, ready for you to say.
- Specific questions get a focused table, not every metric. "Top queries where clicks decreased in
  November" shows the top 5 queries, both months' clicks, the change, % change, average positions, and a
  **reason per row** worked out from the real position, impressions, CTR and same-period-last-year data. Ask
  "explain these in detail" to get a short analysis of each row.
- Only the current answer is on screen. Earlier answers and the live transcript are behind
  **🕘 Previous asked questions**.

### After the meeting: MoM
Press **Stop listening**. The Minutes of Meeting are written automatically in a few seconds and open in a window
(Copy / Regenerate). They cover the summary, discussion, client questions with our answers, data shared,
observations, decisions, feedback, action items (owner/due) and next steps, followed by the full transcript.
Files are saved in `data\mom\`. The **📄 MoM** button reopens the latest one.

**⧉ Mini Vani** (top bar) opens a small always-on-top window (340×460) with only the client's detected
questions, their 3 suggestions, quick questions, and the answers.
- **Picking:** tap a question or press 0–3 to pick one. "← Questions" (or Esc) goes back.
- **Auto-answers:** Mini jumps to the answer when auto-answer fires. If a new client question arrives while
  you're reading an answer, a red banner offers it.
- **The main window** hides while Mini is open. **⤢ Full** or **✕** closes Mini and brings the main window back
  unchanged.
- **Screen share:** Mini follows the "Hide from screen share" setting.
- **Position:** it remembers where you left it.
- **Listening:** Start/Stop listening stays in the main window.

**🗂 Previous Meeting Notes** (next to Meeting info) keeps a record of every past client meeting, sorted by month.
Click through: Previous Meeting Notes → December 2026 → Organica – 10 Dec. Each meeting shows a short
summary in five parts:
- key discussion points
- decisions made
- client feedback and inputs
- pending tasks and action items
- next steps and follow-ups

From a meeting you can **Copy** the summary or open the **Full MoM**, and you can filter the list by client.

The summary is written automatically after each call. Older MoMs get one the first time you open them, which
takes about 3 s. If a MoM is regenerated, its summary is rewritten the next time you open it.

**👥 Attendees and who said what (trial feature).** In Meeting info you can list who is on the call.
- **Your name:** enter it once. Your mic is always you.
- **Our team:** enter once; it's shared by all clients.
- **Client people:** remembered per client.
- **Quick add:** type `Ayush, Blanka (client); Rahul (us)`.
- **Suggestions:** names heard during a call, or found with **Suggest from past calls**, appear as one-click
  suggestions to add as Client or Our team.

Notes and MoMs then tag every point **Name (Client)** / **Name (Our team)** / **Client side** / **Our side**.
", likely" means the tag was inferred. The MoM is organised into these sections:
- 🔴 High priority
- Client input
- Client decisions
- Internal discussion
- Client questions & our answers (with who asked)
- Action items (with the side of each owner)
- Next steps

Client memory learns only from the client's points.

Limits:
- Your mic is 100% you.
- The call audio mixes the client and any remote colleagues, so their side and name are the AI's judgement.

To switch it off, put `SPEAKER_NOTES=0` in `.env` and restart; notes go back to the previous format.

The summaries are saved as files, so you can also browse them in Explorer:
`data\meeting_notes\2026-12 December 2026\Organica - 10 Dec 2026 (15.01).md`.

**Tell clients the call is transcribed by AI**; many contracts and regions require consent.

## Daily auto-refresh (optional)
Task Scheduler → Create Basic Task → Daily 8:00 → Start a program:
- Program: `C:\Users\hp\seo-call-assistant\.venv\Scripts\python.exe`
- Arguments: `-m app.cli prefetch --all`
- Start in: `C:\Users\hp\seo-call-assistant`

## Free-tier limits (Groq)
- Whisper: ~2,000 requests and ~8 hours of audio per day. Audio is only sent after someone speaks, so a
  1-hour call uses roughly 150-300 requests.
- Llama 3.3 70B: around 100k tokens per day, which is about 50-70 answers. When it's rate-limited the app
  switches to `llama-3.1-8b-instant` automatically. Repeated questions are cached and cost nothing.

## Useful commands
```powershell
.\.venv\Scripts\python.exe -m app.cli facts "Demo Client (synthetic)" "why did traffic drop?"  # what the AI sees
.\.venv\Scripts\python.exe -m app.cli ask   "Demo Client (synthetic)" "why did traffic drop?"  # answer + latency
```

## Files
| File | What it does |
|---|---|
| `app/google_data.py` | OAuth, GSC + GA4 pre-fetch → `data/<client>.json` |
| `app/insights.py` | Pre-computes fact sheets (WoW/MoM/YoY, movers, rankings, CTR, branded) and routes questions to them |
| `app/llm.py` | Groq Whisper transcription + streaming answers, analyst prompt |
| `app/audio.py` | Speaker loopback + mic capture, pause-based segmentation |
| `app/server.py` | FastAPI + WebSocket live loop, answer cache, latency timings |
| `app/glossary_data.py` / `app/glossary.py` | Built-in SEO glossary; term matching, concept context, question suggestions, type-ahead |
| `app/crawler.py` | Tech Crawl: robots.txt, sitemaps, page crawl, URL Inspection, issue analysis → crawl document + CSVs |
| `app/notes_archive.py` | Previous Meeting Notes: a 5-part short summary of every MoM, filed by month in `data/meeting_notes/` |
| `app/memory.py` | Client memory: learns each client's goals, worries, KPIs, style and our promises from every call's MoM → `data/memory/<client>.json` |
| `app/docs.py` | Attached documents: read PDF/Word/Excel/CSV/links, chunk, summarise, fast local search → `data/docs/<client>.json` |
| `app/static/index.html` | The on-call screen |
| `app/demo.py` | Synthetic demo client for testing without Google |
