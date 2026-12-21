import os
import re
import json
import time
import html
import base64
import hashlib
from datetime import datetime, timezone
from urllib.parse import quote

import requests
import feedparser
from bs4 import BeautifulSoup
from tenacity import retry, stop_after_attempt, wait_exponential
from newspaper import Article

# Optional Google Indexing imports (guarded so missing libs don't crash)
try:
    from google.oauth2 import service_account
    from google.auth.transport.requests import AuthorizedSession
except ImportError:
    service_account = None
    AuthorizedSession = None

# ==================== CONFIG & ENV ====================
def load_config():
    config = {}
    if os.path.exists("config.json"):
        try:
            with open("config.json", "r", encoding="utf-8") as f:
                config = json.load(f)
        except Exception as e:
            print(f"⚠️ Could not parse config.json: {e}")

    config.setdefault("site_url", os.getenv("SITE_URL", "https://global-news-aggregator.pages.dev").rstrip("/"))
    config.setdefault("site_name", "Global News Aggregator")
    config.setdefault("cloak_direct_link", os.getenv("CLOAK_DIRECT_LINK", ""))
    config.setdefault("max_entries_per_feed", 5)
    config.setdefault("min_word_count", 850)
    config.setdefault("output_dir", "dist")
    return config

CONFIG = load_config()
SITE_URL = CONFIG["site_url"]
SITE_NAME = CONFIG["site_name"]
CLOAK_LINK = CONFIG["cloak_direct_link"] or CONFIG.get("exit_direct_link", "")
OUTPUT_DIR = CONFIG["output_dir"]

GEMINI_KEY = (os.getenv("GEMINI_API_KEY") or "").strip()
ZENMUX_KEY = (os.getenv("ZENMUX_API_KEY") or "").strip()
AI_NATIVE_KEY = (os.getenv("AI_NATIVE_API_KEY") or "").strip()
BAZAAR_KEY = (os.getenv("BAZAAR_API_KEY") or "").strip()
OPENROUTER_KEY = (os.getenv("OPENROUTER_API_KEY") or "").strip()
OPENAI_KEY = (os.getenv("OPENAI_API_KEY") or "").strip()
GOOGLE_INDEXING_CREDENTIALS = (os.getenv("GOOGLE_INDEXING_CREDENTIALS") or "").strip()

print(
    f"🔑 APIs loaded: Gemini={bool(GEMINI_KEY)}, ZenMux={bool(ZENMUX_KEY)}, "
    f"OpenRouter={bool(OPENROUTER_KEY)}, Bazaar={bool(BAZAAR_KEY)}, "
    f"AI Native={bool(AI_NATIVE_KEY)}, OpenAI={bool(OPENAI_KEY)}, "
    f"Indexing={bool(GOOGLE_INDEXING_CREDENTIALS)}"
)

# ==================== FEEDS (18 VERIFIED SOURCES) ====================
FEEDS = [
    # Google News (Tier-1 countries)
    {"url": "https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-US&gl=US&ceid=US:en", "source": "Google News US", "category": "Technology"},
    {"url": "https://news.google.com/rss/headlines/section/topic/SPORTS?hl=en-GB&gl=GB&ceid=GB:en", "source": "Google News UK", "category": "Sports"},
    {"url": "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-CA&gl=CA&ceid=CA:en", "source": "Google News Canada", "category": "Business"},
    {"url": "https://news.google.com/rss/headlines/section/topic/NATION?hl=en-AU&gl=AU&ceid=AU:en", "source": "Google News Australia", "category": "Political"},
    {"url": "https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-DE&gl=DE&ceid=DE:en", "source": "Google News Germany", "category": "War"},
    {"url": "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-IN&gl=IN&ceid=IN:en", "source": "Google News India", "category": "Financial"},
    {"url": "https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-JP&gl=JP&ceid=JP:en", "source": "Google News Japan", "category": "Technology"},
    # BBC News
    {"url": "https://feeds.bbci.co.uk/news/technology/rss.xml", "source": "BBC News", "category": "Technology"},
    {"url": "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml", "source": "BBC News", "category": "Science"},
    {"url": "https://feeds.bbci.co.uk/sport/rss.xml", "source": "BBC Sport", "category": "Sports"},
    {"url": "https://feeds.bbci.co.uk/news/business/rss.xml", "source": "BBC News", "category": "Business"},
    {"url": "https://feeds.bbci.co.uk/news/politics/rss.xml", "source": "BBC News", "category": "Political"},
    {"url": "https://feeds.bbci.co.uk/news/education/rss.xml", "source": "BBC News", "category": "Educational"},
    # The New York Times
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml", "source": "The New York Times", "category": "Technology"},
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Science.xml", "source": "The New York Times", "category": "Science"},
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Sports.xml", "source": "The New York Times", "category": "Sports"},
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml", "source": "The New York Times", "category": "Business"},
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Economy.xml", "source": "The New York Times", "category": "Financial"},
]

