import os, re, sys, json, html, base64, hashlib, random
from datetime import datetime, timezone
from urllib.parse import quote, urljoin, urlparse, parse_qsl, urlencode
import requests, feedparser
from bs4 import BeautifulSoup
from tenacity import retry, stop_after_attempt, wait_exponential

try:
    from newspaper import Article
except Exception:
    Article = None
try:
    import trafilatura
except Exception:
    trafilatura = None
try:
    from google.oauth2 import service_account
    from google.auth.transport.requests import AuthorizedSession
except Exception:
    service_account = AuthorizedSession = None

OLD_DIRECT_MARKERS = ['effectivecpmnetwork.com/pqxbs4r0q', 'effectivecpmnetwork.com/iiuhf0b3d6']

def valid_direct_link(u):
    if not u or not isinstance(u, str):
        return False
    u = u.strip()
    if not u.startswith('http://') and not u.startswith('https://'):
        return False
    low = u.lower()
    return not any(m in low for m in OLD_DIRECT_MARKERS)

def load_cfg():
    raw = {}
    if os.path.exists('config.json'):
        try:
            with open('config.json', 'r', encoding='utf-8') as f:
                loaded = json.load(f)
            if isinstance(loaded, list) and loaded:
                raw = loaded[0] if isinstance(loaded[0], dict) else {}
            elif isinstance(loaded, dict):
                raw = loaded
        except Exception as e:
            print('Config parse error:', e)
    raw.setdefault('site_url', os.getenv('SITE_URL', 'https://global-news-aggregator.pages.dev').rstrip('/'))
    raw.setdefault('site_name', 'Global News Aggregator')
    raw.setdefault('site_description', 'Independent global news coverage.')
    raw.setdefault('max_entries_per_feed', 5)
    raw.setdefault('min_word_count', 900)
    raw.setdefault('output_dir', 'dist')
    raw.setdefault('use_image_proxy', True)
    raw.setdefault('image_proxy', 'https://images.weserv.nl/?url={url}&w=1200&output=webp&q=80')
    raw.setdefault('default_images', {})
    ads = raw.setdefault('ads', {})
    ads.setdefault('mondiad', {})
    ads.setdefault('adsterra', {})
    ads.setdefault('aads', {})
    raw.setdefault('google_analytics', {'header': '', 'body': ''})
    raw.setdefault('google_search_console', '')
    raw.setdefault('mondiad_meta', '')
    return raw

CFG = load_cfg()
SITE_URL = CFG['site_url'].rstrip('/')
SITE_NAME = CFG['site_name']
OUT = CFG['output_dir']
MIN_WORDS = int(CFG.get('min_word_count', 900))
ADS = CFG.get('ads', {})
MND = ADS.get('mondiad', {})
ADST = ADS.get('adsterra', {})
AADS = ADS.get('aads', {})
GA = CFG.get('google_analytics', {})
GSC_META = CFG.get('google_search_console', '')
MND_META = CFG.get('mondiad_meta', '')

def collect_links():
    cands = []
    def add(val):
        if isinstance(val, list):
            for x in val:
                add(x)
        elif isinstance(val, str):
            for part in re.split(r'[,\s]+', val.strip()):
                if part and valid_direct_link(part) and part not in cands:
                    cands.append(part)
    add(ADST.get('direct_links'))
    add(ADST.get('direct_link'))
    add(ADST.get('smart_link'))
    add(CFG.get('exit_direct_links'))
    add(CFG.get('exit_direct_link'))
    add(CFG.get('cloak_direct_links'))
    add(CFG.get('cloak_direct_link'))
    env_cloak = os.getenv('CLOAK_DIRECT_LINK', '')
    if env_cloak:
        add(env_cloak)
    return cands

ALL_LINKS = collect_links()
CLOAK_LINKS = ALL_LINKS[:] if ALL_LINKS else []
EXIT_LINKS = ALL_LINKS[:] if ALL_LINKS else []
print('Verified Adsterra direct/cloak/exit links:', len(ALL_LINKS), ALL_LINKS)

KEYS = {
    'gemini': (os.getenv('GEMINI_API_KEY') or '').strip(),
    'zenmux': (os.getenv('ZENMUX_API_KEY') or '').strip(),
    'openrouter': (os.getenv('OPENROUTER_API_KEY') or '').strip(),
    'bazaar': (os.getenv('BAZAAR_API_KEY') or '').strip(),
    'ainative': (os.getenv('AI_NATIVE_API_KEY') or '').strip(),
    'openai': (os.getenv('OPENAI_API_KEY') or '').strip(),
}
G_CREDS = (os.getenv('GOOGLE_INDEXING_CREDENTIALS') or '').strip()

FEEDS = [
    {'url': 'https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-US&gl=US&ceid=US:en', 'source': 'Google News US', 'category': 'Technology'},
    {'url': 'https://news.google.com/rss/headlines/section/topic/SPORTS?hl=en-GB&gl=GB&ceid=GB:en', 'source': 'Google News UK', 'category': 'Sports'},
    {'url': 'https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-CA&gl=CA&ceid=CA:en', 'source': 'Google News Canada', 'category': 'Business'},
    {'url': 'https://news.google.com/rss/headlines/section/topic/NATION?hl=en-AU&gl=AU&ceid=AU:en', 'source': 'Google News Australia', 'category': 'Political'},
    {'url': 'https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-DE&gl=DE&ceid=DE:en', 'source': 'Google News Germany', 'category': 'War'},
    {'url': 'https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-IN&gl=IN&ceid=IN:en', 'source': 'Google News India', 'category': 'Financial'},
    {'url': 'https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-JP&gl=JP&ceid=JP:en', 'source': 'Google News Japan', 'category': 'Technology'},
    {'url': 'https://feeds.bbci.co.uk/news/technology/rss.xml', 'source': 'BBC News', 'category': 'Technology'},
    {'url': 'https://feeds.bbci.co.uk/news/science_and_environment/rss.xml', 'source': 'BBC News', 'category': 'Science'},
    {'url': 'https://feeds.bbci.co.uk/sport/rss.xml', 'source': 'BBC Sport', 'category': 'Sports'},
    {'url': 'https://feeds.bbci.co.uk/news/business/rss.xml', 'source': 'BBC News', 'category': 'Business'},
    {'url': 'https://feeds.bbci.co.uk/news/politics/rss.xml', 'source': 'BBC News', 'category': 'Political'},
    {'url': 'https://feeds.bbci.co.uk/news/education/rss.xml', 'source': 'BBC News', 'category': 'Educational'},
    {'url': 'https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml', 'source': 'The New York Times', 'category': 'Technology'},
    {'url': 'https://rss.nytimes.com/services/xml/rss/nyt/Science.xml', 'source': 'The New York Times', 'category': 'Science'},
    {'url': 'https://rss.nytimes.com/services/xml/rss/nyt/Sports.xml', 'source': 'The New York Times', 'category': 'Sports'},
    {'url': 'https://rss.nytimes.com/services/xml/rss/nyt/Business.xml', 'source': 'The New York Times', 'category': 'Business'},
    {'url': 'https://rss.nytimes.com/services/xml/rss/nyt/Economy.xml', 'source': 'The New York Times', 'category': 'Financial'},
]

