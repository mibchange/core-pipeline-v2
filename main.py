import os
import re
import json
import base64
import socket
import requests
import feedparser
import trafilatura
from bs4 import BeautifulSoup
from datetime import datetime
from difflib import SequenceMatcher
from google import genai
from google.genai import types

# Force IPv4 routing to prevent GitHub Actions Errno 101 errors
requests.packages.urllib3.util.connection.allowed_gai_family = lambda: socket.AF_INET

# Configuration from GitHub Secrets
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
WP_URL = os.getenv("WP_URL")
WP_USER = os.getenv("WP_USER")
WP_APP_PASSWORD = os.getenv("WP_APP_PASSWORD")
PEXELS_API_KEY = os.getenv("PEXELS_API_KEY")

RSS_FEED_URL = "https://news.google.com/rss/search?q=Sri+Lanka+news&hl=en-US&gl=US&ceid=US:en"
HISTORY_FILE = "published_history.txt"
CURRENT_YEAR = 2026  # Enforces fresh content validation
MODEL_NAME = "gemini-3.8-flash"

# Shared low-cost generation configs (thinking_budget=0 stops hidden output-token charges)
DUPLICATE_CHECK_CONFIG = types.GenerateContentConfig(
    temperature=0.0,
    max_output_tokens=5,
    thinking_config=types.ThinkingConfig(thinking_budget=0),
)

ARTICLE_REWRITE_CONFIG = types.GenerateContentConfig(
    temperature=0.3,
    max_output_tokens=850,
    thinking_config=types.ThinkingConfig(thinking_budget=0),
)


# Unified API Client targeting Google GenAI SDK
def get_gemini_client():
    if not GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY environment variable is missing.")
    return genai.Client(api_key=GEMINI_API_KEY.strip())


def load_history():
    """Loads previously processed URLs and titles."""
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            return set(line.strip() for line in f if line.strip())
    return set()


def save_to_history(entry_id):
    """Saves URL or title identifier to local history log."""
    with open(HISTORY_FILE, "a", encoding="utf-8") as f:
        f.write(f"{entry_id}\n")


def fetch_recent_wordpress_titles():
    """Fetches the last 30 published post titles directly from WordPress to prevent duplicate topics."""
    api_endpoint = f"{WP_URL.rstrip('/')}/wp-json/wp/v2/posts?per_page=30&_fields=title"
    credentials = f"{WP_USER}:{WP_APP_PASSWORD}"
    token = base64.b64encode(credentials.encode()).decode("utf-8")
    headers = {
        "Authorization": f"Basic {token}",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }

    try:
        res = requests.get(api_endpoint, headers=headers, timeout=10)
        if res.status_code == 200:
            posts = res.json()
            return [p['title']['rendered'] for p in posts]
    except Exception as e:
        print(f"Failed to fetch recent WordPress titles: {e}")
    return []


def is_title_similar(new_title, recent_titles, threshold=0.65):
    """Fuzzy matching check against existing titles."""
    for existing in recent_titles:
        similarity = SequenceMatcher(None, new_title.lower(), existing.lower()).ratio()
        if similarity >= threshold:
            print(f"Duplicate detected via fuzzy match ({similarity:.2f}): '{new_title}' matches '{existing}'")
            return True
    return False


def is_semantic_duplicate(new_title, new_summary, recent_titles):
    """Low-cost YES/NO check against the 15 most recent headlines (thinking disabled)."""
    if not recent_titles:
        return False

    client = get_gemini_client()
    recent_list_str = "\n".join([f"- {t}" for t in recent_titles[:15]])

    prompt = (
        "Is this incoming story about the exact same event as any headline below? "
        "Reply ONLY with YES or NO.\n\n"
        f"Recent:\n{recent_list_str}\n\n"
        f"Incoming: {new_title} — {new_summary[:200]}"
    )

    try:
        response = client.models.generate_content(
            model=MODEL_NAME,
            contents=prompt,
            config=DUPLICATE_CHECK_CONFIG,
        )
        answer = (response.text or "").strip().upper()
        if answer.startswith("YES"):
            print(f"Gemini Semantic Duplicate Check: REJECTED ('{new_title}')")
            return True
    except Exception as e:
        print(f"Semantic check error: {e}")
    return False


def resolve_google_url(google_url):
    """Resolves redirected Google News URLs and cleans tracking parameters."""
    try:
        session = requests.Session()
        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        })
        res = session.get(google_url, allow_redirects=True, timeout=8)
        return res.url.split("?")[0]
    except Exception as e:
        print(f"URL resolve fallback used: {e}")
        return google_url.split("?")[0]


