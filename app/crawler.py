"""Tech Crawl: crawl the client's website on demand (button only) and turn it into searchable knowledge.

What it reads: robots.txt, XML sitemaps (incl. sitemap indexes and .gz), and every HTML page it can reach
from the homepage + sitemaps + our top GSC pages (up to a page limit): status codes and redirect chains,
title, meta description, meta robots / X-Robots-Tag, canonical, H1/H2, word count, internal links,
images without alt, structured data types, hreflang, Open Graph, mixed content and response time.
Then (optional) Google's URL Inspection API for our most important pages: indexed or not, Google's
chosen canonical, last crawl.

The result becomes a "Tech Crawl" document in the client's documents (data/docs), so answers use it the
same way as an uploaded audit, plus a full CSV in data/crawl/.
"""
import asyncio
import csv
import gzip
import json
import re
import threading
import time
from collections import Counter, defaultdict, deque
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx

from .config import DATA_DIR

CRAWL_DIR = DATA_DIR / "crawl"
CRAWL_DIR.mkdir(exist_ok=True)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36 VaniSEOCrawler/1.0"
SKIP_EXT = re.compile(r"\.(jpe?g|png|gif|webp|avif|svg|ico|pdf|zip|gz|mp4|mp3|webm|mov|css|js|json|xml|txt|woff2?|"
                      r"ttf|eot|docx?|xlsx?|pptx?|csv)(\?|$)", re.I)
DEFAULT_MAX_PAGES = 1500
CONCURRENCY = 6
INSPECT_MAX = 120


def site_root(client: dict) -> str:
    if client.get("site_url"):
        return client["site_url"].rstrip("/") + "/"
    g = client.get("gsc_site", "")
    if g.startswith("sc-domain:"):
        return "https://" + g.split(":", 1)[1].strip("/") + "/"
    return g.rstrip("/") + "/"