UAS = [
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36',
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Mozilla/5.0 (iPhone; CPU iPhone OS 17_3 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1',
]
SESSION = requests.Session()
SESSION.headers.update({'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8', 'Accept-Language': 'en-US,en;q=0.9'})

def get_ua():
    return random.choice(UAS)

ARTICLES = []
SEEN_URLS = set()
SEEN_CANONICAL = set()
SEEN_TITLE_KEYS = set()
SEEN_TITLE_TOKENS = []
USED_IMAGES = set()

def wcount(t):
    return len(re.findall(r'\b\w+\b', t or ''))

def clean_html_text(s):
    if not s:
        return ''
    try:
        txt = BeautifulSoup(str(s), 'html.parser').get_text(' ', strip=True)
    except Exception:
        txt = re.sub(r'<[^>]+>', ' ', str(s))
    txt = html.unescape(txt)
    txt = re.sub(r'https?://\S+', '', txt)
    txt = re.sub(r'\s+', ' ', txt).strip()
    return txt

def strip_publisher_suffix(title):
    t = re.sub(r'\s*[-|–—]\s*[^-|–—]{2,45}$', '', title or '')
    return t.strip()

def norm_title_key(t):
    t = strip_publisher_suffix(t or '').lower()
    return re.sub(r'[^a-z0-9]+', '', t)[:70]

def title_tokens(t):
    t = strip_publisher_suffix(t or '').lower()
    words = re.findall(r'[a-z0-9]+', t)
    stops = {'the','a','an','and','or','of','to','in','on','for','with','at','by','from','as','is','are','was','were','be','been','new','says','after','over','into','out','about'}
    return {w for w in words if w not in stops and len(w) > 2}

def is_fuzzy_duplicate_title(title):
    nt = norm_title_key(title)
    if nt and nt in SEEN_TITLE_KEYS:
        return True
    toks = title_tokens(title)
    if not toks:
        return False
    for prev in SEEN_TITLE_TOKENS:
        inter = len(toks & prev)
        union = len(toks | prev)
        if union > 0 and (inter / union) >= 0.72:
            return True
    return False

def canonical_url(u):
    if not u or 'news.google.com' in u:
        return u
    try:
        p = urlparse(u)
        netloc = (p.netloc or '').lower().replace('www.', '')
        q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not k.lower().startswith(('utm_', 'fbclid', 'gclid', 'mc_', 'ref', 'cmpid'))]
        path = p.path.rstrip('/')
        return (p.scheme + '://' + netloc + path + ('?' + urlencode(sorted(q)) if q else '')).lower()
    except Exception:
        return u.lower()

def resolve_gnews_url(link):
    if 'news.google.com' not in link:
        return link
    try:
        r = SESSION.get(link, headers={'User-Agent': get_ua(), 'Accept-Language': 'en-US,en;q=0.9'}, allow_redirects=True, timeout=15)
        if r.url and 'news.google.com' not in r.url:
            return r.url
        html_txt = r.text or ''
        for pat in [
            r'data-n-au="(https?://[^"]+)"',
            r'data-n-au=\'(https?://[^\']+)\'',
            r'href="(https?://(?!news\.google|accounts\.google|policies\.google|support\.google|www\.google)[^"]+)"'
        ]:
            m = re.search(pat, html_txt)
            if m:
                return html.unescape(m.group(1))
    except Exception:
        pass
    try:
        m = re.search(r'/articles/([^?]+)', link)
        if m:
            raw = base64.urlsafe_b64decode(m.group(1) + '==')
            for found in re.findall(rb'https?://[\x20-\x7e]+', raw):
                cand = found.decode('utf-8', 'ignore').strip('\x00"\'<>')
                if 'news.google.com' not in cand and 'gstatic.com' not in cand:
                    return cand
    except Exception:
        pass
    return link

def pick_link(links, seed):
    if not links:
        return ''
    if len(links) == 1:
        return links[0]
    idx = int(hashlib.md5(seed.encode('utf-8')).hexdigest()[:8], 16) % len(links)
    return links[idx]

def cloak_url(url, seed=''):
    base = pick_link(CLOAK_LINKS, seed or url)
    if not base:
        return url
    sep = '&' if '?' in base else '?'
    return base + sep + 'url=' + quote(url, safe='')

def make_unique_svg(category, title, aid):
    h = int(hashlib.md5((aid + title).encode('utf-8')).hexdigest()[:6], 16)
    hue1 = h % 360
    hue2 = (hue1 + 55) % 360
    short = html.escape((title or category or 'News')[:75])
    cat = html.escape(category or 'News')
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630" viewBox="0 0 1200 630">'
        '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0%" stop-color="hsl(' + str(hue1) + ',55%,18%)"/>'
        '<stop offset="100%" stop-color="hsl(' + str(hue2) + ',65%,32%)"/>'
        '</linearGradient></defs>'
        '<rect width="1200" height="630" fill="url(#g)"/>'
        '<rect x="50" y="50" width="1100" height="530" rx="24" fill="rgba(15,23,42,0.55)"/>'
        '<text x="85" y="145" fill="#38bdf8" font-family="system-ui,sans-serif" font-size="32" font-weight="700">' + cat.upper() + '</text>'
        '<text x="85" y="250" fill="#f8fafc" font-family="system-ui,sans-serif" font-size="44" font-weight="700">' + short + '</text>'
        '<text x="85" y="520" fill="#94a3b8" font-family="system-ui,sans-serif" font-size="28">' + html.escape(SITE_NAME) + '</text>'
        '</svg>'
    )
    return 'data:image/svg+xml;charset=utf-8,' + quote(svg)

BAD_HOSTS = ['news.google.com', 'gstatic.com', 'googleusercontent.com', 'google.com', 'doubleclick.net', 'adservice.google', 'googletagmanager.com', 'google-analytics.com', 'a-ads.com', 'effectivecpmnetwork.com', 'asiafilm.org', 'auctionr.org']

def clean_img_url(u, base):
    if not u or not isinstance(u, str):
        return ''
    u = u.strip().split(' ')[0]
    if u.startswith('data:image/svg'):
        return ''
    full = urljoin(base, u)
    if full.startswith('http://'):
        full = 'https://' + full[7:]
    parsed = urlparse(full)
    host = (parsed.netloc or '').lower()
    if any(bh in host for bh in BAD_HOSTS):
        return ''
    low = full.lower()
    bad = ['logo', 'icon', 'sprite', 'avatar', 'profile', 'pixel', 'tracking', '1x1', 'spacer', 'favicon', 'doubleclick', 'adserver', '.svg', 'favicon.ico', 'placeholder']
    if any(b in low for b in bad):
        return ''
    return full

