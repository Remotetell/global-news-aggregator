import os, re, json, html, base64, hashlib, sys
from datetime import datetime, timezone
from urllib.parse import quote
import requests, feedparser
from bs4 import BeautifulSoup
from tenacity import retry, stop_after_attempt, wait_exponential

try:
    from google.oauth2 import service_account
    from google.auth.transport.requests import AuthorizedSession
except ImportError:
    service_account = AuthorizedSession = None

def load_cfg():
    c = {}
    if os.path.exists("config.json"):
        try:
            with open("config.json", "r", encoding="utf-8") as f:
                c = json.load(f)
        except Exception as e:
            print("Config error:", e)
    c.setdefault("site_url", os.getenv("SITE_URL", "https://global-news-aggregator.pages.dev").rstrip("/"))
    c.setdefault("site_name", "Global News Aggregator")
    c.setdefault("cloak_direct_link", os.getenv("CLOAK_DIRECT_LINK", ""))
    c.setdefault("max_entries_per_feed", 5)
    c.setdefault("min_word_count", 850)
    c.setdefault("output_dir", "dist")
    return c

CFG = load_cfg()
SITE_URL = CFG["site_url"]
SITE_NAME = CFG["site_name"]
CLOAK_LINK = CFG["cloak_direct_link"] or CFG.get("exit_direct_link", "")
OUT = CFG["output_dir"]

KEYS = {
    "gemini": os.getenv("GEMINI_API_KEY", "").strip(),
    "zenmux": os.getenv("ZENMUX_API_KEY", "").strip(),
    "openrouter": os.getenv("OPENROUTER_API_KEY", "").strip(),
    "bazaar": os.getenv("BAZAAR_API_KEY", "").strip(),
    "ainative": os.getenv("AI_NATIVE_API_KEY", "").strip(),
    "openai": os.getenv("OPENAI_API_KEY", "").strip(),
}
G_CREDS = os.getenv("GOOGLE_INDEXING_CREDENTIALS", "").strip()
print("APIs loaded:", {k: bool(v) for k, v in KEYS.items()}, "Indexing:", bool(G_CREDS))

FEEDS = [
    {"url": "https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-US&gl=US&ceid=US:en", "source": "Google News US", "category": "Technology"},
    {"url": "https://news.google.com/rss/headlines/section/topic/SPORTS?hl=en-GB&gl=GB&ceid=GB:en", "source": "Google News UK", "category": "Sports"},
    {"url": "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-CA&gl=CA&ceid=CA:en", "source": "Google News Canada", "category": "Business"},
    {"url": "https://news.google.com/rss/headlines/section/topic/NATION?hl=en-AU&gl=AU&ceid=AU:en", "source": "Google News Australia", "category": "Political"},
    {"url": "https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-DE&gl=DE&ceid=DE:en", "source": "Google News Germany", "category": "War"},
    {"url": "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-IN&gl=IN&ceid=IN:en", "source": "Google News India", "category": "Financial"},
    {"url": "https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-JP&gl=JP&ceid=JP:en", "source": "Google News Japan", "category": "Technology"},
    {"url": "https://feeds.bbci.co.uk/news/technology/rss.xml", "source": "BBC News", "category": "Technology"},
    {"url": "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml", "source": "BBC News", "category": "Science"},
    {"url": "https://feeds.bbci.co.uk/sport/rss.xml", "source": "BBC Sport", "category": "Sports"},
    {"url": "https://feeds.bbci.co.uk/news/business/rss.xml", "source": "BBC News", "category": "Business"},
    {"url": "https://feeds.bbci.co.uk/news/politics/rss.xml", "source": "BBC News", "category": "Political"},
    {"url": "https://feeds.bbci.co.uk/news/education/rss.xml", "source": "BBC News", "category": "Educational"},
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml", "source": "The New York Times", "category": "Technology"},
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Science.xml", "source": "The New York Times", "category": "Science"},
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Sports.xml", "source": "The New York Times", "category": "Sports"},
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml", "source": "The New York Times", "category": "Business"},
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Economy.xml", "source": "The New York Times", "category": "Financial"},
]

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122.0.0.0 Safari/537.36", "Accept-Language": "en-US,en;q=0.9"})
ARTICLES, SEEN_URLS, SEEN_TITLES = [], set(), set()

def wcount(t):
    return len(re.findall(r"\b\w+\b", t or ""))

def norm_title(t):
    return re.sub(r"\W+", "", (t or "").lower())[:80]

def resolve_url(link):
    if "news.google.com" not in link:
        return link
    try:
        r = SESSION.get(link, allow_redirects=True, timeout=15)
        if r.url and "news.google.com" not in r.url:
            return r.url
    except Exception:
        pass
    try:
        m = re.search(r"/articles/([^?]+)", link)
        if m:
            raw = base64.urlsafe_b64decode(m.group(1) + "==")
            u = re.search(rb"https?://[\x20-\x7e]+", raw)
            if u:
                return u.group(0).decode("utf-8", "ignore")
    except Exception:
        pass
    return link