# ---------------------------------------------------------------- HTML parsing
class PageParser(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.meta, self.canonical, self.lang = "", {}, "", ""
        self.h1, self.h2, self.links, self.hreflang, self.og = [], 0, [], [], set()
        self.imgs, self.imgs_no_alt, self.ld, self.http_res = 0, 0, [], 0
        self._skip, self._in, self._buf, self._ld = 0, None, [], None
        self.words = 0

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "html":
            self.lang = a.get("lang", "")
        elif tag == "meta":
            name = (a.get("name") or a.get("property") or "").lower()
            if name in ("description", "robots", "googlebot"):
                self.meta[name] = a.get("content", "")
            elif name.startswith("og:"):
                self.og.add(name)
        elif tag == "link":
            rel = a.get("rel", "").lower()
            if "canonical" in rel:
                self.canonical = a.get("href", "")
            elif "alternate" in rel and a.get("hreflang"):
                self.hreflang.append(a["hreflang"])
        elif tag == "a" and a.get("href"):
            self.links.append((a["href"], a.get("rel", "").lower()))
        elif tag == "img":
            self.imgs += 1
            if not a.get("alt", "").strip():
                self.imgs_no_alt += 1
        if a.get("src", "").startswith("http://"):
            self.http_res += 1
        if tag == "script" and "ld+json" in a.get("type", "").lower():
            self._ld = []
        if tag in self.SKIP:
            self._skip += 1
        if tag in ("title", "h1"):
            self._in, self._buf = tag, []
        elif tag == "h2":
            self.h2 += 1

    def handle_endtag(self, tag):
        if tag == "script" and self._ld is not None:
            self.ld.append("".join(self._ld))
            self._ld = None
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        if tag == self._in:
            text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
            if tag == "title" and not self.title:
                self.title = text
            elif tag == "h1":
                self.h1.append(text)
            self._in = None

    def handle_data(self, data):
        if self._ld is not None:
            self._ld.append(data)
            return
        if self._in:
            self._buf.append(data)
        if not self._skip:
            self.words += len(re.findall(r"[^\W\d_]{2,}", data))


def _schema_types(blocks: list[str]) -> list[str]:
    out = []

    def walk(o):
        if isinstance(o, dict):
            t = o.get("@type")
            if isinstance(t, str):
                out.append(t)
            elif isinstance(t, list):
                out.extend(x for x in t if isinstance(x, str))
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    for b in blocks:
        try:
            walk(json.loads(b))
        except Exception:  # noqa: BLE001
            out += re.findall(r'"@type"\s*:\s*"([^"]+)"', b)
    return sorted(set(out))


# ---------------------------------------------------------------- crawler
class Crawl:
    def __init__(self, client: dict, top_pages: list[str], max_pages: int, progress, stop: threading.Event):
        self.client, self.root = client, site_root(client)
        self.top_pages, self.max_pages, self.progress, self.stop = top_pages, max_pages, progress, stop
        self.host = urlparse(self.root).netloc.lower()
        self.hosts = {self.host, self.host[4:] if self.host.startswith("www.") else "www." + self.host}
        self.pages: dict[str, dict] = {}
        self.inlinks: Counter = Counter()
        self.depth: dict[str, int] = {}
        self.sitemap_urls: set[str] = set()
        self.sitemaps: list[dict] = []
        self.robots_txt, self.robots = "", None
        self.param_urls, self.external = 0, Counter()
        self.complete = False

    def norm(self, url: str, base: str = "") -> str | None:
        url = urldefrag(urljoin(base or self.root, url.strip()))[0]
        p = urlparse(url)
        if p.scheme not in ("http", "https") or p.netloc.lower() not in self.hosts:
            if p.scheme in ("http", "https") and p.netloc:
                self.external[p.netloc.lower()] += 1
            return None
        if SKIP_EXT.search(p.path):
            return None
        if p.query:
            self.param_urls += 1
            return None  # parameter URLs (filters, sorting) are counted, not crawled: avoids crawl traps
        if not p.path:
            url += "/"   # https://site.com == https://site.com/
        return url

    async def fetch_text(self, c: httpx.AsyncClient, url: str) -> tuple[int, str]:
        try:
            r = await c.get(url, follow_redirects=True)
            data = r.content
            if url.endswith(".gz") or data[:2] == b"\x1f\x8b":
                try:
                    data = gzip.decompress(data)
                except OSError:
                    pass
            return r.status_code, data.decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            return 0, ""

    async def read_robots(self, c):
        status, text = await self.fetch_text(c, urljoin(self.root, "/robots.txt"))
        self.robots_txt = text if status == 200 else ""
        rp = RobotFileParser()
        rp.parse(self.robots_txt.splitlines())
        self.robots = rp
        return [m.strip() for m in re.findall(r"(?im)^\s*sitemap:\s*(\S+)", self.robots_txt)]

    async def read_sitemaps(self, c, start: list[str]):
        queue = deque(dict.fromkeys(start + [urljoin(self.root, "/sitemap.xml")]))
        seen = set()
        while queue and len(seen) < 200 and len(self.sitemap_urls) < 50000:
            sm = queue.popleft()
            if sm in seen:
                continue
            seen.add(sm)
            status, xml = await self.fetch_text(c, sm)
            locs = re.findall(r"<loc>\s*(?:<!\[CDATA\[)?\s*(.*?)\s*(?:\]\]>)?\s*</loc>", xml, re.I | re.S)
            is_index = "<sitemapindex" in xml[:2000].lower()
            self.sitemaps.append({"url": sm, "status": status, "type": "index" if is_index else "urlset",
                                  "urls": len(locs)})
            if is_index:
                queue.extend(locs)
            else:
                for u in locs:
                    u = u.replace("&amp;", "&")
                    if urlparse(u).netloc.lower() in self.hosts:
                        self.sitemap_urls.add(urldefrag(u)[0])
            self.progress(f"Reading sitemaps… {len(self.sitemap_urls):,} URLs found")

    async def fetch_page(self, c: httpx.AsyncClient, url: str) -> dict:
        rec = {"url": url, "status": 0, "chain": [], "final": url, "ms": 0}
        t = time.perf_counter()
        cur = url
        try:
            tries = 0
            for _ in range(8):
                r = await c.get(cur, follow_redirects=False)
                if r.status_code in (429, 503) and tries < 2:  # the site asks us to slow down
                    tries += 1
                    await asyncio.sleep(4 * tries)
                    continue
                if r.is_redirect and r.headers.get("location"):
                    rec["chain"].append(r.status_code)
                    cur = urljoin(cur, r.headers["location"])
                    continue
                break
            rec["ms"] = round((time.perf_counter() - t) * 1000)
            rec["status"], rec["final"] = r.status_code, cur
            rec["xrobots"] = r.headers.get("x-robots-tag", "")
            ctype = r.headers.get("content-type", "")
            # a redirecting URL is recorded as a redirect only; its target is crawled as its own page
            if r.status_code == 200 and "html" in ctype and not rec["chain"]:
                p = PageParser()
                try:
                    p.feed(r.text)
                except Exception:  # noqa: BLE001
                    pass
                rec.update(title=p.title, desc=p.meta.get("description", "").strip(),
                           robots=(p.meta.get("robots", "") + " " + p.meta.get("googlebot", "")).strip().lower(),
                           canonical=urljoin(cur, p.canonical) if p.canonical else "", h1=p.h1[:3], h1n=len(p.h1),
                           h2=p.h2, words=p.words, imgs=p.imgs, noalt=p.imgs_no_alt, lang=p.lang,
                           hreflang=sorted(set(p.hreflang))[:12], og=bool(p.og), schema=_schema_types(p.ld),
                           mixed=p.http_res if cur.startswith("https") else 0)
                links = []
                for href, rel in p.links:
                    n = self.norm(href, cur)
                    if n and n != cur:
                        links.append(n)
                rec["links"] = list(dict.fromkeys(links))
        except Exception as e:  # noqa: BLE001
            rec["error"] = type(e).__name__
            rec["ms"] = round((time.perf_counter() - t) * 1000)
        return rec

    async def run(self):
        limits = httpx.Limits(max_connections=CONCURRENCY, max_keepalive_connections=CONCURRENCY)
        async with httpx.AsyncClient(headers={"User-Agent": UA, "Accept-Language": "en"}, timeout=20,
                                     limits=limits, http2=False) as c:
            self.progress("Reading robots.txt…")
            sm = await self.read_robots(c)
            # the homepage may redirect (non-www -> www, http -> https): follow it and adopt that host
            try:
                r = await c.get(self.root, follow_redirects=True)
                final = urlparse(str(r.url))
                if final.netloc.lower() not in self.hosts:
                    self.hosts.add(final.netloc.lower())
                self.root = f"{final.scheme}://{final.netloc}/"
            except Exception:  # noqa: BLE001
                pass
            await self.read_sitemaps(c, sm)
            queue: deque = deque()
            seen: set[str] = set()

            def push(u, d):
                if u and u not in seen:
                    seen.add(u)
                    self.depth.setdefault(u, d)
                    queue.append(u)
            push(self.norm(self.root), 0)
            for u in self.top_pages:          # pages that matter most (GSC clicks) are always crawled
                push(self.norm(u), 99)
            sm_list = sorted(self.sitemap_urls)
            sm_pos = 0
            sem = asyncio.Semaphore(CONCURRENCY)

            async def work(u):
                async with sem:
                    if self.robots and self.robots_txt and not self.robots.can_fetch("Googlebot", u):
                        return {"url": u, "status": -1, "chain": [], "final": u, "ms": 0, "blocked": True}
                    return await self.fetch_page(c, u)
            while (queue or sm_pos < len(sm_list)) and len(self.pages) < self.max_pages and not self.stop.is_set():
                if not queue:  # link graph exhausted: crawl remaining sitemap URLs (possible orphans)
                    self.complete = True
                    while sm_pos < len(sm_list) and len(queue) < CONCURRENCY * 4:
                        push(self.norm(sm_list[sm_pos]), 99)
                        sm_pos += 1
                    if not queue:
                        continue
                batch = [queue.popleft() for _ in range(min(len(queue), CONCURRENCY * 4,
                                                            self.max_pages - len(self.pages)))]
                for rec in await asyncio.gather(*(work(u) for u in batch)):
                    self.pages[rec["url"]] = rec
                    d = self.depth.get(rec["url"], 99)
                    nd = d + 1 if d < 99 else 99   # 99 = not (yet) reached from the homepage
                    for l in rec.get("links", []):
                        self.inlinks[l] += 1
                        if l not in self.depth or self.depth[l] > nd:
                            self.depth[l] = nd
                        push(l, nd)
                    if rec["final"] != rec["url"]:
                        push(self.norm(rec["final"]), d)
                self.progress(f"Crawling… {len(self.pages):,} pages ({len(queue):,} queued)")
            if not queue and sm_pos >= len(sm_list):
                self.complete = True


# ---------------------------------------------------------------- Google URL Inspection (indexed or not)
def inspect_urls(gsc_site: str, urls: list[str], progress) -> dict[str, dict]:
    from google.auth.transport.requests import Request
    from .google_data import get_creds
    creds = get_creds()
    if not creds.valid:
        creds.refresh(Request())
    out, lock = {}, threading.Lock()
    endpoint = "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect"

    def one(u):
        try:
            r = httpx.post(endpoint, headers={"Authorization": f"Bearer {creds.token}"},
                           json={"inspectionUrl": u, "siteUrl": gsc_site}, timeout=30)
            if r.status_code == 429:
                return
            r.raise_for_status()
            ir = r.json().get("inspectionResult", {}).get("indexStatusResult", {})
            with lock:
                out[u] = {"verdict": ir.get("verdict", ""), "coverage": ir.get("coverageState", ""),
                          "google_canonical": ir.get("googleCanonical", ""), "user_canonical": ir.get("userCanonical", ""),
                          "last_crawl": (ir.get("lastCrawlTime") or "")[:10], "robots": ir.get("robotsTxtState", ""),
                          "fetch": ir.get("pageFetchState", "")}
                if len(out) % 10 == 0:
                    progress(f"Checking Google index status… {len(out)}/{len(urls)}")
        except Exception:  # noqa: BLE001
            pass
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(one, urls))
    return out