def check_entry_date(entry, raw_html_downloaded):
    """Validates publication year to block old recycled stories."""
    if hasattr(entry, 'published_parsed') and entry.published_parsed:
        pub_year = entry.published_parsed.tm_year
        if pub_year < CURRENT_YEAR:
            print(f"Date Check Failed: RSS publication year is {pub_year} (Older than {CURRENT_YEAR}).")
            return False

    if raw_html_downloaded:
        metadata = trafilatura.extract_metadata(raw_html_downloaded)
        if metadata and metadata.date:
            try:
                date_str = metadata.date.split("T")[0]
                pub_year = datetime.strptime(date_str, "%Y-%m-%d").year
                if pub_year < CURRENT_YEAR:
                    print(f"Date Check Failed: Article page metadata year is {pub_year} (Older than {CURRENT_YEAR}).")
                    return False
            except Exception as e:
                print(f"Could not parse page metadata date: {e}")

    return True


def extract_article_content(url):
    """Scraper featuring trafilatura + custom BeautifulSoup fallback."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    }

    try:
        downloaded = trafilatura.fetch_url(url)
        if downloaded:
            text_content = trafilatura.extract(downloaded)
            if text_content and len(text_content.strip()) > 150:
                return text_content, downloaded

        res = requests.get(url, headers=headers, timeout=10)
        if res.status_code == 200:
            soup = BeautifulSoup(res.text, 'html.parser')

            for element in soup(["script", "style", "iframe", "header", "footer", "nav", "aside"]):
                element.decompose()

            paragraphs = soup.find_all('p')
            body_text = "\n".join([p.get_text().strip() for p in paragraphs if len(p.get_text().strip()) > 20])

            if len(body_text) > 150:
                print(f"BeautifulSoup fallback extracted content for: {url}")
                return body_text, res.text

    except Exception as e:
        print(f"Extraction error for {url}: {e}")

    return None, None


def get_pexels_image_url(search_query):
    if not PEXELS_API_KEY:
        print("Missing PEXELS_API_KEY secret. Skipping Pexels image lookup.")
        return None

    headers = {"Authorization": PEXELS_API_KEY}
    fallback_queries = [search_query, "Sri Lanka", "news"]

    for q in fallback_queries:
        if not q or str(q).strip().lower() == "none":
            continue
        try:
            url = f"https://api.pexels.com/v1/search?query={q}&per_page=1&orientation=landscape"
            res = requests.get(url, headers=headers, timeout=10)

            if res.status_code == 200:
                data = res.json()
                photos = data.get("photos", [])
                if photos:
                    image_url = photos[0]["src"]["large"]
                    print(f"Pexels image found for '{q}': {image_url}")
                    return image_url
                else:
                    print(f"No Pexels photos found for query: '{q}', trying next fallback...")
            else:
                print(f"Pexels API error. Status: {res.status_code}, Response: {res.text}")
        except Exception as e:
            print(f"Pexels fetch error for '{q}': {e}")
    return None


def upload_image_to_wordpress(image_url):
    try:
        img_res = requests.get(image_url, timeout=10)
        if img_res.status_code == 200:
            filename = f"pexels_{image_url.split('/')[-1].split('?')[0]}.jpg"

            credentials = f"{WP_USER}:{WP_APP_PASSWORD}"
            token = base64.b64encode(credentials.encode()).decode("utf-8")

            media_endpoint = f"{WP_URL.rstrip('/')}/wp-json/wp/v2/media"
            media_headers = {
                "Authorization": f"Basic {token}",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Type": img_res.headers.get("Content-Type", "image/jpeg")
            }

            upload_res = requests.post(media_endpoint, headers=media_headers, data=img_res.content, timeout=15)
            if upload_res.status_code in [200, 201]:
                media_id = upload_res.json().get("id")
                print(f"Uploaded photo to WP Media Library. Media ID: {media_id}")
                return media_id
            else:
                print(f"Failed to upload image. Status: {upload_res.status_code}, Response: {upload_res.text}")
    except Exception as e:
        print(f"Image upload exception: {e}")
    return None


def rewrite_with_gemini(raw_text, original_title):
    client = get_gemini_client()

    prompt = f"""You are a senior news editor for BrunchPress. Rewrite the source into an original, authoritative, crisp news article of 300-450 words (British English).

RULES:
- NO citations ("according to...", "reported by...") or external links.
- Use ONLY facts from the source. Keep key names, locations, institutions, and official designations.
- Keep routine news strictly factual. For high-impact news, add one concise paragraph of practical context.
- Avoid clichés ("only time will tell", "step in the right direction", "remains to be seen", "stark reminder", "in a surprising move").
- Write clean newsroom paragraphs followed by 2-3 short <h2>Key Developments</h2> bullet points. Do NOT add a repetitive concluding summary paragraph after the bullets.
- If the story is clearly archived from a previous year, output EXACTLY:
  {{"title": "SERVER ERROR", "content": "SERVER ERROR", "image_query": "none"}}

Return ONLY raw JSON (no markdown fences):
{{
  "title": "Strong newsroom headline",
  "content": "<p>Opening paragraph...</p><p>Body paragraphs...</p><h2>Key Developments</h2><ul><li>Point 1</li><li>Point 2</li></ul>",
  "image_query": "2-3 English keywords for stock photo",
  "meta_title": "SEO title under 60 chars | BrunchPress",
  "meta_description": "Summary under 155 chars",
  "focus_keyword": "2-3 word keyword"
}}