def cloak_url(url):
    if not CLOAK_LINK:
        return url
    sep = "&" if "?" in CLOAK_LINK else "?"
    return CLOAK_LINK + sep + "url=" + quote(url, safe="")

def extract_article(url):
    print("Extracting:", url[:70])
    try:
        r = SESSION.get(url, timeout=15)
        if r.status_code != 200:
            return "", "", ""
        soup = BeautifulSoup(r.text, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer", "aside", "noscript", "iframe"]):
            tag.decompose()
        desc = ""
        ogd = soup.find("meta", property="og:description") or soup.find("meta", attrs={"name": "description"})
        if ogd and ogd.get("content"):
            desc = ogd["content"].strip()
        img = ""
        ogi = soup.find("meta", property="og:image")
        if ogi and ogi.get("content"):
            img = ogi["content"].strip()
        body = ""
        for sel in ["article", "main", ".article-body", ".story-body", ".post-content", ".entry-content"]:
            el = soup.select_one(sel)
            if el:
                raw = " ".join(p.get_text(" ", strip=True) for p in el.find_all("p"))
                if len(raw) > 180:
                    body = raw
                    break
        if not body:
            raw = " ".join(p.get_text(" ", strip=True) for p in soup.find_all("p"))
            if len(raw) > 180:
                body = raw
        if not desc and body:
            desc = body[:200] + "..."
        return body, img, desc
    except Exception as e:
        print("Extract error:", e)
        return "", "", ""

def build_prompt(title, ctx):
    return (
        "Write a comprehensive original news article of at least 900 words.\n"
        "Title: " + title + "\n"
        "Context: " + (ctx or "")[:1800] + "\n"
        "Requirements: Neutral journalistic tone, 3-4 subheadings using '## Subheading', "
        "analysis and outlook, no placeholders, minimum 900 words."
    )

def chat_call(url, headers, model, prompt):
    try:
        r = requests.post(url, headers=headers, json={"model": model, "messages": [{"role": "user", "content": prompt}], "max_tokens": 3000, "temperature": 0.7}, timeout=45)
        if r.status_code == 200:
            return r.json()["choices"][0]["message"]["content"]
        print("API HTTP", r.status_code, url)
    except Exception as e:
        print("API error:", e)
    return None

def ask_gemini(title, ctx):
    k = KEYS["gemini"]
    if not k:
        return None
    p = build_prompt(title, ctx)
    for m in ["gemini-1.5-flash", "gemini-2.0-flash", "gemini-flash-latest"]:
        try:
            r = requests.post("https://generativelanguage.googleapis.com/v1beta/models/" + m + ":generateContent?key=" + k, json={"contents": [{"parts": [{"text": p}]}], "generationConfig": {"maxOutputTokens": 3000, "temperature": 0.7}}, timeout=45)
            if r.status_code == 200:
                return r.json()["candidates"][0]["content"]["parts"][0]["text"]
        except Exception as e:
            print("Gemini error:", e)
    return None

def generate_ai(title, body, desc):
    ctx = body[:2000] if len(body) > 150 else (desc if len(desc) > 50 else title)
    p = build_prompt(title, ctx)
    providers = [
        ("Gemini", lambda: ask_gemini(title, ctx)),
        ("ZenMux", lambda: chat_call("https://zenmux.ai/api/v1/chat/completions", {"Authorization": "Bearer " + KEYS["zenmux"], "Content-Type": "application/json"}, "openai/gpt-4o-mini", p) if KEYS["zenmux"] else None),
        ("OpenRouter", lambda: chat_call("https://openrouter.ai/api/v1/chat/completions", {"Authorization": "Bearer " + KEYS["openrouter"], "Content-Type": "application/json"}, "openai/gpt-4o-mini", p) if KEYS["openrouter"] else None),
        ("Bazaar", lambda: chat_call("https://api.bazaarlink.ai/v1/chat/completions", {"Authorization": "Bearer " + KEYS["bazaar"], "Content-Type": "application/json"}, "gpt-4o-mini", p) if KEYS["bazaar"] else None),
        ("AINative", lambda: chat_call("https://api.ainative.studio/api/v1/chat/completions", {"Authorization": "Bearer " + KEYS["ainative"], "Content-Type": "application/json"}, "gpt-4", p) if KEYS["ainative"] else None),
        ("OpenAI", lambda: chat_call("https://api.openai.com/v1/chat/completions", {"Authorization": "Bearer " + KEYS["openai"], "Content-Type": "application/json"}, "gpt-4o-mini", p) if KEYS["openai"] else None),
    ]
    for name, fn in providers:
        res = fn()
        if res and wcount(res) >= CFG["min_word_count"]:
            print("Generated", wcount(res), "words via", name)
            return res.strip(), name
    for name, fn in providers:
        res = fn()
        if res and len(res) > 400:
            print("Accepted", wcount(res), "words via", name)
            return res.strip(), name
    if len(body) > 200:
        return body.strip(), "Scraped"
    if len(desc) > 50:
        return title + "\n\n" + desc, "RSS"
    return title + "\n\nLatest coverage available at the original source.", "Fallback"

@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=8))
def fetch_feed(url):
    r = SESSION.get(url, timeout=30)
    r.raise_for_status()
    return feedparser.parse(r.text)