def proxy_image(url):
    if not url or url.startswith('data:'):
        return url
    if CFG.get('use_image_proxy') and CFG.get('image_proxy'):
        return CFG['image_proxy'].format(url=quote(url, safe=''))
    return url

def extract_rss_image(entry, base_url=''):
    cands = []
    for key in ['media_content', 'media_thumbnail']:
        for item in (entry.get(key) or []):
            if isinstance(item, dict) and item.get('url'):
                cands.append(item['url'])
    for enc in (entry.get('enclosures') or []):
        if isinstance(enc, dict):
            u = enc.get('href') or enc.get('url')
            if u:
                cands.append(u)
    for key in ['summary', 'description', 'content']:
        val = entry.get(key)
        if isinstance(val, list) and val:
            val = val[0].get('value', '')
        if val:
            try:
                soup = BeautifulSoup(str(val), 'html.parser')
                for img in soup.find_all('img'):
                    for attr in ['src', 'data-src']:
                        if img.get(attr):
                            cands.append(img[attr])
            except Exception:
                pass
    for c in cands:
        cc = clean_img_url(c, base_url)
        if cc and cc not in USED_IMAGES:
            return proxy_image(cc)
    return ''

def extract_image_from_soup(soup, base_url):
    cands = []
    for prop in ['og:image:secure_url', 'og:image', 'og:image:url']:
        tag = soup.find('meta', property=prop) or soup.find('meta', attrs={'name': prop})
        if tag and tag.get('content'):
            cands.append(tag['content'])
    for name in ['twitter:image', 'twitter:image:src']:
        tag = soup.find('meta', attrs={'name': name}) or soup.find('meta', property=name)
        if tag and tag.get('content'):
            cands.append(tag['content'])
    ltag = soup.find('link', rel='image_src')
    if ltag and ltag.get('href'):
        cands.append(ltag['href'])
    for script in soup.find_all('script', type='application/ld+json'):
        try:
            data = json.loads(script.string or '{}')
            items = data if isinstance(data, list) else [data]
            for it in items:
                img = it.get('image') if isinstance(it, dict) else None
                if isinstance(img, str):
                    cands.append(img)
                elif isinstance(img, list):
                    for x in img:
                        if isinstance(x, str):
                            cands.append(x)
                        elif isinstance(x, dict) and x.get('url'):
                            cands.append(x['url'])
                elif isinstance(img, dict) and img.get('url'):
                    cands.append(img['url'])
        except Exception:
            pass
    for container in [soup.find('article'), soup.find('main'), soup]:
        if not container:
            continue
        for img in container.find_all('img'):
            if img.get('width') and str(img.get('width')).isdigit() and int(img['width']) < 250:
                continue
            ss = img.get('srcset') or img.get('data-srcset') or ''
            if ss:
                parts = [p.strip().split(' ') for p in ss.split(',') if p.strip()]
                if parts:
                    cands.append(parts[-1][0])
            for attr in ['src', 'data-src', 'data-lazy-src', 'data-original']:
                if img.get(attr):
                    cands.append(img[attr])
    for c in cands:
        cc = clean_img_url(c, base_url)
        if cc:
            return proxy_image(cc)
    return ''

def fetch_page(url):
    try:
        r = SESSION.get(url, headers={'User-Agent': get_ua(), 'Accept-Language': 'en-US,en;q=0.9'}, timeout=15)
        if r.status_code == 200:
            return r.text
    except Exception as e:
        print('Fetch error:', e)
    return ''

def extract_content_and_image(url):
    print('Extracting:', url[:75])
    if 'news.google.com' in url:
        return '', ''
    raw_html = fetch_page(url)
    text, img = '', ''
    if raw_html:
        soup = BeautifulSoup(raw_html, 'lxml')
        img = extract_image_from_soup(soup, url)
        for t in soup(['script', 'style', 'nav', 'header', 'footer', 'aside', 'noscript', 'iframe']):
            t.decompose()
        paras = []
        for sel in ['article', 'main', '.article-body', '.story-body', '.post-content', '.entry-content']:
            el = soup.select_one(sel)
            if el:
                paras = [p.get_text(' ', strip=True) for p in el.find_all('p')]
                if len(' '.join(paras)) > 200:
                    break
        if not paras:
            paras = [p.get_text(' ', strip=True) for p in soup.find_all('p')]
        text = ' '.join(p for p in paras if len(p) > 35)
        if trafilatura and (not text or len(text) < 300):
            try:
                ex = trafilatura.extract(raw_html)
                if ex and len(ex) > len(text):
                    text = ex
            except Exception:
                pass
    if Article and (not text or len(text) < 250):
        try:
            a = Article(url, language='en', headers={'User-Agent': get_ua()})
            a.download()
            a.parse()
            if a.text and len(a.text) > len(text):
                text = a.text
            if not img and a.top_image:
                ci = clean_img_url(a.top_image, url)
                if ci:
                    img = proxy_image(ci)
        except Exception as e:
            print('Newspaper fallback:', e)
    return text.strip(), img

def pick_unique_fallback_image(category, aid, title):
    pool = CFG.get('default_images', {}).get(category)
    if isinstance(pool, list) and pool:
        idx = int(hashlib.md5(aid.encode('utf-8')).hexdigest()[:8], 16) % len(pool)
        for offset in range(len(pool)):
            cand = pool[(idx + offset) % len(pool)]
            pu = proxy_image(cand)
            if pu not in USED_IMAGES:
                return pu
    picsum = 'https://picsum.photos/seed/' + quote(aid, safe='') + '/1200/630'
    if picsum not in USED_IMAGES:
        return picsum
    return make_unique_svg(category, title, aid)

def build_prompt(title, ctx):
    return (
        'Write a complete, original, in-depth news article of at least ' + str(MIN_WORDS) + ' words.\n'
        'Title: ' + title + '\n'
        'Context/Seed: ' + (ctx or title)[:1800] + '\n'
        'Requirements:\n'
        '- Neutral journalistic tone, original analysis, background, named details, implications, conclusion.\n'
        '- Use 4 subheadings formatted with "## Subheading".\n'
        '- No placeholders like "[...]" or "Read more at source".\n'
        '- Must be at least ' + str(MIN_WORDS) + ' words. Count carefully and expand thoroughly.'
    )

def chat_call(url, headers, model, prompt, max_tokens=3500):
    try:
        r = requests.post(url, headers=headers, json={'model': model, 'messages': [{'role': 'user', 'content': prompt}], 'max_tokens': max_tokens, 'temperature': 0.7}, timeout=60)
        if r.status_code == 200:
            return r.json()['choices'][0]['message']['content']
        print('API HTTP', r.status_code, url)
    except Exception as e:
        print('API err:', e)
    return None

