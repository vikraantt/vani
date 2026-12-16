"""Meeting documents: files or links the team attaches (tech audit, report, keyword sheet...).

A document is read ONCE when it is added: text is extracted, cut into small chunks and saved
(data/docs/<client>.json). On the live path we only do a fast keyword search over those chunks
(no API call), so answers stay quick and only the relevant parts of a long audit reach the AI.

Supported: PDF, Word (.docx), Excel (.xlsx/.xlsm), CSV/TSV, TXT/MD; Google Docs / Sheets / Slides /
Drive links (public "anyone with the link" links directly; private ones through a one-time Google
sign-in with read-only Drive access); any other public web page or file link.
"""
import csv
import io
import json
import math
import re
import time
import uuid
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path

import httpx

from .config import CLIENT_SECRET_FILE, DATA_DIR, ROOT

DOC_DIR = DATA_DIR / "docs"
DOC_DIR.mkdir(exist_ok=True)
DRIVE_TOKEN = ROOT / "token_drive.json"   # separate from token.json so GA4/GSC access is never disturbed
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
MAX_BYTES = 25 * 1024 * 1024
CHUNK = 900            # characters per chunk
MAX_ROWS = 20000       # per sheet

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) vani-seo-assistant"}


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_") or "client"


def _clean(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return re.sub(r"\s+", " ", str(v)).strip()


# ---------------------------------------------------------------- extraction -> list of (location, text) blocks
def _pdf(data: bytes) -> tuple[str, list[tuple[str, str]]]:
    from pypdf import PdfReader
    r = PdfReader(io.BytesIO(data))
    blocks = [(f"page {i}", (p.extract_text() or "").strip()) for i, p in enumerate(r.pages, 1)]
    blocks = [b for b in blocks if b[1]]
    if not blocks:
        raise ValueError("This PDF has no readable text (it may be a scanned image).")
    return "pdf", blocks


def _docx(data: bytes) -> tuple[str, list[tuple[str, str]]]:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    d = docx.Document(io.BytesIO(data))
    blocks, head, buf = [], "start", []

    def flush():
        if buf:
            blocks.append((head, "\n".join(buf)))
            buf.clear()

    for el in d.element.body.iterchildren():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "p":
            p = Paragraph(el, d)
            t = p.text.strip()
            if not t:
                continue
            if (p.style is not None and p.style.name or "").lower().startswith(("heading", "title")):
                flush()
                head = t[:80]
            buf.append(t)
        elif tag == "tbl":
            rows = [[_clean(c.text) for c in r.cells] for r in Table(el, d).rows]
            buf.extend(_rows_as_text(rows))
    flush()
    if not blocks:
        raise ValueError("The document is empty.")
    return "doc", blocks


def _rows_as_text(rows: list[list[str]]) -> list[str]:
    """Table rows as self-contained lines: 'Issue: Broken links | Priority: High | Pages: 23'."""
    rows = [r for r in rows if any(c for c in r)]
    if not rows:
        return []
    header = rows[0]
    named = sum(1 for h in header if h and not re.fullmatch(r"[\d.,%\-]+", h)) >= max(1, len(header) // 2)
    out = []
    for r in (rows[1:] if named else rows):
        if named:
            cells = [f"{h or 'col'}: {v}" for h, v in zip(header, r) if v]
        else:
            cells = [v for v in r if v]
        # merged cells repeat the same text: drop duplicates
        seen, keep = set(), []
        for c in cells:
            if c not in seen:
                seen.add(c)
                keep.append(c)
        out.append(" | ".join(keep))
    return out


def _sheet_blocks(name: str, rows: list[list[str]]) -> tuple[list[tuple[str, str]], dict]:
    """One block per row group; plus an overview: columns, row count, counts of short categorical columns."""
    rows = [r for r in rows if any(c for c in r)][:MAX_ROWS]
    if not rows:
        return [], {}
    # header = first row with at least 2 filled cells (audit sheets often start with a title line)
    hi = next((i for i, r in enumerate(rows[:10]) if sum(1 for c in r if c) >= 2), 0)
    title = " ".join(c for r in rows[:hi] for c in r if c)[:120]
    header, body = rows[hi], rows[hi + 1:]
    lines = _rows_as_text([header] + body)
    blocks = []
    for i, ln in enumerate(lines, 1):
        blocks.append((f"sheet '{name}' row {i + hi + 1}", ln))
    info = {"sheet": name, "title": title, "rows": len(body),
            "columns": [h for h in header if h][:25], "counts": {}}
    for j, h in enumerate(header):
        if not h:
            continue
        vals = [r[j] for r in body if j < len(r) and r[j]]
        distinct = Counter(vals)
        numeric = sum(1 for v in vals if re.fullmatch(r"[\d.,%\-\s]+", v)) > len(vals) / 2
        if (not numeric and 2 <= len(distinct) <= 12 and len(distinct) < len(vals) and len(vals) >= 3
                and max(len(v) for v in distinct) <= 30):
            info["counts"][h] = dict(distinct.most_common(12))
    return blocks, info


def _xlsx(data: bytes) -> tuple[str, list[tuple[str, str]], list[dict]]:
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    blocks, infos = [], []
    for ws in wb.worksheets:
        rows = []
        for r in ws.iter_rows(values_only=True):
            rows.append([_clean(v) for v in r])
            if len(rows) > MAX_ROWS:
                break
        b, info = _sheet_blocks(ws.title, rows)
        blocks += b
        if info:
            infos.append(info)
    wb.close()
    if not blocks:
        raise ValueError("The spreadsheet is empty.")
    return "sheet", blocks, infos


def _csv(data: bytes, name: str) -> tuple[str, list[tuple[str, str]], list[dict]]:
    text = _decode(data)
    try:
        dialect = csv.Sniffer().sniff(text[:4000], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel_tab if name.lower().endswith(".tsv") else csv.excel
    rows = [[_clean(c) for c in r] for r in csv.reader(io.StringIO(text), dialect)]
    blocks, info = _sheet_blocks(Path(name).stem, rows)
    if not blocks:
        raise ValueError("The file is empty.")
    return "sheet", blocks, [info]


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "ignore")


def _text(data: bytes) -> tuple[str, list[tuple[str, str]]]:
    t = _decode(data).strip()
    if not t:
        raise ValueError("The file is empty.")
    blocks, head, buf = [], "start", []
    for line in t.splitlines():
        m = re.match(r"^\s*#{1,4}\s+(.+)", line)
        if m:
            if buf:
                blocks.append((head, "\n".join(buf)))
                buf = []
            head = m.group(1)[:80]
        buf.append(line)
    if buf:
        blocks.append((head, "\n".join(buf)))
    return "doc", blocks


class _HTML(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "head"}

    def __init__(self):
        super().__init__()
        self.out, self.skip, self.title = [], 0, ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        if tag == "title" and not self.title:  # first <title> only (SVG icons have their own)
            self._in_title = True
        if tag in ("p", "br", "li", "tr", "h1", "h2", "h3", "h4", "div", "section"):
            self.out.append("\n")
        if tag in ("td", "th"):
            self.out.append(" | ")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if tag == "title":
            self._in_title = False

    def handle_data(self, d):
        if self._in_title:
            self.title += d
        elif not self.skip:
            self.out.append(d)


def _html(data: bytes) -> tuple[str, list[tuple[str, str]], str]:
    p = _HTML()
    p.feed(_decode(data))
    text = re.sub(r"[ \t]+", " ", "".join(p.out))
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    if len(text) < 40:
        raise ValueError("No readable text on that page.")
    return "web", [("page", text)], p.title.strip()


def extract(data: bytes, filename: str, ctype: str = "") -> tuple[str, list[tuple[str, str]], list[dict], str]:
    """-> (kind, blocks, sheet_infos, title_hint)"""
    if len(data) > MAX_BYTES:
        raise ValueError("File is larger than 25 MB.")
    n, ct = filename.lower(), (ctype or "").lower()
    if n.endswith(".pdf") or "pdf" in ct or data[:5] == b"%PDF-":
        return (*_pdf(data), [], "")
    if n.endswith((".xlsx", ".xlsm")) or "spreadsheetml" in ct:
        return (*_xlsx(data), "")
    if n.endswith(".docx") or "wordprocessingml" in ct:
        return (*_docx(data), [], "")
    if n.endswith((".csv", ".tsv")) or "text/csv" in ct or "tab-separated" in ct:
        return (*_csv(data, filename), "")
    if n.endswith((".html", ".htm")) or "text/html" in ct:
        kind, blocks, title = _html(data)
        return kind, blocks, [], title
    if n.endswith((".xls", ".doc", ".ppt", ".pptx")):
        raise ValueError("Old Office formats are not supported: save it as .xlsx / .docx / PDF and upload again.")
    if data[:2] == b"PK":
        raise ValueError("Unsupported file type. Use PDF, Word (.docx), Excel (.xlsx), CSV or TXT.")
    return (*_text(data), [], "")


# ---------------------------------------------------------------- links
GOOGLE_RX = re.compile(r"docs\.google\.com/(document|spreadsheets|presentation)/d/([A-Za-z0-9_-]{20,})")
DRIVE_RX = re.compile(r"drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:[^ ]*&)?id=)([A-Za-z0-9_-]{20,})")
EXPORT = {  # Google type -> (public export URL, Drive API export mime, filename ext)
    "document": ("https://docs.google.com/document/d/{id}/export?format=docx",
                 "application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx"),
    "spreadsheets": ("https://docs.google.com/spreadsheets/d/{id}/export?format=xlsx",
                     "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".xlsx"),
    "presentation": ("https://docs.google.com/presentation/d/{id}/export/txt", "text/plain", ".txt"),
}
NATIVE = {"application/vnd.google-apps.document": "document",
          "application/vnd.google-apps.spreadsheet": "spreadsheets",
          "application/vnd.google-apps.presentation": "presentation"}


class NeedsSignIn(Exception):
    pass


def _filename(r: httpx.Response) -> str:
    cd = r.headers.get("content-disposition", "")
    m = re.search(r"filename\*=UTF-8''([^;]+)", cd) or re.search(r'filename="?([^";]+)', cd)
    if m:
        from urllib.parse import unquote
        return unquote(m.group(1)).strip()
    return ""


def _public_get(url: str) -> httpx.Response:
    r = httpx.get(url, headers=UA, follow_redirects=True, timeout=40)
    login = "accounts.google.com" in str(r.url) or "ServiceLogin" in str(r.url)
    if r.status_code in (401, 403) or login:
        raise NeedsSignIn()
    if r.status_code == 404:
        raise ValueError("Link not found (404). Check the link.")
    r.raise_for_status()
    return r


def _drive_creds():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    creds = None
    if DRIVE_TOKEN.exists():
        creds = Credentials.from_authorized_user_file(str(DRIVE_TOKEN), DRIVE_SCOPES)
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            DRIVE_TOKEN.write_text(creds.to_json(), encoding="utf-8")
            return creds
        except Exception:  # noqa: BLE001
            creds = None
    if not CLIENT_SECRET_FILE.exists():
        raise ValueError("This link is private and client_secret.json is missing. Share the file as "
                         "'Anyone with the link can view' or upload it instead.")
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET_FILE), DRIVE_SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent", timeout_seconds=180)
    DRIVE_TOKEN.write_text(creds.to_json(), encoding="utf-8")
    return creds


def _drive_get(fid: str) -> tuple[bytes, str, str]:
    """Private Google file through the Drive API (read-only). -> (bytes, filename, content type)"""
    creds = _drive_creds()
    h = {"Authorization": f"Bearer {creds.token}"}
    base = f"https://www.googleapis.com/drive/v3/files/{fid}"
    meta = httpx.get(base, params={"fields": "name,mimeType", "supportsAllDrives": "true"}, headers=h, timeout=20)
    if meta.status_code == 403 and ("accessNotConfigured" in meta.text or "SERVICE_DISABLED" in meta.text):
        raise ValueError("Google Drive API is not enabled in your Google Cloud project. Enable 'Google Drive API' "
                         "there (one click), or share the file as 'Anyone with the link'.")
    if meta.status_code in (403, 404):
        raise ValueError("Your Google account can't open this file. Ask for access, share it as 'Anyone with "
                         "the link', or upload it instead.")
    meta.raise_for_status()
    js = meta.json()
    name, mime = js.get("name", "document"), js.get("mimeType", "")
    if mime in NATIVE:
        _, emime, ext = EXPORT[NATIVE[mime]]
        r = httpx.get(base + "/export", params={"mimeType": emime}, headers=h, timeout=60)
        r.raise_for_status()
        return r.content, name + ext, emime
    r = httpx.get(base, params={"alt": "media", "supportsAllDrives": "true"}, headers=h, timeout=60)
    r.raise_for_status()
    return r.content, name, mime


def fetch_link(url: str) -> tuple[bytes, str, str, str]:
    """-> (bytes, filename, content type, how it was read)"""
    url = url.strip()
    if not re.match(r"https?://", url):
        url = "https://" + url
    g, d = GOOGLE_RX.search(url), DRIVE_RX.search(url)
    if g or d:
        fid = g.group(2) if g else d.group(1)
        try:
            if g:
                export_url, _, ext = EXPORT[g.group(1)]
                r = _public_get(export_url.format(id=fid))
                if "text/html" in r.headers.get("content-type", ""):
                    raise NeedsSignIn()
                return r.content, _filename(r) or ("Google " + g.group(1) + ext), r.headers.get("content-type", ""), "public link"
            r = _public_get(f"https://drive.google.com/uc?export=download&id={fid}")
            if "text/html" in r.headers.get("content-type", ""):
                raise NeedsSignIn()  # sign-in page or "can't scan for viruses" page: use the API
            return r.content, _filename(r) or "Drive file", r.headers.get("content-type", ""), "public link"
        except NeedsSignIn:
            data, name, ct = _drive_get(fid)
            return data, name, ct, "Google sign-in"
    try:
        r = _public_get(url)
    except NeedsSignIn:
        raise ValueError("That link needs a login. Download the file and upload it instead.") from None
    name = _filename(r) or url.rstrip("/").rsplit("/", 1)[-1].split("?")[0] or "web page"
    return r.content, name, r.headers.get("content-type", ""), "web link"


# ---------------------------------------------------------------- chunks + search
STOP = set("""a an the and or but of in on at to for from by with about as is are was were be been being it its this
that these those what which who whom how why when where can could would should will shall do does did done have has
had our we us you your they their them i me my there here any all some more most much many very just also than then
so if not no yes please tell show give explain list please let know into over under per vs versus""".split())
SYN = {  # SEO vocabulary: a question word also finds the audit's wording
    "404": ["broken", "not found", "4xx", "dead"], "broken": ["404", "4xx", "dead"],
    "redirect": ["301", "302", "redirects", "chain", "loop"], "301": ["redirect"], "302": ["redirect"],
    "speed": ["core web vitals", "cwv", "lcp", "cls", "inp", "pagespeed", "load"],
    "cwv": ["core web vitals", "lcp", "cls", "inp"], "slow": ["speed", "lcp", "load"],
    "index": ["indexing", "indexed", "noindex", "indexation", "coverage"],
    "indexing": ["index", "indexed", "noindex", "coverage"], "crawl": ["crawling", "crawled", "robots", "crawlability"],
    "schema": ["structured data", "markup", "json-ld", "rich result"], "structured": ["schema", "markup"],
    "canonical": ["canonicals", "canonicalization", "duplicate"], "duplicate": ["canonical", "duplicates", "thin"],
    "meta": ["title", "description", "metadata"], "title": ["meta", "titles", "h1"], "alt": ["image", "images"],
    "image": ["alt", "images", "webp"], "mobile": ["mobile-friendly", "responsive", "viewport"],
    "sitemap": ["xml sitemap", "sitemaps"], "robots": ["robots.txt", "disallow", "crawl"],
    "link": ["links", "internal", "anchor"], "internal": ["linking", "links", "orphan"],
    "orphan": ["internal", "orphaned"], "https": ["ssl", "mixed content", "http"], "hreflang": ["international"],
    "issue": ["issues", "error", "errors", "problem", "warning"], "error": ["errors", "issue", "issues"],
    "priority": ["severity", "impact", "critical", "high"], "critical": ["priority", "severity", "high"],
    "fix": ["fixed", "status", "resolved", "recommendation", "action"], "status": ["fixed", "pending", "done"],
}


def _stem(w: str) -> str:
    for suf in ("ization", "ations", "ation", "ings", "ing", "ies", "es", "ed", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)] + ("y" if suf == "ies" else "")
    return w


def tokens(text: str) -> list[str]:
    return [_stem(w) for w in re.findall(r"[a-z0-9][a-z0-9.\-/]*[a-z0-9]|[a-z0-9]", text.lower()) if w not in STOP]


def make_chunks(blocks: list[tuple[str, str]], kind: str) -> list[dict]:
    """Small chunks keep the excerpt focused. Sheet rows are grouped; text is split on paragraphs."""
    chunks = []
    for loc, text in blocks:
        if kind == "sheet":
            chunks.append({"loc": loc, "text": text[:1500]})
            continue
        buf = ""
        for para in re.split(r"\n+", text):
            para = para.strip()
            if not para:
                continue
            while len(para) > CHUNK * 1.5:  # very long paragraph
                cut = para.rfind(". ", 0, CHUNK) + 1 or CHUNK
                if buf:
                    chunks.append({"loc": loc, "text": buf}); buf = ""
                chunks.append({"loc": loc, "text": para[:cut].strip()})
                para = para[cut:].strip()
            if len(buf) + len(para) > CHUNK and buf:
                chunks.append({"loc": loc, "text": buf})
                buf = ""
            buf = (buf + "\n" + para).strip()
        if buf:
            chunks.append({"loc": loc, "text": buf})
    # merge consecutive sheet rows of the same sheet into ~CHUNK-sized chunks (keeps first row's location)
    if kind == "sheet":
        merged = []
        for c in chunks:
            sheet = c["loc"].split(" row ")[0]
            if merged and merged[-1]["sheet"] == sheet and len(merged[-1]["text"]) + len(c["text"]) < CHUNK:
                merged[-1]["text"] += "\n" + c["text"]
                merged[-1]["loc_end"] = c["loc"].split(" row ")[-1]
            else:
                merged.append({**c, "sheet": sheet})
        chunks = [{"loc": m["loc"] + (f"-{m['loc_end']}" if m.get("loc_end") else ""), "text": m["text"]}
                  for m in merged]
    return chunks


def overview(kind: str, blocks: list[tuple[str, str]], infos: list[dict]) -> str:
    if kind == "sheet":
        parts = []
        for i in infos[:8]:
            s = f"Sheet '{i['sheet']}'" + (f" ({i['title']})" if i.get("title") else "") + \
                f": {i['rows']} rows; columns: {', '.join(i['columns'][:15])}"
            for col, cnt in list(i["counts"].items())[:4]:
                s += f"; {col} → " + ", ".join(f"{k} {v}" for k, v in cnt.items())
            parts.append(s)
        return "\n".join(parts)
    heads = [b[0] for b in blocks if b[0] not in ("start", "page")]
    n = sum(len(b[1]) for b in blocks)
    s = f"{len(blocks)} {'pages' if kind == 'pdf' else 'sections'}, ~{n // 1000 or 1}k characters"
    if heads and kind != "pdf":
        s += "; sections: " + "; ".join(dict.fromkeys(heads))[:600]
    return s


# ---------------------------------------------------------------- one-time summary (when the doc is added)
SUMMARY_SYS = """You read a document our SEO team attached for a client meeting (e.g. a technical SEO audit,
a report or a keyword sheet). Write a compact briefing in English, max 170 words:
First line: what the document is (type, website, date if stated).
Then "Key points:" and up to 8 bullets with the main issues / findings, each with its exact count, and its
priority / severity / status ONLY if the document states them for that item (e.g. "- 23 broken internal
links (404) — High priority, open"; if none is given, just leave it out).
Use ONLY what is in the text; never invent numbers, priorities, statuses or issues."""


def summarize(store: "DocStore", doc_id: str) -> str:
    from . import llm
    d = next((d for d in store.docs if d["id"] == doc_id), None)
    if not d or not llm.enabled():
        return ""
    body = f"DOCUMENT NAME: {d['name']}\nSTRUCTURE: {d['overview']}\n\nCONTENT:\n{store.full_text(doc_id, 14000)}"
    return llm.chat(SUMMARY_SYS, body, model=llm.NOTES_MODEL, max_tokens=500, timeout=60, wait_on_limit=60)


# ---------------------------------------------------------------- store
DOC_RX = re.compile(r"\b(audit|doc|docs|document|documents|sheet|sheets|spreadsheet|report|file|attached|"
                    r"attachment|uploaded|deck|pdf|excel|tech(nical)?|issue|issues|problem|problems|error|errors|"
                    r"recommend\w*|fix|fixes|fixed|crawl\w*|index\w*|schema|canonical\w*|redirect\w*|404|broken|"
                    r"sitemap|robots|core web vitals|cwv|lcp|cls|speed|structured data|hreflang|duplicate|"
                    r"orphan|meta|alt text|mobile|priority|critical|action items?|findings?|severity|status|"
                    r"title tags?|titles?|h1|thin|word count|status codes?|site structure|internal links?|"
                    r"hreflang|structured data|response time|crawled|website health|site health)\b", re.I)
BROAD_RX = re.compile(r"\b(summar\w*|overview|overall|all|main|top|key|major|biggest|how many|count|list|"
                      r"what (are|were) the|which issues|kya kya|saare)\b", re.I)
DATA_RX = re.compile(r"\b(clicks?|impressions?|traffic|ctr|sessions?|users?|conversions?|revenue|queries|query|"
                     r"keywords?|rank\w*|position|wow|mom|yoy|week|month|year|branded|gsc|ga4|search console|"
                     r"perform\w*|growth|grow\w*|drop\w*|declin\w*|increas\w*|decreas\w*|quarter|q[1-4]|days?|"
                     r"jan\w*|feb\w*|mar(ch)?|apr\w*|may|june?|july?|aug\w*|sep\w*|oct\w*|nov\w*|dec(ember)?|"
                     r"how (did|was|were|is|are) (we|it|our)|kaisa|kaisi|kesa)\b", re.I)


class DocStore:
    def __init__(self, client: str):
        self.client = client
        self.path = DOC_DIR / f"{_safe(client)}.json"
        self.docs: list[dict] = []
        if self.path.exists():
            try:
                self.docs = json.loads(self.path.read_text(encoding="utf-8")).get("docs", [])
            except Exception:  # noqa: BLE001
                self.docs = []
        self._index()

    def _save(self):
        self.path.write_text(json.dumps({"client": self.client, "docs": self.docs}, ensure_ascii=False),
                             encoding="utf-8")

    def _index(self):
        self.items = []   # (doc, chunk, Counter of tokens, length)
        df = Counter()
        for d in self.docs:
            for c in d["chunks"]:
                tf = Counter(tokens(c["text"] + " " + d["name"]))
                self.items.append((d, c, tf, sum(tf.values())))
                df.update(tf.keys())
        n = len(self.items) or 1
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}
        self.avg = (sum(i[3] for i in self.items) / n) if self.items else 1

    def public(self) -> list[dict]:
        return [{"id": d["id"], "name": d["name"], "kind": d["kind"], "source": d["source"], "added": d["added"],
                 "chunks": len(d["chunks"]), "summary": d.get("summary", ""), "overview": d.get("overview", "")}
                for d in self.docs]

    def add(self, data: bytes, filename: str, ctype: str = "", source: str = "upload") -> dict:
        kind, blocks, infos, title = extract(data, filename, ctype)
        chunks = make_chunks(blocks, kind)
        name = (title or filename or "document").strip()[:120]
        # facets: short categorical columns (Priority, Status, Category...) for exact row filtering
        facets = {}
        for i in infos:
            for col, cnt in i.get("counts", {}).items():
                facets.setdefault(col, sorted(set(facets.get(col, [])) | set(cnt)))
        doc = {"id": uuid.uuid4().hex[:8], "name": name, "kind": kind, "source": source,
               "added": time.strftime("%Y-%m-%d %H:%M"), "overview": overview(kind, blocks, infos),
               "summary": "", "chunks": chunks, "facets": facets,
               "lines": [ln for _, ln in blocks] if kind == "sheet" else []}
        self.docs = [d for d in self.docs if not (d["source"] == source and source != "upload")] + [doc]
        self._save()
        self._index()
        return doc

    def add_built(self, name: str, kind: str, source: str, overview: str, summary: str,
                  sheets: list[tuple[str, list[str], list[list[str]]]], facet_cols: list[str]) -> dict:
        """A document built by the tool itself (Tech Crawl): summary text + sheets, replaces older ones."""
        blocks, lines, facets = [], [], {}
        sum_blocks = [("summary", p) for p in summary.split("\n- ")[:1]] + \
                     [("summary issues", "- " + p) for p in summary.split("\n- ")[1:]]
        chunks = make_chunks(sum_blocks, "doc")
        for sheet, header, rows in sheets:
            rl = _rows_as_text([header] + rows)
            blocks = [(f"sheet '{sheet}' row {i + 2}", ln) for i, ln in enumerate(rl)]
            lines += rl
            chunks += make_chunks(blocks, "sheet")
            for col in facet_cols:
                if col in header:
                    j = header.index(col)
                    vals = sorted({r[j] for r in rows if j < len(r) and r[j]})
                    if 1 <= len(vals) <= 80:
                        facets[col] = sorted(set(facets.get(col, [])) | set(vals))
        doc = {"id": uuid.uuid4().hex[:8], "name": name, "kind": kind, "source": source,
               "added": time.strftime("%Y-%m-%d %H:%M"), "overview": overview, "summary": summary,
               "chunks": chunks, "facets": facets, "lines": lines}
        self.docs = [d for d in self.docs if d["source"] != source] + [doc]
        self._save()
        self._index()
        return doc

    def set_summary(self, doc_id: str, summary: str):
        for d in self.docs:
            if d["id"] == doc_id:
                d["summary"] = summary.strip()
        self._save()

    def remove(self, doc_id: str):
        self.docs = [d for d in self.docs if d["id"] != doc_id]
        self._save()
        self._index()

    def full_text(self, doc_id: str, limit: int = 14000) -> str:
        d = next((d for d in self.docs if d["id"] == doc_id), None)
        if not d:
            return ""
        out, n = [], 0
        for c in d["chunks"]:
            out.append(f"[{c['loc']}] {c['text']}")
            n += len(out[-1])
            if n > limit:
                break
        return "\n".join(out)[:limit]

    def list_line(self) -> str:
        if not self.docs:
            return ""
        return "Attached documents: " + "; ".join(f"{d['name']} ({d['kind']})" for d in self.docs)

    # -------------------------------------------------------------- live search (no API calls)
    def search(self, question: str, k: int = 8) -> list[tuple[float, dict, dict, int]]:
        q = tokens(question)
        terms = set(q)
        for t in list(q):
            for s in SYN.get(t, []):
                terms.update(tokens(s))
        scored = []
        for d, c, tf, ln in self.items:
            s, hit = 0.0, 0
            for t in terms:
                f = tf.get(t)
                if f:
                    w = self.idf.get(t, 0.5) * (1.0 if t in q else 0.5)
                    s += w * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * ln / self.avg))
                    hit += t in q
            if s > 0:
                scored.append((s, d, c, hit))
        scored.sort(key=lambda x: -x[0])
        return scored[:k]

    def context(self, question: str) -> tuple[str, str]:
        """-> (mode, text). mode: '' = docs not relevant, 'doc' = answer from documents,
        'mixed' = documents + GSC/GA4 data."""
        if not self.docs:
            return "", ""
        ql = question.lower()
        skip = {"xlsx", "docx", "pdf", "csv", "google", "copy", "final", "audit", "report", "sheet", "document",
                "january", "february", "march", "april", "june", "july", "august", "september", "october",
                "november", "december", "sept", "week", "month", "data", "seo", "site", "website"}
        skip |= set(re.findall(r"[a-z0-9]+", self.client.lower()))  # the brand name is in every question

        def name_hits(d):  # "tech audit" -> the doc called "Aramya Tech Audit Nov 2026"
            return sum(1 for w in set(re.findall(r"[a-z0-9]+", d["name"].lower()))
                       if len(w) > 3 and not w.isdigit() and w not in STOP and w not in skip
                       and re.search(rf"\b{w}", ql))
        named_docs = sorted((d for d in self.docs if name_hits(d)), key=lambda d: -name_hits(d))
        refers = bool(DOC_RX.search(question)) or bool(named_docs) or bool(re.search(r"(^|\s)/[a-z0-9]", ql))
        data = bool(DATA_RX.search(question))
        hits = self.search(question)
        strong = bool(hits) and (hits[0][3] >= 2 or (hits[0][3] >= 1 and hits[0][0] > 4))
        # a pure data question ("which pages lost traffic?") is not dragged to the audit by shared words
        if not refers and (data or not strong):
            return "", ""
        mode = "mixed" if data else "doc"
        budget = 3200 if mode == "mixed" else 6500
        broad = bool(BROAD_RX.search(question)) or not hits
        ex, seen, faceted, used = [], set(), set(), 0
        # a URL / path named in the question: that page's rows first ("title of /collections/kurta-sets?")
        for path in re.findall(r"(?:https?://[^\s/]+)?(/[a-z0-9][\w\-./%]*)", ql):
            path = path.rstrip(".?,")
            if len(path) < 3:
                continue
            for d in self.docs:
                rows = [ln for ln in d.get("lines", []) if re.search(re.escape(path) + r"/?( |\||$|;|,)", ln.lower())]
                if rows:
                    t = f"[{d['name']} — rows for {path}]\n" + "\n".join(rows[:12])
                    ex.append(t[:2500]); used += len(ex[-1])
        # exact rows: "critical and high priority issues", "open indexing issues" -> every matching sheet row
        for d in self.docs:
            want = {}
            for col, vals in (d.get("facets") or {}).items():
                for v in vals:
                    if len(v) >= 3 and not v.isdigit() and re.search(rf"\b{re.escape(v.lower())}(s|es)?\b", ql):
                        want.setdefault(col, []).append(v)
            # "main / top / biggest issues" = the highest priority levels the document uses
            if d["kind"] != "crawl" and \
                    not any(re.search(r"priorit|severit|impact|importance", c, re.I) for c in want) and \
                    re.search(r"\b(main|top|key|major|biggest|important|serious|urgent|critical)\b", ql):
                for col, vals in (d.get("facets") or {}).items():
                    if re.search(r"priorit|severit|impact|importance", col, re.I):
                        top = [v for v in vals if re.fullmatch(r"(?i)critical|blocker|urgent|highest|very high|high|"
                                                               r"p0|p1|severe|major", v.strip())]
                        if top:
                            want[col] = top
                        break
            if not want:
                continue
            rows = [ln for ln in d.get("lines", []) if all(
                any(re.search(rf"(^|\| ){re.escape(col)}: {re.escape(v)}( \||$)", ln) for v in vals)
                for col, vals in want.items())]
            if rows:
                cond = " AND ".join(f"{c} = {' or '.join(v)}" for c, v in want.items())
                t = (f"[{d['name']} — COMPLETE LIST: ALL {len(rows)} rows where {cond}; mention every one]\n" +
                     "\n".join(f"{i}. {r}" for i, r in enumerate(rows, 1)))
                ex.append(t[:budget]); used += len(ex[-1])
                faceted.add(d["id"])
                seen.update(id(c) for c in d["chunks"])  # the exact rows replace this doc's loose matches
        out = []
        multi = len(self.docs) > 1
        for d in self.docs:
            if broad or d["id"] in faceted or any(h[1] is d for h in hits[:4]) or len(self.docs) == 1:
                line = f"DOCUMENT: {d['name']} ({d['kind']}, added {d['added']})\nOVERVIEW: {d['overview']}"
                if d.get("summary") and (d["kind"] == "crawl" or (d["id"] not in faceted and (broad or not multi))):
                    line += f"\nSUMMARY: {d['summary']}"
                out.append(line)
        used += sum(len(x) for x in out)
        # small document: the whole thing fits, so give all of it (no row can be missed)
        for d in self.docs:
            size = sum(len(c["text"]) for c in d["chunks"])
            if d["id"] in faceted or size > 4500 or used + size > budget:
                continue
            if any(h[1] is d for h in hits[:4]) or d in named_docs or len(self.docs) == 1:
                for c in d["chunks"]:
                    t = f"[{d['name']} — {c['loc']}] {c['text']}"
                    ex.append(t); seen.add(id(c)); used += len(t)
        if broad:  # "main issues in the audit": the named (or only) document itself, as much as fits
            for d in (named_docs or (self.docs if len(self.docs) == 1 else [])):
                for c in d["chunks"]:
                    if used > budget:
                        break
                    if id(c) in seen:
                        continue
                    t = f"[{d['name']} — {c['loc']}] {c['text']}"[:1600]
                    ex.append(t); seen.add(id(c)); used += len(t)
        top = hits[0][0] if hits else 0
        for s, d, c, _ in hits:
            if s < top * 0.25 or used > budget:
                break
            if id(c) in seen:
                continue
            t = f"[{d['name']} — {c['loc']}] {c['text']}"
            ex.append(t[:1600])
            used += len(ex[-1])
        text = "ATTACHED DOCUMENTS (provided by our team for this client):\n" + "\n\n".join(out)
        if ex:
            text += "\n\nRELEVANT EXCERPTS (best matches for the question):\n" + "\n---\n".join(ex)
        else:
            text += "\n\nRELEVANT EXCERPTS: none matched this question's words."
        return mode, text