def process_feed(fc):
    print("Feed:", fc["source"], "-", fc["category"])
    try:
        feed = fetch_feed(fc["url"])
    except Exception as e:
        print("Feed failed:", e)
        return
    for e in (feed.entries or [])[: CFG["max_entries_per_feed"]]:
        raw_link = e.get("link", "")
        title = (e.get("title", "") or "").strip()
        pub = e.get("published", "") or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        rss_sum = e.get("summary", "") or ""
        if not raw_link or not title:
            continue
        link = resolve_url(raw_link)
        nt = norm_title(title)
        if link in SEEN_URLS or (nt and nt in SEEN_TITLES):
            continue
        SEEN_URLS.add(link)
        if nt:
            SEEN_TITLES.add(nt)
        aid = hashlib.md5(link.encode("utf-8")).hexdigest()[:12]
        body, img, desc = extract_article(link)
        ai_text, gen = generate_ai(title, body if len(body) > 200 else rss_sum, desc or rss_sum)
        summ = (desc or rss_sum or ai_text)[:220].strip()
        ARTICLES.append({"id": aid, "title": title, "link": link, "outbound_link": cloak_url(link), "local_url": SITE_URL + "/articles/" + aid + ".html", "source": fc["source"], "category": fc["category"], "published": pub, "summary": summ, "content": ai_text, "image": img, "generator": gen, "word_count": wcount(ai_text), "created_iso": datetime.now(timezone.utc).isoformat()})

CSS = ":root{--bg:#0f172a;--card:#1e293b;--text:#f1f5f9;--muted:#94a3b8;--accent:#38bdf8;--border:#334155}*{box-sizing:border-box}body{margin:0;font-family:system-ui,sans-serif;background:var(--bg);color:var(--text);line-height:1.65}a{color:var(--accent);text-decoration:none}header{background:#020617;border-bottom:1px solid var(--border);padding:1rem 1.5rem}.container{max-width:1100px;margin:0 auto;padding:1.5rem}.brand{font-size:1.35rem;font-weight:700;color:#fff}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:1.25rem}.card{background:var(--card);border:1px solid var(--border);border-radius:12px;overflow:hidden}.card img{width:100%;height:180px;object-fit:cover}.card-body{padding:1rem}.badge{font-size:.75rem;font-weight:600;color:var(--accent);text-transform:uppercase}.meta{font-size:.8rem;color:var(--muted)}article.main{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:1.5rem}article.main img.hero{width:100%;max-height:420px;object-fit:cover;border-radius:8px}.cta{display:inline-block;margin-top:1rem;padding:.65rem 1.1rem;background:var(--accent);color:#020617;font-weight:700;border-radius:8px}footer{text-align:center;color:var(--muted);padding:2rem;border-top:1px solid var(--border)}"

def write_file(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)

def md_to_html(text):
    out, in_ul = [], False
    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            if in_ul:
                out.append("</ul>")
                in_ul = False
            continue
        if s.startswith("## "):
            if in_ul:
                out.append("</ul>")
                in_ul = False
            out.append("<h2>" + html.escape(s[3:]) + "</h2>")
        elif s.startswith("- ") or s.startswith("* "):
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            out.append("<li>" + html.escape(s[2:]) + "</li>")
        else:
            if in_ul:
                out.append("</ul>")
                in_ul = False
            safe = html.escape(s)
            safe = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", safe)
            out.append("<p>" + safe + "</p>")
    if in_ul:
        out.append("</ul>")
    return "\n".join(out)