# ---------------------------------------------------------------- analysis -> issues
def _short(u: str, root: str) -> str:
    p, r = urlparse(u), urlparse(root)
    if (p.scheme, p.netloc) != (r.scheme, r.netloc):  # http:// or www. variants: show them in full
        return u
    return (p.path or "/") + (("?" + p.query) if p.query else "")


def analyse(cr: Crawl, inspected: dict[str, dict]) -> dict:
    pages, root = cr.pages, cr.root
    html = {u: p for u, p in pages.items() if p.get("status") == 200 and "title" in p}
    issues: dict[str, list[tuple[str, str]]] = defaultdict(list)
    sev = {}

    def add(name, severity, url, detail=""):
        sev[name] = severity
        issues[name].append((url, detail))
    titles, descs = defaultdict(list), defaultdict(list)
    sm_norm = {x.rstrip("/") for x in cr.sitemap_urls}

    def insm(x):
        return x.rstrip("/") in sm_norm
    for u, p in pages.items():
        st = p.get("status")
        if p.get("blocked"):
            add("Blocked by robots.txt", "Medium" if insm(u) else "Low", u,
                "in sitemap" if insm(u) else "")
        elif st and 400 <= st < 500:
            add("404 page" if st in (404, 410) else "4xx error", "High", u,
                f"status {st}; linked from {cr.inlinks.get(u, 0)} pages")
        elif st and st >= 500:
            add("5xx error", "High", u, f"status {st}")
        elif st == 0:
            add("Page failed to load", "Medium", u, p.get("error", "timeout"))
        if p.get("chain"):
            add("Redirect", "Low", u, f"{'>'.join(map(str, p['chain']))} to {_short(p['final'], root)}")
            if len(p["chain"]) >= 2:
                add("Redirect chain", "Medium", u, f"{len(p['chain'])} hops to {_short(p['final'], root)}")
            if 302 in p["chain"] or 307 in p["chain"]:
                add("Temporary redirect (302)", "Low", u, f"to {_short(p['final'], root)}")
        if p.get("ms", 0) > 2000 and st == 200:
            add("Slow response", "Medium", u, f"{p['ms']} ms")
    for u, p in html.items():
        noindex = "noindex" in p.get("robots", "") or "noindex" in p.get("xrobots", "").lower()
        p["indexable"] = not noindex and (not p.get("canonical") or p["canonical"].rstrip("/") == u.rstrip("/"))
        if noindex:
            add("Noindex", "High" if insm(u) or cr.inlinks.get(u, 0) > 5 else "Medium", u,
                ("in sitemap; " if insm(u) else "") + f"{cr.inlinks.get(u, 0)} internal links")
        t, d = p.get("title", ""), p.get("desc", "")
        if not t:
            add("Missing title", "High", u)
        else:
            titles[t.lower()].append(u)
            if len(t) > 65:
                add("Title too long", "Low", u, f"{len(t)} chars")
            elif len(t) < 25:
                add("Title too short", "Low", u, f"{len(t)} chars: {t}")
        if not d:
            add("Missing meta description", "Medium", u)
        else:
            descs[d.lower()].append(u)
            if len(d) > 165:
                add("Meta description too long", "Low", u, f"{len(d)} chars")
        if p.get("h1n", 0) == 0:
            add("Missing H1", "Medium", u)
        elif p["h1n"] > 1:
            add("Multiple H1", "Low", u, f"{p['h1n']} H1 tags")
        if p.get("canonical"):
            if p["canonical"].rstrip("/") != u.rstrip("/"):
                add("Canonical to other URL", "Medium" if insm(u) else "Low", u,
                    f"canonical: {_short(p['canonical'], root)}")
        else:
            add("Missing canonical", "Low", u)
        if p.get("words", 0) < 150 and not noindex:
            add("Thin content", "Medium", u, f"{p.get('words', 0)} words")
        if p.get("noalt"):
            add("Missing alt text", "Low", u, f"{p['noalt']} of {p['imgs']} images")
        if p.get("mixed"):
            add("Mixed content", "Medium", u, f"{p['mixed']} http:// resources")
        if not p.get("schema"):
            add("Missing schema", "Low", u)
        elif re.search(r"/products?/", u) and "Product" not in p["schema"]:
            add("Product page without Product schema", "Medium", u, "schema: " + ", ".join(p["schema"][:4]))
        if cr.depth.get(u, 0) > 3 and cr.depth.get(u) != 99 and not noindex:
            add("Deep page (4+ clicks)", "Low", u, f"depth {cr.depth[u]}")
        if cr.sitemap_urls and p["indexable"] and not insm(u) and u.rstrip("/") != root.rstrip("/"):
            add("Indexable page not in sitemap", "Low", u)
        if cr.complete and insm(u) and cr.inlinks.get(u, 0) == 0 and u.rstrip("/") != root.rstrip("/"):
            add("Possible orphan page", "Low", u, "in sitemap, but no internal link found in the page HTML "
                "(links loaded by JavaScript are not seen; verify before acting)")
    for t, us in titles.items():
        if len(us) > 1:
            for u in us:
                add("Duplicate title", "Medium", u, f"same title on {len(us)} pages")
    for d, us in descs.items():
        if len(us) > 1:
            for u in us:
                add("Duplicate meta description", "Low", u, f"same description on {len(us)} pages")
    for u in cr.sitemap_urls:
        p = pages.get(u)
        if p and (p.get("status") not in (200,) or p.get("chain")):
            add("Sitemap URL not 200", "Medium", u, f"status {p.get('status')}" + (" (redirects)" if p.get("chain") else ""))
        elif p and u in html and "noindex" in html[u].get("robots", ""):
            add("Noindex page in sitemap", "High", u)
    for u, r in inspected.items():
        cov = r.get("coverage", "")
        if r.get("verdict") and r["verdict"] != "PASS" and not re.search(r"redirect|alternate page", cov, re.I):
            add("Not indexed by Google", "High", u, cov)
        gc, uc = r.get("google_canonical", ""), r.get("user_canonical", "")
        if gc and uc and gc.rstrip("/") != uc.rstrip("/"):
            add("Google chose different canonical", "Medium", u, f"Google: {_short(gc, root)}")
    order = {"High": 0, "Medium": 1, "Low": 2}
    issue_list = sorted(issues.items(), key=lambda kv: (order[sev[kv[0]]], -len(kv[1])))
    return {"issues": issue_list, "severity": sev, "html": html}