Title: {original_title}
Source:
{raw_text[:2500]}"""

    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=prompt,
        config=ARTICLE_REWRITE_CONFIG,
    )

    response_text = (response.text or "").strip()
    if response_text.startswith("```json"):
        response_text = response_text[7:-3].strip()
    elif response_text.startswith("```"):
        response_text = response_text[3:-3].strip()

    return json.loads(response_text)


def post_to_wordpress(title, content_html, article_data, featured_media_id=None):
    api_endpoint = f"{WP_URL.rstrip('/')}/wp-json/wp/v2/posts"
    credentials = f"{WP_USER}:{WP_APP_PASSWORD}"
    token = base64.b64encode(credentials.encode()).decode("utf-8")

    headers = {
        "Authorization": f"Basic {token}",
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }

    raw_keyword = article_data.get("focus_keyword", "Sri Lanka news")
    focus_keyword_str = ", ".join(raw_keyword) if isinstance(raw_keyword, list) else str(raw_keyword).strip()

    meta_payload = {
        "rank_math_title": article_data.get("meta_title", f"{title} | BrunchPress"),
        "rank_math_description": article_data.get("meta_description", ""),
        "rank_math_focus_keyword": focus_keyword_str
    }

    body = {
        "title": title,
        "content": content_html,
        "status": "publish",
        "categories": [18],
        "meta": meta_payload
    }

    if featured_media_id:
        body["featured_media"] = featured_media_id

    res = requests.post(api_endpoint, headers=headers, json=body, timeout=10)
    if res.status_code in [200, 201]:
        print(f"Successfully published to Category 18 & Front Page with Rank Math Meta: {title}")
        return True
    else:
        print(f"Failed to publish. Status: {res.status_code}, Response: {res.text}")
        return False


def run_pipeline():
    history = load_history()
    feed = feedparser.parse(RSS_FEED_URL)

    # Zero-cost guard clause: skip already processed links before any API calls
    unposted_entries = [e for e in feed.entries if e.link not in history]

    if not unposted_entries:
        print("No new RSS entries found in history. Pipeline exiting at $0.00 cost.")
        return

    recent_wp_titles = fetch_recent_wordpress_titles()
    print(f"Found {len(unposted_entries)} new links out of {len(feed.entries)} total entries. Fetched {len(recent_wp_titles)} recent WP titles.")

    processed_count = 0
    for entry in unposted_entries:
        if processed_count >= 5:
            print("Batch target of 5 stories reached. Ending run.")
            break

        raw_url = entry.link
        entry_title = entry.title
        summary = getattr(entry, 'summary', '')

        # 1. Fuzzy Title Match Check (Free local check)
        if is_title_similar(entry_title, recent_wp_titles):
            save_to_history(raw_url)
            continue

        print(f"\nProcessing candidate ({processed_count + 1}/5): {entry_title}")
        target_url = resolve_google_url(raw_url)

        raw_text, raw_html = extract_article_content(target_url)

        # 2. Strict Date Check (Free local check)
        if not check_entry_date(entry, raw_html):
            print(f"Discarding outdated article: '{entry_title}'")
            save_to_history(raw_url)
            continue

        if not raw_text or len(raw_text) < 100:
            raw_text = f"{entry_title}. {summary}"
            print("Using RSS summary fallback.")

        # 3. Gemini Semantic Duplicate Gatekeeper (Low-cost YES/NO, thinking OFF)
        if is_semantic_duplicate(entry_title, summary, recent_wp_titles):
            save_to_history(raw_url)
            continue

        try:
            article_data = rewrite_with_gemini(raw_text, entry_title)
        except Exception as e:
            print(f"Gemini processing error: {e}")
            continue

        # 4. SERVER ERROR Gatekeeper
        if article_data.get("title") == "SERVER ERROR" or article_data.get("content") == "SERVER ERROR":
            print(f"SERVER ERROR triggered for '{entry_title}'. Story discarded due to historical date mismatch.")
            save_to_history(raw_url)
            continue

        # Pexels photo lookup & WordPress media upload
        image_query = article_data.get("image_query", "sri lanka news")
        image_url = get_pexels_image_url(image_query)

        media_id = None
        if image_url:
            media_id = upload_image_to_wordpress(image_url)

        if not media_id:
            print(f"Skipping '{article_data['title']}' because no image could be attached.")
            continue

        success = post_to_wordpress(article_data["title"], article_data["content"], article_data, featured_media_id=media_id)
        if success:
            save_to_history(raw_url)
            recent_wp_titles.insert(0, article_data["title"])
            processed_count += 1
            print(f"Successfully published story {processed_count}/5!")


if __name__ == "__main__":
    run_pipeline()