# ==================== SESSION ====================
session = requests.Session()
session.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
})

ARTICLES = []
SEEN_URLS = set()
SEEN_TITLES = set()

# ==================== HELPERS ====================
def normalize_title(title: str) -> str:
    return re.sub(r"\W+", "", (title or "").lower())[:80]

def word_count(text: str) -> int:
    return len(re.findall(r"\b\w+\b", text or ""))

def resolve_google_news_url(link: str) -> str:
    """Google News RSS links are base64 protobuf redirects. Resolve to publisher URL."""
    if "news.google.com" not in link:
        return link

    # Try HTTP redirect first (works with rotated encoding)
    try:
        resp = session.get(link, allow_redirects=True, timeout=15)
        final_url = resp.url
        if final_url and "news.google.com" not in final_url:
            return final_url
    except Exception:
        pass

    # Fallback: attempt base64 decode of CBMi payload
    try:
        m = re.search(r"/articles/([^?]+)", link)
        if m:
            raw = base64.urlsafe_b64decode(m.group(1) + "==")
            found = re.search(rb"https?://[\x20-\x7e]+", raw)
            if found:
                return found.group(0).decode("utf-8", "ignore")
    except Exception:
        pass

    return link

def cloak_url(url: str) -> str:
    if not CLOAK_LINK:
        return url
    sep = "&" if "?" in CLOAK_LINK else "?"
    return f"{CLOAK_LINK}{sep}url={quote(url, safe='')}"

# ==================== ARTICLE EXTRACTION ====================
def fetch_with_newspaper(url: str):
    try:
        article = Article(url, language="en", headers=session.headers)
        article.download()
        article.parse()
        content = (article.text or "").strip()
        image = article.top_image or ""
        description = (article.meta_description or "").strip()
        if not description and content:
            description = content[:200] + "..."
        return content, image, description
    except Exception as e:
        print(f"   Newspaper extraction failed: {e}")
        return "", "", ""

def fetch_with_bs4_fallback(url: str):
    try:
        resp = session.get(url, timeout=15)
        if resp.status_code != 200:
            return "", "", ""
        soup = BeautifulSoup(resp.text, "lxml")
        for tag in soup(["script", "style", "nav", "header", "footer", "aside", "noscript", "iframe"]):
            tag.decompose()

        description = ""
        og_desc = soup.find("meta", property="og:description")
        if og_desc and og_desc.get("content"):
            description = og_desc["content"].strip()
        else:
            meta_desc = soup.find("meta", attrs={"name": "description"})
            if meta_desc and meta_desc.get("content"):
                description = meta_desc["content"].strip()

        content = ""
        selectors = ["article", "main", ".article-body", ".story-body", ".post-content", ".entry-content", ".content"]
        for sel in selectors:
            el = soup.select_one(sel)
            if el:
                paragraphs = el.find_all("p")
                raw = " ".join(p.get_text(" ", strip=True) for p in paragraphs)
                if len(raw) > 200:
                    content = raw
                    break

        if not content:
            paragraphs = soup.find_all("p")
            raw = " ".join(p.get_text(" ", strip=True) for p in paragraphs)
            if len(raw) > 200:
                content = raw

        image = ""
        og_img = soup.find("meta", property="og:image")
        if og_img and og_img.get("content"):
            image = og_img["content"].strip()
        else:
            for img in soup.find_all("img"):
                src = img.get("src") or img.get("data-src") or ""
                if src.startswith("http") and "logo" not in src.lower() and "icon" not in src.lower():
                    image = src
                    break

        return content, image, description
    except Exception as e:
        print(f"   BS4 fallback failed: {e}")
        return "", "", ""

def fetch_article_content_and_image(url: str):
    print(f"📰 Extracting: {url[:75]}...")
    content, image, description = fetch_with_newspaper(url)
    if not content or len(content) < 150:
        content, image, description = fetch_with_bs4_fallback(url)
    return content, image, description