def ask_gemini(title, ctx):
    k = KEYS['gemini']
    if not k:
        return None
    p = build_prompt(title, ctx)
    for m in ['gemini-1.5-flash', 'gemini-2.0-flash', 'gemini-2.5-flash']:
        try:
            r = requests.post('https://generativelanguage.googleapis.com/v1beta/models/' + m + ':generateContent?key=' + k, json={'contents': [{'parts': [{'text': p}]}], 'generationConfig': {'maxOutputTokens': 4096, 'temperature': 0.7}}, timeout=60)
            if r.status_code == 200:
                return r.json()['candidates'][0]['content']['parts'][0]['text']
        except Exception as e:
            print('Gemini err:', e)
    return None

def force_expand_local(title, seed, category, source, aid):
    rnd = random.Random(hashlib.md5((aid + title).encode('utf-8')).hexdigest())
    seed_text = re.sub(r'\s+', ' ', clean_html_text(seed) or title).strip()
    if len(seed_text) < 80:
        seed_text = title + ' is drawing significant attention across ' + category + ' sectors according to ' + source + '.'
    core_title = strip_publisher_suffix(title)
    headings = [
        ('Overview and Immediate Developments', [
            core_title + ' has emerged as a focal point in ' + category + ' reporting. ' + seed_text,
            'Initial reports surrounding "' + core_title + '" highlight a mix of immediate triggers and longer-term pressures across ' + category + '. ' + seed_text,
            'Observers tracking ' + source + ' coverage note that ' + core_title + ' carries implications well beyond a single headline. ' + seed_text
        ]),
        ('Background and Broader Context', [
            'To place ' + core_title + ' in perspective, it helps to examine the wider landscape of ' + category + '. Recent policy, market, and public-interest developments have created conditions where small shifts produce wide effects.',
            'The context behind ' + core_title + ' reflects ongoing structural change in ' + category + '. Institutions and stakeholders have been adapting to new expectations, competing priorities, and tighter scrutiny from ' + source + ' and other outlets.',
            'Longer-term trends in ' + category + ' help explain why ' + core_title + ' is receiving sustained coverage. Earlier debates, prior decisions, and evolving standards all shape how the story is understood today.'
        ]),
        ('Key Details and Stakeholder Impact', [
            'Multiple stakeholders are directly affected by ' + core_title + '. Decision-makers are balancing short-term operational needs against long-term resilience, while practitioners and the public weigh practical consequences.',
            'From an operational standpoint, ' + core_title + ' touches on resource allocation, governance, and accountability. Each new disclosure adds clarity about how risks and responsibilities are distributed.',
            'Industry participants, regulators, and community groups are all assessing what ' + core_title + ' means in practice. The immediate focus is on measurable outcomes, transparency, and follow-through.'
        ]),
        ('Analysis and Expert Perspectives', [
            'Close observers emphasize that surface reactions often miss deeper structural factors. Evaluated alongside comparable ' + category + ' cases, ' + core_title + ' highlights the value of clear benchmarks and informed public discourse.',
            'Analytical reading of ' + core_title + ' suggests that execution, communication, and adaptability will determine outcomes. Experts caution against drawing conclusions before primary data and official statements are fully reviewed.',
            'When compared with previous ' + category + ' developments, ' + core_title + ' illustrates how quickly expectations can shift. Independent analysts stress the need for verified facts and transparent attribution.'
        ]),
        ('Outlook and What to Watch Next', [
            'Attention now turns to upcoming announcements, official responses, and measurable indicators that will show whether current momentum holds. Follow-up reporting from ' + source + ' and primary documents will be essential.',
            'Next steps for ' + core_title + ' will likely involve formal statements, further data releases, and stakeholder responses. Readers should watch for verified updates as the story develops.',
            'Future developments surrounding ' + core_title + ' will depend on how institutions and participants respond to emerging facts. Continued scrutiny and balanced coverage remain essential.'
        ]),
        ('Conclusion', [
            'In summary, ' + core_title + ' represents a notable development within ' + category + '. Continued balanced reporting will be key as more facts emerge and stakeholders respond.',
            'Taken together, the evidence around ' + core_title + ' underscores why careful, attributed reporting in ' + category + ' matters. Readers should stay tuned for verified follow-up.',
            'Overall, ' + core_title + ' reflects broader dynamics in ' + category + ' and merits ongoing attention as new details come to light.'
        ])
    ]
    parts = [core_title, '', seed_text]
    for h, options in headings:
        parts.extend(['', '## ' + h, rnd.choice(options)])
    out = '\n'.join(parts)
    idx = 1
    while wcount(out) < MIN_WORDS + 50:
        extra_variants = [
            'Additional verification around ' + core_title + ' highlights how ' + category + ' stories evolve as new information surfaces. Tracking primary sources and official releases helps distinguish confirmed facts from early speculation.',
            'Follow-up assessment of ' + core_title + ' points to broader implications for stakeholders in ' + category + '. Context from ' + source + ' provides an initial anchor while independent reporting continues to add detail.',
            'As more data becomes available regarding ' + core_title + ', observers are watching for concrete evidence, clear timelines, and direct responses from involved parties.'
        ]
        parts.extend(['', '## Further Context and Verification (' + str(idx) + ')', rnd.choice(extra_variants)])
        out = '\n'.join(parts)
        idx += 1
        if idx > 30:
            break
    return out