MEANING = {
    "404 page": "Broken pages: users and Google hit a dead end; redirect or fix links.",
    "4xx error": "Client errors: page can't be accessed.", "5xx error": "Server errors: Google may slow crawling.",
    "Redirect": "URL redirects (fine if intentional; update internal links).",
    "Redirect chain": "Several hops before the final page: slows users and bots.",
    "Noindex": "Page tells Google not to index it.", "Noindex page in sitemap": "Contradictory signals.",
    "Missing title": "No <title> tag.", "Duplicate title": "Several pages share a title: cannibalisation risk.",
    "Missing meta description": "Google writes its own snippet; lower CTR control.",
    "Missing H1": "No main heading.", "Canonical to other URL": "Page points Google to another URL as the main one.",
    "Thin content": "Very little text: may be seen as low value.",
    "Sitemap URL not 200": "Sitemap lists URLs that redirect or error.",
    "Not indexed by Google": "Google Search Console says the page is not indexed.",
    "Google chose different canonical": "Google ignored our canonical and picked another URL.",
    "Product page without Product schema": "No Product structured data: no price/stock rich results.",
    "Blocked by robots.txt": "robots.txt stops crawlers from fetching it.",
}


# ---------------------------------------------------------------- run everything
def run_crawl(client: dict, top_pages: list[str], progress, stop: threading.Event,
              max_pages: int | None = None, inspect: bool = True) -> dict:
    t0 = time.time()
    cr = Crawl(client, top_pages, max_pages or int(client.get("crawl_max_pages") or DEFAULT_MAX_PAGES), progress, stop)
    asyncio.run(cr.run())
    if not cr.pages:
        raise RuntimeError(f"Couldn't reach {cr.root} (the site may block crawlers).")
    inspected = {}
    if inspect and not client.get("demo") and not stop.is_set():
        ok = {u for u, p in cr.pages.items() if p.get("status") == 200 and not p.get("chain")}  # real pages only
        targets = [u for u in top_pages if u in ok][:INSPECT_MAX]
        extra = [u for u in ok if u not in targets]
        targets += extra[: max(0, min(30, INSPECT_MAX - len(targets)))]
        progress(f"Checking Google index status for {len(targets)} key pages…")
        try:
            inspected = inspect_urls(client["gsc_site"], targets, progress)
        except Exception as e:  # noqa: BLE001
            progress(f"Index check skipped: {e}")
    a = analyse(cr, inspected)
    for u, r in inspected.items():
        if u in cr.pages:
            cr.pages[u]["google"] = r
    return {"crawler": cr, "analysis": a, "inspected": inspected, "secs": round(time.time() - t0),
            "stopped": stop.is_set()}


