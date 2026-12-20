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
from google.oauth2 import service_account
from google.auth.transport.requests import AuthorizedSession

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
GOOGLE_INDEXING_CREDENTIALS = os.getenv('GOOGLE_INDEXING_CREDENTIALS', '')  # JSON string

print(f"🔑 APIs loaded: Gemini={bool(GEMINI_KEY)}, ZenMux={bool(ZENMUX_KEY)}, "
      f"OpenRouter={bool(OPENROUTER_KEY)}, Bazaar={bool(BAZAAR_KEY)}, AI Native={bool(AI_NATIVE_KEY)}, OpenAI={bool(OPENAI_KEY)}")

CLOAK_LINK = CONFIG.get('cloak_direct_link', CONFIG.get('exit_direct_link', '#'))
SITE_URL = 'https://global-news-aggregator.pages.dev'

ARTICLES = []

# ==================== FEEDS ====================
FEEDS = [
    # Google News (Tier-1 countries)
    {"url": "https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-US&gl=US&ceid=US:en", "source": "Google News US", "category": "Technology"},
    {"url": "https://news.google.com/rss/headlines/section/topic/SPORTS?hl=en-GB&gl=GB&ceid=GB:en", "source": "Google News UK", "category": "Sports"},
    {"url": "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-CA&gl=CA&ceid=CA:en", "source": "Google News Canada", "category": "Business"},
    {"url": "https://news.google.com/rss/headlines/section/topic/NATION?hl=en-AU&gl=AU&ceid=AU:en", "source": "Google News Australia", "category": "Politics"},
    {"url": "https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-DE&gl=DE&ceid=DE:en", "source": "Google News Germany", "category": "War"},
    {"url": "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-IN&gl=IN&ceid=IN:en", "source": "Google News India", "category": "Financial"},
    {"url": "https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-JP&gl=JP&ceid=JP:en", "source": "Google News Japan", "category": "Technology"},
    # BBC
    {"url": "https://feeds.bbci.co.uk/news/technology/rss.xml", "source": "BBC News", "category": "Technology"},
    {"url": "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml", "source": "BBC News", "category": "Science"},
    {"url": "https://feeds.bbci.co.uk/sport/rss.xml", "source": "BBC Sport", "category": "Sports"},
    {"url": "https://feeds.bbci.co.uk/news/business/rss.xml", "source": "BBC News", "category": "Business"},
    {"url": "https://feeds.bbci.co.uk/news/politics/rss.xml", "source": "BBC News", "category": "Politics"},
    {"url": "https://feeds.bbci.co.uk/news/education/rss.xml", "source": "BBC News", "category": "Educational"},
    # NYT
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml", "source": "The New York Times", "category": "Technology"},
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Science.xml", "source": "The New York Times", "category": "Science"},
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Sports.xml", "source": "The New York Times", "category": "Sports"},
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml", "source": "The New York Times", "category": "Business"},
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Economy.xml", "source": "The New York Times", "category": "Financial"},
]

COUNTRIES = ['GL']
COUNTRY_NAMES = {'GL': 'Global'}