# ==================== AI GENERATION (900+ WORDS) ====================
def build_prompt(title: str, context: str) -> str:
    return f"""Write a comprehensive, original news article of at least 900 words based on the following context.

**Title:** {title}
**Source Context:** {context[:1800]}

**Requirements:**
- Write in a neutral, professional journalistic tone.
- Include 3-4 clear subheadings formatted as markdown "## Subheading".
- Provide analysis, background, implications, and a conclusion/outlook.
- Do NOT include placeholders like "[...]" or "Read more at the source".
- Do NOT copy sentences verbatim; synthesize and expand on the facts.
- Minimum length: 900 words.
"""

def call_chat_completions(url: str, headers: dict, model: str, prompt: str, max_tokens: int = 3000):
    try:
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": 0.7,
        }
        resp = requests.post(url, json=payload, headers=headers, timeout=45)
        if resp.status_code == 200:
            data = resp.json()
            return data["choices"][0]["message"]["content"]
        print(f"   Provider HTTP {resp.status_code}: {resp.text[:150]}")
    except Exception as e:
        print(f"   Provider error ({url}): {e}")
    return None

def summarize_with_gemini(title: str, context: str):
    if not GEMINI_KEY:
        return None
    prompt = build_prompt(title, context)
    models = ["gemini-1.5-flash", "gemini-2.0-flash", "gemini-flash-latest"]
    for model in models:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_KEY}"
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"maxOutputTokens": 3000, "temperature": 0.7},
            }
            resp = requests.post(url, json=payload, timeout=45)
            if resp.status_code == 200:
                data = resp.json()
                text = data["candidates"][0]["content"]["parts"][0]["text"]
                if text:
                    return text
            else:
                print(f"   Gemini ({model}) HTTP {resp.status_code}")
        except Exception as e:
            print(f"   Gemini error ({model}): {e}")
    return None

def summarize_with_zenmux(title: str, context: str):
    if not ZENMUX_KEY:
        return None
    headers = {"Authorization": f"Bearer {ZENMUX_KEY}", "Content-Type": "application/json"}
    return call_chat_completions(
        "https://zenmux.ai/api/v1/chat/completions",
        headers,
        "openai/gpt-4o-mini",
        build_prompt(title, context),
    )

def summarize_with_openrouter(title: str, context: str):
    if not OPENROUTER_KEY:
        return None
    headers = {
        "Authorization": f"Bearer {OPENROUTER_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": SITE_URL,
        "X-Title": SITE_NAME,
    }
    return call_chat_completions(
        "https://openrouter.ai/api/v1/chat/completions",
        headers,
        "openai/gpt-4o-mini",
        build_prompt(title, context),
    )

def summarize_with_bazaar(title: str, context: str):
    if not BAZAAR_KEY:
        return None
    headers = {"Authorization": f"Bearer {BAZAAR_KEY}", "Content-Type": "application/json"}
    return call_chat_completions(
        "https://api.bazaarlink.ai/v1/chat/completions",
        headers,
        "gpt-4o-mini",
        build_prompt(title, context),
    )

def summarize_with_ai_native(title: str, context: str):
    if not AI_NATIVE_KEY:
        return None
    headers = {"Authorization": f"Bearer {AI_NATIVE_KEY}", "Content-Type": "application/json"}
    return call_chat_completions(
        "https://api.ainative.studio/api/v1/chat/completions",
        headers,
        "gpt-4",
        build_prompt(title, context),
    )

def summarize_with_openai(title: str, context: str):
    if not OPENAI_KEY:
        return None
    headers = {"Authorization": f"Bearer {OPENAI_KEY}", "Content-Type": "application/json"}
    return call_chat_completions(
        "https://api.openai.com/v1/chat/completions",
        headers,
        "gpt-4o-mini",
        build_prompt(title, context),
    )

def generate_ai_content(title: str, content: str, description: str):
    if content and len(content) > 150:
        context_text = content[:2000]
    elif description and len(description) > 50:
        context_text = description
    else:
        context_text = f"Title: {title}. No detailed context available."

    providers = [
        ("Gemini", summarize_with_gemini),
        ("ZenMux", summarize_with_zenmux),
        ("OpenRouter", summarize_with_openrouter),
        ("Bazaar", summarize_with_bazaar),
        ("AI Native", summarize_with_ai_native),
        ("OpenAI", summarize_with_openai),
    ]

    for name, fn in providers:
        result = fn(title, context_text)
        if result and word_count(result) >= CONFIG["min_word_count"]:
            print(f"   ✅ Generated {word_count(result)} words via {name}")
            return result.strip(), name

    # Second pass: accept shorter AI result if nothing met 900 words
    for name, fn in providers:
        result = fn(title, context_text)
        if result and len(result) > 500:
            print(f"   ⚠️ Accepted {word_count(result)} words via {name} (below target)")
            return result.strip(), name

    # Final fallback: scraped content or summary
    if content and len(content) > 200:
        return content.strip(), "Scraped Source"
    if description and len(description) > 50:
        return f"{title}\n\n{description}", "RSS Summary"
    return f"{title}\n\nThis article covers recent developments. Check the original source for full details.", "Fallback"