def build_site(arts):
    cats = sorted({a["category"] for a in arts})
    secs = []
    for cat in cats:
        cards = []
        for a in [x for x in arts if x["category"] == cat]:
            im = ('<img src="' + html.escape(a["image"]) + '" alt="" loading="lazy">') if a["image"] else ""
            cards.append('<div class="card">' + im + '<div class="card-body"><span class="badge">' + html.escape(cat) + " · " + html.escape(a["source"]) + '</span><h3><a href="/articles/' + a["id"] + '.html">' + html.escape(a["title"]) + '</a></h3><p class="meta">' + html.escape(a["summary"]) + '</p><span class="meta">' + html.escape(a["published"]) + " · " + str(a["word_count"]) + ' words</span></div></div>')
        secs.append('<section><h2>' + html.escape(cat) + '</h2><div class="grid">' + "".join(cards) + '</div></section>')
    idx = '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>' + html.escape(SITE_NAME) + '</title><style>' + CSS + '</style></head><body><header><div class="container"><a class="brand" href="/">' + html.escape(SITE_NAME) + '</a></div></header><main class="container"><p class="meta">Updated ' + datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") + " · " + str(len(arts)) + ' articles</p>' + ("".join(secs) or "<p>No articles.</p>") + '</main><footer>&copy; ' + str(datetime.now().year) + " " + html.escape(SITE_NAME) + '</footer></body></html>'
    write_file(os.path.join(OUT, "index.html"), idx)
    for a in arts:
        hero = ('<img class="hero" src="' + html.escape(a["image"]) + '" alt="">') if a["image"] else ""
        ld = json.dumps({"@context": "https://schema.org", "@type": "NewsArticle", "headline": a["title"], "datePublished": a["created_iso"], "articleSection": a["category"], "mainEntityOfPage": a["local_url"]})
        page = '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>' + html.escape(a["title"]) + " - " + html.escape(SITE_NAME) + '</title><meta name="description" content="' + html.escape(a["summary"]) + '"><link rel="canonical" href="' + html.escape(a["local_url"]) + '"><script type="application/ld+json">' + ld + '</script><style>' + CSS + '</style></head><body><header><div class="container"><a class="brand" href="/">' + html.escape(SITE_NAME) + '</a></div></header><main class="container"><article class="main"><span class="badge">' + html.escape(a["category"]) + " · " + html.escape(a["source"]) + '</span><h1>' + html.escape(a["title"]) + '</h1><p class="meta">' + html.escape(a["published"]) + " · " + str(a["word_count"]) + ' words</p>' + hero + md_to_html(a["content"]) + '<p><a class="cta" href="' + html.escape(a["outbound_link"]) + '" target="_blank" rel="nofollow noopener">Read original at ' + html.escape(a["source"]) + '</a></p><p><a href="/">&larr; Back</a></p></article></main><footer>&copy; ' + str(datetime.now().year) + " " + html.escape(SITE_NAME) + '</footer></body></html>'
        write_file(os.path.join(OUT, "articles", a["id"] + ".html"), page)
    sm = ['<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">', "<url><loc>" + SITE_URL + "/</loc><priority>1.0</priority></url>"]
    for a in arts:
        sm.append("<url><loc>" + html.escape(a["local_url"]) + "</loc><lastmod>" + a["created_iso"] + "</lastmod></url>")
    sm.append("</urlset>")
    write_file(os.path.join(OUT, "sitemap.xml"), "\n".join(sm))
    write_file(os.path.join(OUT, "robots.txt"), "User-agent: *\nAllow: /\nSitemap: " + SITE_URL + "/sitemap.xml\n")
    write_file(os.path.join(OUT, "articles.json"), json.dumps(arts, indent=2, ensure_ascii=False))
    print("Site generated:", len(arts), "articles")

def submit_indexing(urls):
    if not G_CREDS or not service_account:
        print("Skipping indexing (no creds or lib)")
        return
    try:
        raw = G_CREDS.strip()
        if raw.startswith('"') and raw.endswith('"'):
            raw = raw[1:-1].replace('\\n', '\n').replace('\\"', '"')
        info = json.loads(raw)
        creds = service_account.Credentials.from_service_account_info(info, scopes=["https://www.googleapis.com/auth/indexing"])
        authed = AuthorizedSession(creds)
        for u in urls[:200]:
            try:
                r = authed.post("https://indexing.googleapis.com/v3/urlNotifications:publish", json={"url": u, "type": "URL_UPDATED"}, timeout=20)
                print("Indexing", r.status_code, u)
            except Exception as e:
                print("Indexing err:", e)
    except Exception as e:
        print("Indexing setup non-fatal error:", e)

def main():
    if "--index-only" in sys.argv:
        p = os.path.join(OUT, "articles.json")
        urls = [SITE_URL + "/"]
        if os.path.exists(p):
            try:
                urls += [a["local_url"] for a in json.load(open(p, encoding="utf-8")) if "local_url" in a]
            except Exception as e:
                print("Read articles error:", e)
        submit_indexing(urls)
        return
    print("Building site:", SITE_URL)
    for fc in FEEDS:
        process_feed(fc)
    ARTICLES.sort(key=lambda x: x["created_iso"], reverse=True)
    build_site(ARTICLES)
    print("Build complete.")

if __name__ == "__main__":
    main()