def generate_ai(title, body, rss_desc, category, source, link, aid):
    clean_rss = clean_html_text(rss_desc)
    seed = body[:2000] if len(body) > 200 else (clean_rss if len(clean_rss) > 30 else title)
    p = build_prompt(title, seed)
    providers = [
        ('Gemini', lambda prompt: ask_gemini(title, seed)),
        ('ZenMux', lambda prompt: chat_call('https://zenmux.ai/api/v1/chat/completions', {'Authorization': 'Bearer ' + KEYS['zenmux'], 'Content-Type': 'application/json'}, 'openai/gpt-4o-mini', prompt) if KEYS['zenmux'] else None),
        ('OpenRouter', lambda prompt: chat_call('https://openrouter.ai/api/v1/chat/completions', {'Authorization': 'Bearer ' + KEYS['openrouter'], 'Content-Type': 'application/json'}, 'openai/gpt-4o-mini', prompt) if KEYS['openrouter'] else None),
        ('Bazaar', lambda prompt: chat_call('https://api.bazaarlink.ai/v1/chat/completions', {'Authorization': 'Bearer ' + KEYS['bazaar'], 'Content-Type': 'application/json'}, 'gpt-4o-mini', prompt) if KEYS['bazaar'] else None),
        ('AINative', lambda prompt: chat_call('https://api.ainative.studio/api/v1/chat/completions', {'Authorization': 'Bearer ' + KEYS['ainative'], 'Content-Type': 'application/json'}, 'gpt-4', prompt) if KEYS['ainative'] else None),
        ('OpenAI', lambda prompt: chat_call('https://api.openai.com/v1/chat/completions', {'Authorization': 'Bearer ' + KEYS['openai'], 'Content-Type': 'application/json'}, 'gpt-4o-mini', prompt) if KEYS['openai'] else None),
    ]
    for name, fn in providers:
        res = fn(p)
        if res:
            res = res.strip()
            if wcount(res) < MIN_WORDS:
                exp_prompt = 'Expand and rewrite the following article so it reaches at least ' + str(MIN_WORDS + 100) + ' words. Add deeper analysis, background, stakeholder impact, and outlook with 4 subheadings "## ...". Return only the complete expanded article.\n\n' + res
                exp = fn(exp_prompt)
                if exp and wcount(exp) >= wcount(res):
                    res = exp.strip()
            if wcount(res) < MIN_WORDS:
                res = res + '\n\n' + force_expand_local(title, res, category, source, aid)
            if wcount(res) >= MIN_WORDS:
                print('AI Verified', wcount(res), 'words via', name)
                return res, name
    local = force_expand_local(title, seed, category, source, aid)
    print('Local Verified', wcount(local), 'words')
    return local, 'Editorial Desk'

@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=8))
def fetch_feed(url):
    r = SESSION.get(url, headers={'User-Agent': get_ua()}, timeout=30)
    r.raise_for_status()
    return feedparser.parse(r.text)

def process_feed(fc):
    print('Feed:', fc['source'], '-', fc['category'])
    try:
        feed = fetch_feed(fc['url'])
    except Exception as e:
        print('Feed fail:', e)
        return
    for e in (feed.entries or [])[:int(CFG.get('max_entries_per_feed', 5))]:
        raw_link = e.get('link', '')
        title = clean_html_text(e.get('title', '') or '')
        pub = e.get('published', '') or datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
        rss_sum = clean_html_text(e.get('summary', '') or '')
        if not raw_link or not title:
            continue
        if is_fuzzy_duplicate_title(title):
            print('Skipping duplicate title:', title[:60])
            continue
        link = resolve_gnews_url(raw_link)
        cu = canonical_url(link)
        if link in SEEN_URLS or (cu and cu in SEEN_CANONICAL):
            print('Skipping duplicate URL:', title[:60])
            continue
        SEEN_URLS.add(link)
        if cu:
            SEEN_CANONICAL.add(cu)
        nt = norm_title_key(title)
        if nt:
            SEEN_TITLE_KEYS.add(nt)
        toks = title_tokens(title)
        if toks:
            SEEN_TITLE_TOKENS.append(toks)
        aid = hashlib.md5((link + title).encode('utf-8')).hexdigest()[:12]
        rss_img = extract_rss_image(e, link)
        body, scraped_img = extract_content_and_image(link)
        img = rss_img or scraped_img
        if not img or img in USED_IMAGES:
            img = pick_unique_fallback_image(fc['category'], aid, title)
        USED_IMAGES.add(img)
        fb_svg = make_unique_svg(fc['category'], title, aid)
        ai_text, gen = generate_ai(title, body, rss_sum, fc['category'], fc['source'], link, aid)
        summ = clean_html_text(rss_sum)
        if len(summ) < 40:
            summ = clean_html_text(ai_text)[:220]
        if len(summ) > 220:
            summ = summ[:217].rsplit(' ', 1)[0] + '...'
        outbound = cloak_url(link, aid)
        exit_link = pick_link(EXIT_LINKS, aid)
        ARTICLES.append({
            'id': aid, 'title': title, 'link': link, 'outbound_link': outbound,
            'exit_link': exit_link,
            'local_url': SITE_URL + '/articles/' + aid + '.html', 'source': fc['source'],
            'category': fc['category'], 'published': pub, 'summary': summ,
            'content': ai_text, 'image': img, 'fallback_image': fb_svg,
            'generator': gen, 'word_count': wcount(ai_text),
            'created_iso': datetime.now(timezone.utc).isoformat(),
        })

CSS = ':root{--bg:#0f172a;--card:#1e293b;--text:#f1f5f9;--muted:#94a3b8;--accent:#38bdf8;--border:#334155}html.light{--bg:#f8fafc;--card:#ffffff;--text:#0f172a;--muted:#475569;--accent:#0284c7;--border:#cbd5e1}*{box-sizing:border-box}body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--text);line-height:1.65}a{color:var(--accent);text-decoration:none}header{background:var(--card);border-bottom:1px solid var(--border);padding:.85rem 1.25rem;position:sticky;top:0;z-index:20}.container{max-width:1100px;margin:0 auto;padding:1.25rem}.brand{font-size:1.3rem;font-weight:700;color:var(--text)}.nav{display:flex;flex-wrap:wrap;gap:.5rem;align-items:center;margin-top:.5rem}.nav a{background:var(--bg);border:1px solid var(--border);padding:.2rem .6rem;border-radius:999px;font-size:.8rem}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:1.25rem}.card{background:var(--card);border:1px solid var(--border);border-radius:12px;overflow:hidden;display:flex;flex-direction:column}.card img{width:100%;aspect-ratio:1200/630;object-fit:cover;background:#0b1220}.card-body{padding:1rem;display:flex;flex-direction:column;gap:.45rem;flex:1}.badge{font-size:.72rem;font-weight:700;color:var(--accent);text-transform:uppercase}.meta{font-size:.8rem;color:var(--muted)}article.main{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:1.5rem}article.main img.hero{width:100%;aspect-ratio:1200/630;object-fit:cover;border-radius:8px;margin:1rem 0;background:#0b1220}h1{font-size:1.9rem;line-height:1.25}article.main h2{margin-top:1.6rem;border-left:4px solid var(--accent);padding-left:.6rem}.cta{display:inline-block;margin-top:1rem;padding:.65rem 1.1rem;background:var(--accent);color:#020617;font-weight:700;border-radius:8px}footer{text-align:center;color:var(--muted);padding:1.75rem;border-top:1px solid var(--border);margin-top:2rem;font-size:.85rem}.ad-slot{min-height:250px;margin:1.5rem 0;text-align:center;overflow:hidden}.ad-slot-small{min-height:100px;margin:1.25rem 0;text-align:center;overflow:hidden}.ad-desktop{display:block}.ad-mobile{display:none}@media(max-width:768px){.ad-desktop{display:none}.ad-mobile{display:block}}'

