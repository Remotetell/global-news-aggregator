import os, json, hashlib, feedparser, requests, time, re
from datetime import datetime
from tenacity import retry, stop_after_attempt, wait_exponential
from jinja2 import Environment, FileSystemLoader
from bs4 import BeautifulSoup
import concurrent.futures
from newspaper import Article
import tldextract
import openai
from gnews import GNews

# ==================== LOAD CONFIG ====================
with open('config.json', 'r') as f:
    CONFIG = json.load(f)

# ==================== LOAD API KEYS ====================
GEMINI_KEY = os.getenv('GEMINI_API_KEY', '')
ZENMUX_KEY = os.getenv('ZENMUX_API_KEY', '')
AI_NATIVE_KEY = os.getenv('AI_NATIVE_API_KEY', '')
BAZAAR_KEY = os.getenv('BAZAAR_API_KEY', '')
OPENROUTER_KEY = os.getenv('OPENROUTER_API_KEY', '')
OPENAI_KEY = os.getenv('OPENAI_API_KEY', '')

print(f"🔑 APIs loaded: Gemini={bool(GEMINI_KEY)}, ZenMux={bool(ZENMUX_KEY)}, "
      f"OpenRouter={bool(OPENROUTER_KEY)}, Bazaar={bool(BAZAAR_KEY)}, AI Native={bool(AI_NATIVE_KEY)}, OpenAI={bool(OPENAI_KEY)}")

CLOAK_LINK = CONFIG.get('cloak_direct_link', CONFIG.get('exit_direct_link', '#'))

ARTICLES = []

# ==================== FEED DEFINITIONS ====================
FEEDS = [
    {"url": "http://feeds.bbci.co.uk/news/technology/rss.xml", "source": "BBC News", "category": "Technology"},
    {"url": "http://feeds.bbci.co.uk/news/science_and_environment/rss.xml", "source": "BBC News", "category": "Science"},
    {"url": "http://feeds.bbci.co.uk/sport/rss.xml", "source": "BBC Sport", "category": "Sports"},
    {"url": "http://feeds.bbci.co.uk/sport/0/football/rss.xml", "source": "BBC Sport", "category": "Sports"},
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml", "source": "The New York Times", "category": "Technology"},
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Science.xml", "source": "The New York Times", "category": "Science"},
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Sports.xml", "source": "The New York Times", "category": "Sports"},
]

COUNTRIES = ['GL']
COUNTRY_NAMES = {'GL': 'Global'}

# ==================== SESSION WITH COOKIES & HEADERS ====================
session = requests.Session()
session.headers.update({
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.5',
    'Accept-Encoding': 'gzip, deflate, br',
    'DNT': '1',
    'Connection': 'keep-alive',
    'Upgrade-Insecure-Requests': '1',
})

# ==================== ARTICLE EXTRACTION ====================
def fetch_with_newspaper(url):
    try:
        article = Article(url, language='en', headers=session.headers)
        article.download()
        article.parse()
        article.nlp()
        content = article.text
        image = article.top_image
        description = article.meta_description
        if not description and content:
            description = content[:200] + "..."
        return content, image, description
    except Exception as e:
        print(f"Newspaper extraction failed: {e}")
        return None, None, None

def fetch_with_bs4_fallback(url):
    try:
        resp = session.get(url, timeout=15)
        if resp.status_code != 200:
            return None, None, None
        soup = BeautifulSoup(resp.text, 'lxml')
        for tag in soup(['script', 'style', 'nav', 'header', 'footer', 'aside', 'noscript', 'iframe']):
            tag.decompose()
        description = None
        og_desc = soup.find('meta', property='og:description')
        if og_desc and og_desc.get('content'):
            description = og_desc.get('content')
        else:
            meta_desc = soup.find('meta', attrs={'name': 'description'})
            if meta_desc and meta_desc.get('content'):
                description = meta_desc.get('content')
        content = None
        selectors = ['article', 'main', '.article-body', '.story-body', '.post-content', '.entry-content', '.content']
        for selector in selectors:
            element = soup.select_one(selector)
            if element:
                paragraphs = element.find_all('p')
                raw = ' '.join([p.get_text(strip=True) for p in paragraphs])
                if len(raw) > 200:
                    content = raw
                    break
        if not content:
            paragraphs = soup.find_all('p')
            raw = ' '.join([p.get_text(strip=True) for p in paragraphs])
            if len(raw) > 200:
                content = raw
        image = None
        og_image = soup.find('meta', property='og:image')
        if og_image and og_image.get('content'):
            image = og_image.get('content')
        else:
            for img in soup.find_all('img'):
                src = img.get('src') or img.get('data-src')
                if src and src.startswith('http') and 'logo' not in src.lower() and 'icon' not in src.lower():
                    image = src
                    break
        return content, image, description
    except Exception as e:
        print(f"BS4 fallback failed: {e}")
        return None, None, None