# ==================== SESSION ====================
session = requests.Session()
session.headers.update({
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.5',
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
    return content, image, description

# ==================== AI CONTENT GENERATION (900 WORDS) ====================
def generate_ai_content(title, content, description, url):
    if content and len(content) > 150:
        context_text = content[:2000]
    elif description and len(description) > 50:
        context_text = description
    else:
        context_text = f"Title: {title}. No detailed description available."

    for api_call in [summarize_with_gemini, summarize_with_zenmux, summarize_with_openrouter,
                     summarize_with_bazaar, summarize_with_ai_native, summarize_with_openai]:
        result = api_call(title, context_text)
        if result and len(result) > 500:  # Accept only substantial content
            return result

    # Fallback: expand using description + content
    if content and len(content) > 200:
        return content
    elif description and len(description) > 50:
        return f"{title}\n\n{description}\n\nFor more in-depth coverage, visit the original source."
    else:
        return f"{title}\n\nThis article covers the latest developments on this topic. Stay tuned for updates."

def call_ai_api(prompt, api_func):
    """Generic AI API caller with retry logic"""
    for attempt in range(2):
        try:
            result = api_func(prompt)
            if result and len(result) > 500:
                return result
        except Exception as e:
            print(f"   API attempt {attempt+1} failed: {e}")
            time.sleep(2)
    return None

def summarize_with_gemini(title, context):
    if not GEMINI_KEY:
        return None
    prompt = f"""Write a comprehensive, original news article of at least 900 words based on the following context.

**Title:** {title}
**Context:** {context[:1500]}

**Requirements:**
- Provide original analysis and additional insights beyond the context.
- Use a neutral, professional journalistic tone.
- Include 3-4 subheadings (use **bold** for subheadings).
- Add a brief conclusion and outlook.
- Minimum 900 words.
- Do NOT include placeholders like "[...]" or "Read the full article at the source".
- Cite specific details (dates, locations, named entities) where available.

**Output Format:** 
- Lead paragraph (who, what, when, where)
- Body paragraphs with analysis
- Conclusion/outlook
"""
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-latest:generateContent?key={GEMINI_KEY}"
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        resp = requests.post(url, json=payload, timeout=30)
        if resp.status_code == 200:
            return resp.json()['candidates'][0]['content']['parts'][0]['text']
    except Exception as e:
        print(f"Gemini error: {e}")
    return None

def summarize_with_zenmux(title, context):
    if not ZENMUX_KEY:
        return None
    try:
        prompt = f"Write a 900+ word comprehensive news article based on this: Title: {title}. Context: {context[:1200]}. Journalistic style, no placeholders, with subheadings."
        url = "https://zenmux.ai/api/v1/chat/completions"
        headers = {"Authorization": f"Bearer {ZENMUX_KEY}", "Content-Type": "application/json"}
        payload = {"model": "openai/gpt-4o-mini", "messages": [{"role": "user", "content": prompt}], "max_tokens": 2000}
        resp = requests.post(url, json=payload, headers=headers, timeout=30)
        if resp.status_code == 200:
            return resp.json()['choices'][0]['message']['content']
    except Exception as e:
        print(f"ZenMux error: {e}")
    return None

def summarize_with_openrouter(title, context):
    if not OPENROUTER_KEY:
        return None
    try:
        prompt = f"Write a 900+ word comprehensive news article based on this: Title: {title}. Context: {context[:1200]}. Journalistic style, no placeholders, with subheadings."
        url = "https://openrouter.ai/api/v1/chat/completions"
        headers = {"Authorization": f"Bearer {OPENROUTER_KEY}", "Content-Type": "application/json"}
        payload = {"model": "openai/gpt-4o-mini", "messages": [{"role": "user", "content": prompt}], "max_tokens": 2000}
        resp = requests.post(url, json=payload, headers=headers, timeout=30)
        if resp.status_code == 200:
            return resp.json()['choices'][0]['message']['content']
    except Exception as e:
        print(f"OpenRouter error: {e}")
    return None

def summarize_with_bazaar(title, context):
    if not BAZAAR_KEY:
        return None
    try:
        prompt = f"Write a 900+ word comprehensive news article based on this: Title: {title}. Context: {context[:1200]}. Journalistic style, no placeholders, with subheadings."
        url = "https://api.bazaarlink.ai/v1/chat/completions"
        headers = {"Authorization": f"Bearer {BAZAAR_KEY}", "Content-Type": "application/json"}
        payload = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": prompt}], "max_tokens": 2000}
        resp = requests.post(url, json=payload, headers=headers, timeout=30)
        if resp.status_code == 200:
            return resp.json()['choices'][0]['message']['content']
    except Exception as e:
        print(f"Bazaar error: {e}")
    return None

def summarize_with_ai_native(title, context):
    if not AI_NATIVE_KEY:
        return None
    try:
        prompt = f"Write a 900+ word comprehensive news article based on this: Title: {title}. Context: {context[:1200]}. Journalistic style, no placeholders, with subheadings."
        url = "https://api.ainative.studio/api/v1/chat/completions"
        headers = {"Authorization": f"Bearer {AI_NATIVE_KEY}", "Content-Type": "application/json"}
        payload = {"model": "gpt-4", "messages": [{"role": "user", "content": prompt}], "max_tokens": 2000}
        resp = requests.post(url, json=payload, headers=headers, timeout=30)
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
        prompt = f"Write a 900+ word comprehensive news article based on this: Title: {title}. Context: {context[:1200]}. Journalistic style, no placeholders, with subheadings."
        response = openai.ChatCompletion.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=2000
        )
        return response.choices[0].message.content
    except Exception as e:
        print(f"OpenAI error: {e}")
    return None

def get_short_summary(title, content, description):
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
        for entry in feed.entries[:8]:  # Limit per feed
            link = entry.link
            title = entry.title
            published = getattr(entry, 'published', 'Just now')
            rss_summary = entry.summary if hasattr(entry, 'summary') else ''
            
            if not link:
                continue
            
            article_id = hashlib.md5(link.encode()).hexdigest()
            if any(a['id'] == article_id for a in ARTICLES):
                continue
            
            # Scrape full content
            content, image, description = fetch_article_content_and_image(link)
            
            # Build context for AI
            context_for_ai = content if content and len(content) > 200 else (rss_summary or title)
            description_for_ai = description or rss_summary or ''
            
            # Generate 900+ word AI article
            ai_article = generate_ai_content(title, context_for_ai, description_for_ai, link)
            
            if not ai_article or len(ai_article) < 300:
                if content and len(content) > 200:
                    ai_article = content
                else:
                    ai_article = f"{title}\n\n{rss_summary}\n\nFor more details, visit the original source."
            
            short_summary = get_short_summary(title, ai_article, description_for_ai)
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
                'description': description_for_ai or short_summary,
                'category': category,
                'image': image or ''
            })
            count += 1
            print(f"   ✅ Article: {title[:50]}... (Content: {len(ai_article)} chars)")
        print(f"✅ {source} - {category} ({count} articles)")
    except Exception as e:
        print(f"❌ {source} - {category} failed: {e}")