# ==================== FEED FETCHING ====================
@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=8))
def fetch_feed(url: str):
    resp = session.get(url, timeout=30)
    resp.raise_for_status()
    return feedparser.parse(resp.text)

def process_feed(feed_config: dict):
    url = feed_config["url"]
    source = feed_config["source"]
    category = feed_config["category"]

    print(f"\n📡 Fetching feed: {source} - {category}")
    try:
        feed = fetch_feed(url)
    except Exception as e:
        print(f"   ❌ Failed to fetch {source}: {e}")
        return

    entries = getattr(feed, "entries", []) or []
    if not entries:
        print(f"   ⚠️ No entries found for {source} ({category})")
        return

    for entry in entries[: CONFIG["max_entries_per_feed"]]:
        raw_link = entry.get("link", "")
        title = (entry.get("title", "") or "").strip()
        published = entry.get("published", "") or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        rss_summary = entry.get("summary", "") or ""

        if not raw_link or not title:
            continue

        link = resolve_google_news_url(raw_link)
        norm_title = normalize_title(title)

        if link in SEEN_URLS or (norm_title and norm_title in SEEN_TITLES):
            continue
        SEEN_URLS.add(link)
        if norm_title:
            SEEN_TITLES.add(norm_title)

        article_id = hashlib.md5(link.encode("utf-8")).hexdigest()[:12]

        content, image, description = fetch_article_content_and_image(link)
        context_for_ai = content if len(content) > 200 else (rss_summary or title)
        description_for_ai = description or rss_summary

        ai_article, generator = generate_ai_content(title, context_for_ai, description_for_ai)

        short_summary = (description_for_ai or ai_article)[:220].strip()
        if len(short_summary) >= 215:
            short_summary = short_summary.rsplit(" ", 1)[0] + "..."

        outbound_link = cloak_url(link)
        local_url = f"{SITE_URL}/articles/{article_id}.html"

        ARTICLES.append({
            "id": article_id,
            "title": title,
            "link": link,
            "outbound_link": outbound_link,
            "local_url": local_url,
            "source": source,
            "category": category,
            "published": published,
            "summary": short_summary,
            "content": ai_article,
            "image": image,
            "generator": generator,
            "word_count": word_count(ai_article),
            "created_iso": datetime.now(timezone.utc).isoformat(),
        })
        print(f"   ✅ Saved [{category}] {title[:70]}... ({word_count(ai_article)} words)")

# ==================== MARKDOWN-TO-HTML FOR ARTICLE BODY ====================
def render_article_body(markdown_text: str) -> str:
    lines = (markdown_text or "").splitlines()
    html_parts = []
    in_list = False

    for line in lines:
        s = line.strip()
        if not s:
            if in_list:
                html_parts.append("</ul>")
                in_list = False
            continue

        if s.startswith("### "):
            if in_list:
                html_parts.append("</ul>")
                in_list = False
            html_parts.append(f"<h3>{html.escape(s[4:])}</h3>")
        elif s.startswith("## "):
            if in_list:
                html_parts.append("</ul>")
                in_list = False
            html_parts.append(f"<h2>{html.escape(s[3:])}</h2>")
        elif s.startswith("# "):
            if in_list:
                html_parts.append("</ul>")
                in_list = False
            html_parts.append(f"<h2>{html.escape(s[2:])}</h2>")
        elif s.startswith("- ") or s.startswith("* "):
            if not in_list:
                html_parts.append("<ul>")
                in_list = True
            html_parts.append(f"<li>{html.escape(s[2:])}</li>")
        else:
            if in_list:
                html_parts.append("</ul>")
                in_list = False
            safe = html.escape(s)
            safe = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", safe)
            html_parts.append(f"<p>{safe}</p>")

    if in_list:
        html_parts.append("</ul>")
    return "\n".join(html_parts)

# ==================== STATIC SITE GENERATION ====================
BASE_CSS = """
:root{--bg:#0f172a;--card:#1e293b;--text:#f1f5f9;--muted:#94a3b8;--accent:#38bdf8;--border:#334155}
*{box-sizing:border-box}
body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--text);line-height:1.65}
a{color:var(--a