def fetch_article_content_and_image(url):
    print(f"📰 Extracting: {url[:60]}...")
    content, image, description = fetch_with_newspaper(url)
    if not content or len(content) < 100:
        print(f"   Newspaper returned empty, trying BS4 fallback...")
        content, image, description = fetch_with_bs4_fallback(url)
    # If still nothing, try one more time with a different UA
    if not content or len(content) < 50:
        session.headers.update({'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36'})
        content, image, description = fetch_with_bs4_fallback(url)
        session.headers.update({'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'})  # reset
    return content, image, description

# ==================== AI CONTENT GENERATION ====================
def generate_ai_content(title, content, description, url):
    # Build a rich context
    if content and len(content) > 150:
        context_text = content[:1500]
    elif description and len(description) > 50:
        context_text = description
    else:
        context_text = f"Title: {title}. No detailed description available."

    # Try each AI API to generate a full article (≥300 words)
    for api_call in [summarize_with_gemini, summarize_with_zenmux, summarize_with_openrouter,
                     summarize_with_bazaar, summarize_with_ai_native, summarize_with_openai]:
        result = api_call(title, context_text)
        if result and len(result) > 200:
            return result

    # Ultimate fallback: expand the description/title into a few paragraphs
    if description and len(description) > 50:
        return f"{title}\n\n{description}\n\nFor more in-depth coverage, visit the original source."
    else:
        return f"{title}\n\nThis article covers the latest developments on this topic. Stay tuned for updates."

def summarize_with_gemini(title, context):
    if not GEMINI_KEY:
        return None
    try:
        prompt = f"""Write a well-structured, SEO-optimized news article of at least 300 words based on the following context.

**Title:** {title}
**Context:** {context[:1000]}

**Requirements:**
- Provide original analysis and additional insights beyond the context.
- Use a neutral journalistic tone.
- Include subheadings (use **bold** for subheadings) to break up the text.
- Add a brief conclusion.
- Do NOT include placeholders like "[...]" or "Read the full article at the source".

**Output Format:** 
- Start with an engaging lead paragraph.
- Follow with 2-3 body paragraphs.
- End with a conclusion or outlook.
"""

        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-latest:generateContent?key={GEMINI_KEY}"
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        resp = requests.post(url, json=payload, timeout=20)
        if resp.status_code == 200:
            return resp.json()['candidates'][0]['content']['parts'][0]['text']
    except Exception as e:
        print(f"Gemini error: {e}")
    return None

def summarize_with_zenmux(title, context):
    if not ZENMUX_KEY:
        return None
    try:
        prompt = f"Write a 300+ word news article based on this: Title: {title}. Context: {context[:800]}. Write in journalistic style, no placeholders."
        url = "https://zenmux.ai/api/v1/chat/completions"
        headers = {"Authorization": f"Bearer {ZENMUX_KEY}", "Content-Type": "application/json"}
        payload = {
            "model": "openai/gpt-4o-mini",
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 600
        }
        resp = requests.post(url, json=payload, headers=headers, timeout=20)
        if resp.status_code == 200:
            return resp.json()['choices'][0]['message']['content']
    except Exception as e:
        print(f"ZenMux error: {e}")
    return None

def summarize_with_openrouter(title, context):
    if not OPENROUTER_KEY:
        return None
    try:
        prompt = f"Write a 300+ word news article based on this: Title: {title}. Context: {context[:800]}. Journalistic style, no placeholders."
        url = "https://openrouter.ai/api/v1/chat/completions"
        headers = {"Authorization": f"Bearer {OPENROUTER_KEY}", "Content-Type": "application/json"}
        payload = {
            "model": "openai/gpt-4o-mini",
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 600
        }
        resp = requests.post(url, json=payload, headers=headers, timeout=20)
        if resp.status_code == 200:
            return resp.json()['choices'][0]['message']['content']
    except Exception as e:
        print(f"OpenRouter error: {e}")
    return None