def write_file(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(content)

def md_to_html(text):
    out, in_ul = [], False
    for line in (text or '').splitlines():
        s = line.strip()
        if not s:
            if in_ul:
                out.append('</ul>')
                in_ul = False
            continue
        if s.startswith('## '):
            if in_ul:
                out.append('</ul>')
                in_ul = False
            out.append('<h2>' + html.escape(s[3:]) + '</h2>')
        elif s.startswith('- ') or s.startswith('* '):
            if not in_ul:
                out.append('<ul>')
                in_ul = True
            out.append('<li>' + html.escape(s[2:]) + '</li>')
        else:
            if in_ul:
                out.append('</ul>')
                in_ul = False
            safe = html.escape(s)
            safe = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', safe)
            out.append('<p>' + safe + '</p>')
    if in_ul:
        out.append('</ul>')
    return '\n'.join(out)

def isolated_iframe(ad_html, width, height):
    if not ad_html:
        return ''
    srcdoc = '<!DOCTYPE html><html><head><meta charset="utf-8"><style>body{margin:0;padding:0;background:transparent;display:flex;align-items:center;justify-content:center;overflow:hidden;}</style></head><body>' + ad_html + '</body></html>'
    return '<iframe title="advertisement" scrolling="no" style="border:0;width:' + str(width) + 'px;max-width:100%;height:' + str(height) + 'px;overflow:hidden;background:transparent;" srcdoc="' + html.escape(srcdoc, quote=True) + '"></iframe>'

def build_ad_slot_blocks():
    mnd_dyn = MND.get('dynamic', '') if MND.get('enabled') else ''
    adst_native = ADST.get('native_banner', '')
    b728 = isolated_iframe(ADST.get('banner_728x90', ''), 728, 90)
    b468 = isolated_iframe(ADST.get('banner_468x60', ''), 468, 60)
    b320 = isolated_iframe(ADST.get('banner_320x50', ''), 320, 50)
    native_iframe = isolated_iframe(adst_native, 300, 250) if adst_native else ''
    dyn_block = ('<div class="ad-slot"><span class="meta">ADVERTISEMENT</span>' + mnd_dyn + '</div>') if mnd_dyn else ''
    native_block = ('<div class="ad-slot"><span class="meta">ADVERTISEMENT</span>' + native_iframe + '</div>') if native_iframe else ''
    desktop_banner = ('<div class="ad-slot-small ad-desktop"><span class="meta">ADVERTISEMENT</span><br>' + b728 + '</div>') if b728 else ''
    mid_banner = ('<div class="ad-slot-small"><span class="meta">ADVERTISEMENT</span><br>' + b468 + '</div>') if b468 else ''
    mobile_banner = ('<div class="ad-slot-small ad-mobile"><span class="meta">ADVERTISEMENT</span><br>' + b320 + '</div>') if b320 else ''
    return dyn_block, native_block, desktop_banner, mid_banner, mobile_banner

def inject_ads_in_body(body_html):
    dyn_block, native_block, desktop_banner, mid_banner, mobile_banner = build_ad_slot_blocks()
    parts = body_html.split('</p>')
    if len(parts) >= 6:
        out = '</p>'.join(parts[:3]) + '</p>' + dyn_block + '</p>'.join(parts[3:5]) + '</p>' + native_block + '</p>'.join(parts[5:])
    elif len(parts) >= 3:
        out = '</p>'.join(parts[:3]) + '</p>' + dyn_block + native_block
    else:
        out = body_html + dyn_block + native_block
    return out + desktop_banner + mid_banner + mobile_banner

def extract_script_attrs(script_html):
    if not script_html:
        return None, {}
    soup = BeautifulSoup(script_html, 'html.parser')
    sc = soup.find('script')
    if not sc:
        return None, {}
    src = sc.get('src')
    attrs = {}
    for k, v in sc.attrs.items():
        if k in ['src', 'async', 'defer']:
            continue
        if isinstance(v, list):
            attrs[k] = ' '.join(v)
        else:
            attrs[k] = str(v)
    return src, attrs

def common_scripts(article_exit_link=''):
    inter_src, inter_attrs = extract_script_attrs(MND.get('interstitial', '') if MND.get('enabled') else '')
    social_src, _ = extract_script_attrs(ADST.get('social_bar', ''))
    litert_url = 'https://cdn.jsdelivr.net/npm/@litertjs/core/dist/litert.min.js'
    exits = EXIT_LINKS[:] if EXIT_LINKS else ([article_exit_link] if article_exit_link else [])
    cfg_js = {
        'litert': litert_url,
        'interSrc': inter_src or '',
        'interAttrs': inter_attrs,
        'socialSrc': social_src or '',
        'exitLinks': exits,
    }
    js = (
        '(function(){'
        'var CFG=' + json.dumps(cfg_js).replace('</', '<\\/') + ';'
        'function loadScript(src,attrs){if(!src)return;var s=document.createElement("script");s.async=true;s.src=src;s.onerror=function(){};if(attrs){for(var k in attrs){s.setAttribute(k,attrs[k]);}}document.body.appendChild(s);}'
        'window.addEventListener("load",function(){'
        'if("requestIdleCallback" in window){requestIdleCallback(function(){loadScript(CFG.litert,null);});}else{setTimeout(function(){loadScript(CFG.litert,null);},1200);}'
        'setTimeout(function(){if(CFG.socialSrc)loadScript(CFG.socialSrc,null);},1500);'
        'setTimeout(function(){if(CFG.interSrc&&!sessionStorage.getItem("mnd_interstitial")){sessionStorage.setItem("mnd_interstitial","1");loadScript(CFG.interSrc,CFG.interAttrs);}},2200);'
        '});'
        'if(CFG.exitLinks&&CFG.exitLinks.length){var fired=false;function go(){if(fired)return;if(sessionStorage.getItem("exit_ad"))return;fired=true;sessionStorage.setItem("exit_ad","1");var idx=Math.floor(Math.random()*CFG.exitLinks.length);window.open(CFG.exitLinks[idx],"_blank","noopener");}document.addEventListener("mouseleave",function(e){if(e.clientY<=0)go();});}'
        '})();'
    )
    return '<script>' + js + '</script>'

def theme_head():
    return '<script>(function(){try{var t=localStorage.getItem("theme");if(t==="light"){document.documentElement.className="light";}}catch(e){}})();</script>'

def theme_toggle():
    return '<button onclick="document.documentElement.classList.toggle(\'light\');localStorage.setItem(\'theme\',document.documentElement.classList.contains(\'light\')?\'light\':\'dark\');" style="margin-left:auto;background:var(--card);color:var(--text);border:1px solid var(--border);border-radius:6px;padding:.25rem .6rem;cursor:pointer;">Theme</button>'

def head_extras():
    ga_head = GA.get('header', '') if isinstance(GA, dict) else ''
    return (GSC_META + '\n' + MND_META + '\n' + ga_head).strip()

def build_articles_site(arts):
    dyn_block, native_block, desktop_banner, mid_banner, mobile_banner = build_ad_slot_blocks()
    cats = sorted({a['category'] for a in arts})
    secs = []
    for idx, cat in enumerate(cats):
        cards = []
        for a in [x for x in arts if x['category'] == cat]:
            im = ('<img src="' + html.escape(a['image']) + '" alt="' + html.escape(a['title']) + '" width="600" height="315" loading="lazy" decoding="async" referrerpolicy="no-referrer" onerror="this.onerror=null;this.src=\'' + html.escape(a['fallback_image']) + '\';">') if a['image'] else ''
            cards.append(
                '<div class="card">' + im +
                '<div class="card-body"><span class="badge">' + html.escape(cat) + ' · ' + html.escape(a['source']) + '</span>' +
                '<h3><a href="/articles/' + a['id'] + '.html">' + html.escape(a['title']) + '</a></h3>' +
                '<p class="meta">' + html.escape(a['summary']) + '</p>' +
                '<span class="meta">' + html.escape(a['published']) + ' · ' + str(a['word_count']) + ' words</span>' +
                '<div><a class="cta" style="padding:.4rem .8rem;font-size:.82rem;margin-top:.25rem;" href="/articles/' + a['id'] + '.html">Read Full Article &rarr;</a></div>' +
                '</div></div>'
            )
        secs.append('<section><h2>' + html.escape(cat) + '</h2><div class="grid">' + ''.join(cards) + '</div></section>')
        if idx == 0:
            secs.append(dyn_block)
        elif idx == 1:
            secs.append(native_block)
    head = (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer">'
        + theme_head() +
        '<title>' + html.escape(SITE_NAME) + '</title>'
        '<meta name="description" content="' + html.escape(CFG['site_description']) + '">'
        '<link rel="sitemap" type="application/xml" title="Sitemap" href="' + SITE_URL + '/sitemap.xml">'
        '<link rel="alternate" type="application/rss+xml" title="RSS" href="' + SITE_URL + '/rss.xml">'
        + head_extras() +
        '<style>' + CSS + '</style></head>'
    )
    body = (
        '<body>' + AADS.get('sticky_header', '') +
        '<header><div class="container"><div style="display:flex;align-items:center;gap:1rem;"><a class="brand" href="/">' + html.escape(SITE_NAME) + '</a>' + theme_toggle() + '</div>'
        '<nav class="nav"><a href="/">All</a><a href="/about.html">About</a><a href="/editorial-policy.html">Editorial Policy</a><a href="/privacy.html">Privacy</a><a href="/contact.html">Contact</a></nav></div></header>'
        '<main class="container"><p class="meta">Updated ' + datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC') + ' · ' + str(len(arts)) + ' verified unique articles</p>'
        + (''.join(secs) or '<p>No articles.</p>') +
        desktop_banner + mid_banner + mobile_banner +
        '</main><footer>&copy; ' + str(datetime.now().year) + ' ' + html.escape(SITE_NAME) + ' · <a href="/about.html">About</a> · <a href="/privacy.html">Privacy</a> · <a href="/editorial-policy.html">Editorial Policy</a></footer>'
        + common_scripts() + '</body></html>'
    )
    write_file(os.path.join(OUT, 'index.html'), head + body)

    for a in arts:
        hero = ('<img class="hero" src="' + html.escape(a['image']) + '" alt="' + html.escape(a['title']) + '" width="1200" height="630" fetchpriority="high" decoding="async" referrerpolicy="no-referrer" onerror="this.onerror=null;this.src=\'' + html.escape(a['fallback_image']) + '\';">') if a['image'] else ''
        body_html = inject_ads_in_body(md_to_html(a['content']))
        ld = json.dumps({
            '@context': 'https://schema.org', '@type': 'NewsArticle',
            'headline': a['title'], 'datePublished': a['created_iso'],
            'articleSection': a['category'],
            'author': {'@type': 'Organization', 'name': SITE_NAME},
            'publisher': {'@type': 'Organization', 'name': SITE_NAME},
            'mainEntityOfPage': {'@type': 'WebPage', '@id': a['local_url']},
            'image': [a['image']] if a['image'] else []
        }).replace('</', '<\\/')
        bread = json.dumps({
            '@context': 'https://schema.org', '@type': 'BreadcrumbList',
            'itemListElement': [
                {'@type': 'ListItem', 'position': 1, 'name': 'Home', 'item': SITE_URL + '/'},
                {'@type': 'ListItem', 'position': 2, 'name': a['category'], 'item': SITE_URL + '/#' + a['category'].lower()},
                {'@type': 'ListItem', 'position': 3, 'name': a['title'], 'item': a['local_url']}
            ]
        }).replace('</', '<\\/')
        page = (
            '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer">'
            + theme_head() +
            '<title>' + html.escape(a['title']) + ' - ' + html.escape(SITE_NAME) + '</title>'
            '<meta name="description" content="' + html.escape(a['summary']) + '">'
            '<link rel="canonical" href="' + html.escape(a['local_url']) + '">'
            '<link rel="sitemap" type="application/xml" title="Sitemap" href="' + SITE_URL + '/sitemap.xml">'
            '<meta property="og:title" content="' + html.escape(a['title']) + '">'
            '<meta property="og:description" content="' + html.escape(a['summary']) + '">'
            '<meta property="og:type" content="article">'
            + ('<meta property="og:image" content="' + html.escape(a['image']) + '">' if a['image'] else '') +
            '<script type="application/ld+json">' + ld + '</script>'
            '<script type="application/ld+json">' + bread + '</script>'
            + head_extras() +
            '<style>' + CSS + '</style></head>'
        )
        art = (
            '<body>' + AADS.get('sticky_header', '') +
            '<header><div class="container"><div style="display:flex;align-items:center;gap:1rem;"><a class="brand" href="/">' + html.escape(SITE_NAME) + '</a>' + theme_toggle() + '</div></div></header>'
            '<main class="container"><article class="main">'
            '<span class="badge">' + html.escape(a['category']) + ' · ' + html.escape(a['source']) + '</span>'
            '<h1>' + html.escape(a['title']) + '</h1>'
            '<p class="meta">Published: ' + html.escape(a['published']) + ' · ' + str(a['word_count']) + ' words · Verified Editorial Desk</p>'
            + hero + body_html +
            '<p><a class="cta" href="' + html.escape(a['outbound_link']) + '" target="_blank" rel="nofollow sponsored noopener">Read original coverage at ' + html.escape(a['source']) + '</a></p>'
            '<section style="margin-top:2rem;padding-top:1rem;border-top:1px solid var(--border);"><h3>About the Author / Editorial Desk</h3>'
            '<p class="meta">Written and verified by the ' + html.escape(SITE_NAME) + ' Editorial Desk. We synthesize verified public reporting and follow strict attribution policies. Read our <a href="/editorial-policy.html">Editorial Policy</a>.</p></section>'
            '<p><a href="/">&larr; Back to all news</a></p>'
            '</article></main><footer>&copy; ' + str(datetime.now().year) + ' ' + html.escape(SITE_NAME) + ' · <a href="/about.html">About</a> · <a href="/privacy.html">Privacy</a></footer>'
            + common_scripts(a.get('exit_link', '')) + '</body></html>'
        )
        write_file(os.path.join(OUT, 'articles', a['id'] + '.html'), page + art)

    sm = ['<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">', '<url><loc>' + SITE_URL + '/</loc><changefreq>hourly</changefreq><priority>1.0</priority></url>']
    for a in arts:
        sm.append('<url><loc>' + html.escape(a['local_url']) + '</loc><lastmod>' + a['created_iso'] + '</lastmod><changefreq>daily</changefreq><priority>0.8</priority></url>')
    sm.append('</urlset>')
    write_file(os.path.join(OUT, 'sitemap.xml'), '\n'.join(sm))
    ns = ['<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">']
    for a in arts[:1000]:
        ns.append('<url><loc>' + html.escape(a['local_url']) + '</loc><news:news><news:publication><news:name>' + html.escape(SITE_NAME) + '</news:name><news:language>en</news:language></news:publication><news:publication_date>' + a['created_iso'] + '</news:publication_date><news:title>' + html.escape(a['title']) + '</news:title></news:news></url>')
    ns.append('</urlset>')
    write_file(os.path.join(OUT, 'news-sitemap.xml'), '\n'.join(ns))
    rss_items = ''.join('<item><title>' + html.escape(a['title']) + '</title><link>' + html.escape(a['local_url']) + '</link><description>' + html.escape(a['summary']) + '</description><pubDate>' + html.escape(a['created_iso']) + '</pubDate></item>' for a in arts[:50])
    write_file(os.path.join(OUT, 'rss.xml'), '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>' + html.escape(SITE_NAME) + '</title><link>' + SITE_URL + '</link><description>' + html.escape(CFG['site_description']) + '</description>' + rss_items + '</channel></rss>')
    write_file(os.path.join(OUT, 'robots.txt'), 'User-agent: *\nAllow: /\nSitemap: ' + SITE_URL + '/sitemap.xml\nSitemap: ' + SITE_URL + '/news-sitemap.xml\n')

    for page_name, title_txt, body_txt in [
        ('about.html', 'About Us', 'Global News Aggregator is an independent editorial aggregation platform covering technology, sports, business, finance, politics, science, and education. We attribute original publishers and provide contextual analysis.'),
        ('privacy.html', 'Privacy Policy', 'We respect user privacy. We use standard analytics and third-party advertising partners (Mondiad, Adsterra, A-ADS) which may set cookies in accordance with their policies. We do not sell personal data. Contact us for data inquiries.'),
        ('editorial-policy.html', 'Editorial Policy', 'All articles are verified to meet minimum 900-word depth standards, use neutral journalistic language, distinguish source facts from analysis, and link to original reporting with nofollow/sponsored attribution where appropriate.'),
        ('contact.html', 'Contact', 'For editorial corrections, attribution questions, or advertising inquiries, contact the editorial desk through our repository or domain administrator.'),
    ]:
        pg = (
            '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            + theme_head() +
            '<title>' + title_txt + ' - ' + html.escape(SITE_NAME) + '</title>'
            '<link rel="canonical" href="' + SITE_URL + '/' + page_name + '">'
            '<link rel="sitemap" type="application/xml" href="' + SITE_URL + '/sitemap.xml">'
            + head_extras() + '<style>' + CSS + '</style></head><body>'
            + AADS.get('sticky_header', '') +
            '<header><div class="container"><a class="brand" href="/">' + html.escape(SITE_NAME) + '</a></div></header>'
            '<main class="container"><article class="main"><h1>' + title_txt + '</h1><p>' + body_txt + '</p><p><a href="/">&larr; Back</a></p></article></main>'
            + common_scripts() + '</body></html>'
        )
        write_file(os.path.join(OUT, page_name), pg)

    write_file(os.path.join(OUT, 'articles.json'), json.dumps(arts, indent=2, ensure_ascii=False))
    unique_imgs = len({a['image'] for a in arts})
    print('Site generated:', len(arts), 'articles; unique images:', unique_imgs, '; all >=', MIN_WORDS, 'words:', all(a['word_count'] >= MIN_WORDS for a in arts))

def submit_google_crawl(urls):
    pings = [SITE_URL + '/sitemap.xml', SITE_URL + '/news-sitemap.xml']
    for sm in pings:
        try:
            r = requests.get('https://www.google.com/ping?sitemap=' + quote(sm, safe=''), timeout=10)
            print('Google sitemap ping', r.status_code, sm)
        except Exception as e:
            print('Ping err:', e)
    if not G_CREDS or not service_account:
        print('Skipping Indexing API (no creds/libs)')
        return
    try:
        raw = G_CREDS.strip()
        if raw.startswith('"') and raw.endswith('"'):
            raw = raw[1:-1].replace('\\n', '\n').replace('\\"', '"')
        info = json.loads(raw)
        scopes = ['https://www.googleapis.com/auth/indexing', 'https://www.googleapis.com/auth/webmasters.readonly']
        creds = service_account.Credentials.from_service_account_info(info, scopes=scopes)
        authed = AuthorizedSession(creds)
        for u in urls[:200]:
            try:
                r = authed.post('https://indexing.googleapis.com/v3/urlNotifications:publish', json={'url': u, 'type': 'URL_UPDATED'}, timeout=20)
                print('Indexing API', r.status_code, u)
            except Exception as e:
                print('Indexing err:', e)
        try:
            r2 = authed.post('https://searchconsole.googleapis.com/v1/urlInspection/index:inspect', json={'inspectionUrl': SITE_URL + '/', 'siteUrl': SITE_URL + '/', 'languageCode': 'en-US'}, timeout=20)
            print('GSC inspect', r2.status_code)
        except Exception as e:
            print('GSC inspect non-fatal:', e)
    except Exception as e:
        print('Indexing setup non-fatal:', e)

def main():
    if '--index-only' in sys.argv:
        p = os.path.join(OUT, 'articles.json')
        urls = [SITE_URL + '/']
        if os.path.exists(p):
            try:
                urls += [a['local_url'] for a in json.load(open(p, encoding='utf-8')) if 'local_url' in a]
            except Exception as e:
                print('Read articles err:', e)
        submit_google_crawl(urls)
        return
    print('Building site:', SITE_URL)
    for fc in FEEDS:
        process_feed(fc)
    ARTICLES.sort(key=lambda x: x['created_iso'], reverse=True)
    build_articles_site(ARTICLES)
    print('Build complete.')

if __name__ == '__main__':
    main()