# ==================== GOOGLE INDEXING API ====================
def submit_to_google_indexing(urls):
    """Submit URLs to Google Indexing API using service account credentials"""
    if not GOOGLE_INDEXING_CREDENTIALS:
        print("⚠️ No Google Indexing credentials found. Skipping indexing.")
        return
    
    try:
        # Parse credentials from environment variable (JSON string)
        creds_dict = json.loads(GOOGLE_INDEXING_CREDENTIALS)
        credentials = service_account.Credentials.from_service_account_info(
            creds_dict,
            scopes=['https://www.googleapis.com/auth/indexing']
        )
        
        authed_session = AuthorizedSession(credentials)
        
        endpoint = "https://indexing.googleapis.com/v3/urlNotifications:publish"
        
        success_count = 0
        for url in urls[:50]:  # Limit to 50 per build (quota: 200/day)
            try:
                body = {
                    "url": url,
                    "type": "URL_UPDATED"
                }
                response = authed_session.post(endpoint, json=body, timeout=10)
                if response.status_code == 200:
                    success_count += 1
                    print(f"   ✅ Indexed: {url[:60]}...")
                else:
                    print(f"   ⚠️ Failed to index {url[:60]}: {response.status_code}")
            except Exception as e:
                print(f"   ❌ Error indexing {url[:60]}: {e}")
        
        print(f"✅ Google Indexing: {success_count}/{len(urls[:50])} URLs submitted")
    except Exception as e:
        print(f"❌ Google Indexing API error: {e}")

# ==================== SITE BUILDER ====================
def build_site():
    env = Environment(loader=FileSystemLoader('templates'))
    os.makedirs('dist', exist_ok=True)
    
    categories = sorted(set(a['category'] for a in ARTICLES)) if ARTICLES else ['Technology', 'Science', 'Sports', 'Business', 'Financial', 'Politics', 'War', 'Educational']
    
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
        'adsterra_320': CONFIG.get('ads', {}).get('adsterra', {})