def summarize_with_bazaar(title, context):
    if not BAZAAR_KEY:
        return None
    try:
        prompt = f"Write a 300+ word news article based on this: Title: {title}. Context: {context[:800]}. Journalistic style, no placeholders."
        url = "https://api.bazaarlink.ai/v1/chat/completions"
        headers = {"Authorization": f"Bearer {BAZAAR_KEY}", "Content-Type": "application/json"}
        payload = {
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 600
        }
        resp = requests.post(url, json=payload, headers=headers, timeout=20)
        if resp.status_code == 200:
            return resp.json()['choices'][0]['message']['content']
    except Exception as e:
        print(f"Bazaar error: {e}")
    return None

def summarize_with_ai_native(title, context):
    if not AI_NATIVE_KEY:
        return None
    try:
        prompt = f"Write a 300+ word news article based on this: Title: {title}. Context: {context[:800]}. Journalistic style, no placeholders."
        url = "https://api.ainative.studio/api/v1/chat/completions"
        headers = {"Authorization": f"Bearer {AI_NATIVE_KEY}", "Content-Type": "application/json"}
        payload = {
            "model": "gpt-4",
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 600
        }
        resp = requests.post(url, json=payload, headers=headers, timeout=20)
        if resp.status_code == 200:
            return resp.json()['choices'][0]['message']['content']
    except Exception as e:
        print(f"AI Native error: {e}")
    return None

def summarize_with_openai(title, context):
    if not OPENAI_KEY:
        return None
    try:
        openai.api_key = OPENAI_KEY
        prompt = f"Write a 300+ word news article based on this: Title: {title}. Context: {context[:800]}. Journalistic style, no placeholders."
        response = openai.ChatCompletion.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=600
        )
        return response.choices[0].message.content
    except Exception as e:
        print(f"OpenAI error: {e}")
    return None

def get_short_summary(title, content, description):
    # This is for the card preview (short)
    if description and len(description) > 50:
        return description[:200] + "..."
    elif content and len(content) > 50:
        return content[:200] + "..."
    else:
        return f"Latest news on {title}."

# ==================== FEED FETCHING ====================
@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
def fetch_feed(url):
    resp = session.get(url, timeout=30)
    resp.raise_for_status()
    return feedparser.parse(resp.text)

def cloak_url(url):
    return CLOAK_LINK + "&url=" + requests.utils.quote(url, safe='')

def process_feed(feed_config):
    url = feed_config['url']
    source = feed_config['source']
    category = feed_config['category']
    
    print(f"📡 Fetching feed: {source} - {category}")
    try:
        feed = fetch_feed(url)
        if not feed or len(feed.entries) == 0:
            print(f"   ⚠️ No entries found for {source} {category}")
            return
        
        count = 0
        for entry in feed.entries[:10]:
            link = entry.link
            title = entry.title
            published = getattr(entry, 'published', 'Just now')
            rss_summary = entry.summary if hasattr(entry, 'summary') else ''
            
            if not link:
                continue
            
            article_id = hashlib.md5(link.encode()).hexdigest()
            if any(a['id'] == article_id for a in ARTICLES):
                continue
            
            # Try to scrape full content
            content, image, description = fetch_article_content_and_image(link)
            
            # If scraping failed or content is too short, use RSS summary + title as context
            if not content or len(content) < 200:
                print(f"   Scraped content too short, using RSS summary for AI generation...")
                context_text = rss_summary if rss_summary else title
                # We'll pass this to AI for full article generation
                # We don't store this as final content yet
                raw_content = None
            else:
                # We have decent scraped content; we can still let AI rewrite/expand it
                raw_content = content
            
            # Now generate AI article content (always)
            # If we have scraped content, use it as context; else use RSS summary
            context_for_ai = raw_content if raw_content and len(raw_content) > 200 else (rss_summary or title)
            ai_article = generate_ai_content(title, context_for_ai, description or rss_summary, link)
            
            # If AI generation returned something too short, use fallback
            if not ai_article or len(ai_article) < 100:
                if raw_content and len(raw_content) > 100:
                    ai_article = raw_content
                else:
                    ai_article = f"{title}\n\n{rss_summary}\n\nFor more details, visit the original source."
            
            # Short summary for card preview
            short_summary = get_short_summary(title, ai_article, description or rss_summary)
            
            cloaked_url = cloak_url(link)
            
            ARTICLES.append({
                'id': article_id,
                'title': title,
                'link': link,
                'cloaked_link': cloaked_url,
                'source': source,
                'published': published,
                'country': 'GL',
                'summary': short_summary,
                'content': ai_article,
                'description': description or rss_summary or short_summary,
                'category': category,
                'image': image or ''
            })
            count += 1
            print(f"   ✅ Article: {title[:50]}... (Content length: {len(ai_article)} chars)")
        print(f"✅ {source} - {category} ({count} articles)")
    except Exception as e:
        print(f"❌ {source} - {category} failed: {e}")