def to_document(client_name: str, res: dict) -> dict:
    """Build the searchable document (summary + Issues sheet + Pages sheet) and save a CSV."""
    cr, a, insp = res["crawler"], res["analysis"], res["inspected"]
    root, pages, html = cr.root, cr.pages, a["html"]
    when = time.strftime("%d %b %Y %H:%M")
    status = Counter(str(p.get("status")) if p.get("status", 0) > 0 else ("blocked" if p.get("blocked") else "failed")
                     for p in pages.values())
    indexable = sum(1 for p in html.values() if p.get("indexable"))
    idx_pass = sum(1 for r in insp.values() if r.get("verdict") == "PASS")
    schema = Counter(t for p in html.values() for t in p.get("schema", []))
    hreflang = sum(1 for p in html.values() if p.get("hreflang"))
    avg_ms = round(sum(p.get("ms", 0) for p in html.values()) / max(1, len(html)))
    sm_total = len(cr.sitemap_urls)
    sm_norm = {x.rstrip("/") for x in cr.sitemap_urls}
    lines = [
        f"Tech Crawl of {root} on {when}: {len(pages):,} URLs crawled in {res['secs']}s"
        + (" (stopped early)" if res["stopped"] else "") + ("" if cr.complete else
           f" (page limit reached: the site has more pages; {sm_total:,} URLs are listed in sitemaps)") + ".",
        "Status codes: " + ", ".join(f"{k}: {v:,}" for k, v in status.most_common()) + ".",
        f"HTML pages: {len(html):,}; indexable (200, no noindex, self-canonical): {indexable:,}; "
        f"average server response {avg_ms} ms.",
        f"Sitemaps: {len(cr.sitemaps)} files, {sm_total:,} URLs" + (
            " (" + "; ".join(f"{_short(s['url'], root)} {s['urls']} {'sitemaps' if s['type'] == 'index' else 'URLs'}"
                             for s in cr.sitemaps[:6]) + ")" if cr.sitemaps else " (none found)") + ".",
        "robots.txt: " + ("found; " + "; ".join(
            l.strip() for l in cr.robots_txt.splitlines() if re.match(r"\s*(disallow|allow|sitemap|user-agent)", l, re.I)
        )[:700] if cr.robots_txt else "not found") + ".",
        "robots.txt note: blocking cart, checkout, account, login, wishlist, search, API and internal paths is "
        "NORMAL best practice (they shouldn't be indexed). Only blocked pages that should rank (collections, "
        "products, blogs) or blocked CSS/JS would be a problem."
        + (f" Blocked URLs found in the sitemap: {sum(1 for u, p in pages.items() if p.get('blocked') and u.rstrip('/') in sm_norm)}."
           if cr.robots_txt else ""),
        f"Parameter URLs (filters/sorting with '?') seen in links: {cr.param_urls:,} (not crawled).",
        "Structured data types: " + (", ".join(f"{k} on {v}" for k, v in schema.most_common(10)) or "none") + ".",
        f"Pages with hreflang: {hreflang:,}.",
    ]
    if insp:
        cov = Counter(r.get("coverage", "?") for r in insp.values())
        lines.append(f"Google URL Inspection of {len(insp)} key pages: {idx_pass} indexed; " +
                     "; ".join(f"{k}: {v}" for k, v in cov.most_common(6)) + ".")
    lines.append("ISSUES (count, severity):")
    for name, items in a["issues"]:
        ex = ", ".join(_short(u, root) for u, _ in items[:4])
        lines.append(f"- {name}: {len(items):,} ({a['severity'][name]}) e.g. {ex}")
    summary_text = "\n".join(lines)

    issue_header = ["Issue", "Severity", "URL", "Detail"]
    issue_rows = [[name, a["severity"][name], u, det] for name, items in a["issues"] for u, det in items[:400]]
    page_header = ["URL", "Status", "Indexable", "Title", "Meta description", "H1", "Words", "Canonical",
                   "Meta robots", "In sitemap", "Inlinks", "Depth", "Schema", "Response ms", "Google index", "Issues"]
    per_page = defaultdict(list)
    for name, items in a["issues"]:
        for u, _ in items:
            per_page[u].append(name)
    page_rows = []
    for u, p in pages.items():
        g = p.get("google", {})
        page_rows.append([
            u, str(p.get("status")) + (f" ({'>'.join(map(str, p['chain']))} to {_short(p['final'], root)})" if p.get("chain") else ""),
            "Yes" if p.get("indexable") else "No", p.get("title", "")[:120], p.get("desc", "")[:170],
            " / ".join(p.get("h1", []))[:120], str(p.get("words", "")), _short(p["canonical"], root) if p.get("canonical") else "",
            p.get("robots", ""), "Yes" if u.rstrip("/") in sm_norm else "No", str(cr.inlinks.get(u, 0)),
            str(cr.depth.get(u, "")) if cr.depth.get(u) != 99 else "not linked from home",
            ", ".join(p.get("schema", [])[:5]), str(p.get("ms", "")),
            (g.get("coverage") or g.get("verdict", "")) if g else "", "; ".join(per_page.get(u, [])[:8])])
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", client_name)
    csv_path = CRAWL_DIR / f"{safe}_pages.csv"
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(page_header)
        w.writerows(page_rows)
    with open(CRAWL_DIR / f"{safe}_issues.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(issue_header)
        w.writerows(issue_rows)
    overview = (f"{len(pages):,} URLs crawled on {when}; {len(html):,} HTML pages, {indexable:,} indexable; "
                f"{len(a['issues'])} issue types; sitemap URLs {sm_total:,}")
    return {"name": f"Tech Crawl — {urlparse(root).netloc} ({time.strftime('%d %b %Y')})", "overview": overview,
            "summary": summary_text, "sheets": [("Issues", issue_header, issue_rows), ("Pages", page_header, page_rows)],
            "facets": ["Issue", "Severity"], "csv": str(csv_path), "stats": {"pages": len(pages), "issues": len(a["issues"])}}