# ==================== SITE BUILDER ====================
def build_site():
    env = Environment(loader=FileSystemLoader('templates'))
    os.makedirs('dist', exist_ok=True)
    
    categories = sorted(set(a['category'] for a in ARTICLES)) if ARTICLES else ['Technology', 'Science', 'Sports']
    
    context = {
        'articles': ARTICLES,
        'categories': categories,
        'countries': COUNTRIES,
        'country_names': COUNTRY_NAMES,
        'ads': CONFIG.get('ads', {}),
        'ga_header': CONFIG.get('google_analytics', {}).get('header', ''),
        'ga_body': CONFIG.get('google_analytics', {}).get('body', ''),
        'search_console': CONFIG.get('google_search_console', ''),
        'mondiad_meta': CONFIG.get('mondiad_meta', ''),
        'exit_link': CONFIG.get('exit_direct_link', '#'),
        'cloak_link': CLOAK_LINK,
        'adsterra_social': CONFIG.get('ads', {}).get('adsterra', {}).get('social_bar', ''),
        'adsterra_728': CONFIG.get('ads', {}).get('adsterra', {}).get('banner_728x90', ''),
        'adsterra_468': CONFIG.get('ads', {}).get('adsterra', {}).get('banner_468x60', ''),
        'adsterra_320': CONFIG.get('ads', {}).get('adsterra', {}).get('banner_320x50', ''),
        'adsterra_native': CONFIG.get('ads', {}).get('adsterra', {}).get('native_banner', ''),
        'aads_sticky': CONFIG.get('ads', {}).get('aads', {}).get('sticky_header', '')
    }

    # Homepage
    with open('dist/index.html', 'w') as f:
        f.write(env.get_template('base.html').render(**context))

    # Article pages
    os.makedirs('dist/article', exist_ok=True)
    for a in ARTICLES:
        article_context = context.copy()
        article_context['article'] = a
        with open(f'dist/article/{a["id"]}.html', 'w') as f:
            f.write(env.get_template('article.html').render(**article_context))

    # About & Privacy
    for page in ['about', 'privacy']:
        with open(f'dist/{page}.html', 'w') as f:
            f.write(env.get_template(f'{page}.html').render(**context))

    # robots.txt – ensure sitemap is referenced
    with open('dist/robots.txt', 'w') as f:
        f.write("User-agent: *\nAllow: /\nSitemap: https://global-news-aggregator.pages.dev/sitemap.xml")

    # Sitemap
    sitemap = '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    base_url = 'https://global-news-aggregator.pages.dev'
    for a in ARTICLES:
        sitemap += f'<url><loc>{base_url}/article/{a["id"]}.html</loc><lastmod>{datetime.now().strftime("%Y-%m-%d")}</lastmod></url>\n'
    sitemap += '</urlset>'
    with open('dist/sitemap.xml', 'w') as f:
        f.write(sitemap)

    # Also add sitemap link to homepage head (optional)
    # We can add a <link> in base.html, but it's already in robots.txt.

    print(f"✅ Site built! {len(ARTICLES)} articles across {len(categories)} categories")
    print(f"   Sitemap: {base_url}/sitemap.xml")

    # Optional: Ping Google to recrawl sitemap
    try:
        ping_url = f"https://www.google.com/ping?sitemap={base_url}/sitemap.xml"
        requests.get(ping_url, timeout=5)
        print("   ✅ Pinged Google about new sitemap.")
    except:
        pass

if __name__ == "__main__":
    print("🚀 Starting Global News Pipeline with Targeted Feeds (BBC & NYT)...")
    for feed in FEEDS:
        process_feed(feed)
    build_site()
