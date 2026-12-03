"""
scrape/core.py -- Shared core for LLM-based event extraction

Contains all fetch, clean, chunk, and LLM-call logic used by both:
  - tools/test_scraper.py  (CLI test harness, prints results, no DB writes)
  - llm_scraper.py       (production runner, saves to DB; scoring is separate)

HOW IT WORKS
------------
Traditional scrapers require custom CSS selectors per site, which break
whenever a site redesigns. This module takes a different approach:

  1. Fetch the page HTML (via requests or Selenium for JS-heavy sites)
  2. Strip HTML down to clean readable text, with hyperlinks inlined as
     "Link Text [/url]" so the LLM can see pagination URLs
  3. Send that text to the LLM with a structured JSON schema, asking it
     to extract events AND find the next page URL
  4. Follow next_page_url across pages until null or max_pages reached

Because the LLM reads plain text rather than HTML structure, this works on
virtually any events page regardless of how it's built.

KNOWN LIMITATIONS
-----------------
  - Bot detection (Akamai/Cloudflare): fetch returns "Access Denied" instead
    of real content. Mitigated with CDP user-agent spoofing + fresh sessions.
  - 503/429 errors from Groq: quota exhaustion; handled with retry+backoff.
  - Pages requiring login or special cookies are not supported.
"""

import re, json, time, shutil, requests, urllib3, logging, threading
import openai
from datetime import datetime
from bs4 import BeautifulSoup
from llm.provider import call_llm
import config

# Configure logging
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

EVENT_SCHEMA = {'type': 'json_object'}

# ---------------------------------------------------------------------------
# User-agent spoofing
# ---------------------------------------------------------------------------
# Akamai-protected sites check User-Agent and block obvious headless strings.
# Combined with CDP setUserAgentOverride (patches JS navigator.userAgent too),
# this bypasses most UA-based bot detection.
_SPOOF_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/122.0.0.0 Safari/537.36'
)

# ---------------------------------------------------------------------------
# HTML cleaning
# ---------------------------------------------------------------------------

def clean_html(html: str) -> str:
    """
    Convert raw HTML into clean plain text suitable for LLM consumption.

    No truncation applied -- ask_llm() handles chunking for large pages.

    Steps:
      1. Remove non-content tags (scripts, styles, nav, footer, etc.)
      2. Inline hyperlinks as "Link Text [/url]" for pagination URL visibility
      3. Extract text from <main> or <body>, collapsing excess whitespace
      4. Remove repetitive content patterns (Google Calendar, ICS links)

    Args:
        html: Raw HTML string

    Returns:
        Clean text string (full, untruncated)
    """
    soup = BeautifulSoup(html, 'html.parser')

    # NOTE: <header> is intentionally NOT in this list. Some events plugins
    # (notably WordPress's "The Events Calendar" / Tribe Events) wrap each
    # event card's title block in a semantic <header>, so stripping all
    # <header> tags would also strip every event title and detail link.
    # Page-level navigation headers are already covered by stripping <nav>,
    # and per-site TRIM_PATTERNS handles whatever boilerplate remains.
    for tag in soup(['script', 'style', 'nav', 'footer',
                     'noscript', 'svg', 'img']):
        tag.decompose()

    # Inline hrefs so the LLM can see pagination URLs
    for a in soup.find_all('a', href=True):
        href = a['href'].strip()
        if href and not href.startswith('#') and not href.startswith('javascript'):
            a.string = f"{a.get_text(strip=True)} [{href}]"

    main = soup.find('main') or soup.find('body')
    text = (main or soup).get_text(separator='\n', strip=True)
    text = re.sub(r'\n{3,}', '\n\n', text)
    
    # Remove repetitive content patterns that bloat the text
    # Remove Google Calendar and ICS export links (they're not events)
    text = re.sub(r'Google Calendar \[http://www\.google\.com/calendar/event\?[^\]]+\]', '', text)
    text = re.sub(r'ICS \[/[^\]]+\?format=ical\]', '', text)
    
    # Clean up extra whitespace after removals
    text = re.sub(r'\n{3,}', '\n\n', text)
    text = re.sub(r'[ \t]+', ' ', text)
    
    return text

# ---------------------------------------------------------------------------
# JSON salvage (a response cut off mid-list)
# ---------------------------------------------------------------------------

def _recover_partial_json(s: str) -> dict | None:
    """
    Salvage a Groq `json_validate_failed` (400) response by trimming back to the
    last complete event in the events array.

    Why: a model can still hit its output limit (config.LLM_MAX_OUTPUT_TOKENS)
    mid-string on a very dense chunk. Groq's JSON-mode validator rejects the truncated output with 400,
    but returns the partial text in `failed_generation`. Most chunks already
    contain several complete events before the cutoff; this recovers them so the
    chunk isn't a total loss.
    """
    if not s:
        return None
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass
    # Truncate after the last complete `}` followed by `,` (end of one event,
    # before the next) and close the array + root object.
    cut = s.rfind('},')
    if cut == -1:
        return None
    try:
        return json.loads(s[:cut + 1] + ']}')
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------------------
# Text chunking
# ---------------------------------------------------------------------------

def _chunk_text(text: str):
    """
    Split text into overlapping windows for multi-call extraction.

    Args:
        text: Full text to chunk

    Yields:
        Tuples of (chunk_str, is_last)
    """
    chunk_size = config.LLM_CHUNK_SIZE
    chunk_overlap = config.LLM_CHUNK_OVERLAP
    step  = chunk_size - chunk_overlap
    total = len(text)
    start = 0
    while start < total:
        end = min(start + chunk_size, total)
        yield text[start:end], (end >= total)
        if end >= total:
            break
        start += step

# ---------------------------------------------------------------------------
# LLM calls
# ---------------------------------------------------------------------------

def build_extraction_prompt(text: str, current_url: str, site_hint: str = '', is_last_chunk: bool = True,
                            extra_hint: str = None) -> str:
    """The exact extraction prompt. Single source of truth: debug/llm.py and tests call this too."""
    if is_last_chunk:
        pagination_instruction = (
            "2. Find the NEXT PAGE URL and put it in 'next_page_url'.\n"
            "   Look for: numbered page links, 'Next' or '>' buttons, 'Load More' links,\n"
            "   or URL patterns like ?page=2. Return the full absolute URL.\n"
            "   If there is no next page, return null.\n"
            "   Links appear as 'Link Text [/path/or/url]' -- use those URLs.\n\n"
        )
    else:
        pagination_instruction = (
            "2. Set 'next_page_url' to null -- pagination is handled separately.\n\n"
        )

    today = datetime.now()
    prompt = (
        f"Today's date is {today:%Y-%m-%d} ({today:%A}).\n"
        f"The following is text scraped from an events page"
        f"{' (' + site_hint + ')' if site_hint else ''}.\n"
        f"Current page URL: {current_url}\n\n"
        "1. Extract all events into the 'events' array.\n"
        "   Each event must have these exact keys:\n"
        "     title       (string)\n"
        "     date        (string, MUST be in YYYY-MM-DD format, e.g. '2026-03-22'. If a date range like 'Oct 17, 2025 - Apr 25, 2026', use the START date)\n"
        "     end_date    (string, YYYY-MM-DD format, or null. Only set if the event is a date range e.g. 'Oct 17, 2025 - Apr 25, 2026' -> '2026-04-25')\n"
        "     time        (string e.g. '8:00 PM', or null. Convert formats like '1:30pm' to '1:30 PM')\n"
        "     description (string or null)\n"
        "     venue       (string or null)\n"
        "     url         (full absolute URL to event detail page, or null. COPY the URL exactly as it appears in the text - do NOT paraphrase or modify it)\n"
        "   IMPORTANT: Times often appear on a separate line after the date, or in formats like\n"
        "   'Mar 20 @ 9:00 am - 5:00 pm' or '9:00 am - 4:00 pm' on the next line after the date.\n"
        "   Always capture the start time if present. Use 12-hour format e.g. '9:00 AM'.\n"
        "   CRITICAL: Date MUST be in YYYY-MM-DD format (e.g. '2026-03-22'), not text format. For date ranges, use the start date.\n"
        "   CRITICAL: For calendar grid layouts, the month is shown at the top of the page. Day numbers in the grid belong to THAT month unless clearly labeled otherwise.\n"
        "   CRITICAL: If a date is shown without a year, pick the year so the event (for a date range: its END date) is today or later; a range that is already running keeps its earlier start date. If a weekday is shown, the date must fall on that weekday.\n"
        + (f"   SITE NOTE: {extra_hint}\n" if extra_hint else "")
        + "\n"
        + pagination_instruction
        + "Respond with ONLY valid JSON in this exact format, no markdown, no explanation:\n"
        '{"events": [...], "next_page_url": "..." or null}\n'
        'Return your response as json only.\n\n'
        f"PAGE TEXT:\n{text}"
    )
    return prompt


def _ask_llm_single(
    text: str,
    current_url: str,
    site_hint: str = '',
    is_last_chunk: bool = True,
    retries: int = None,
    provider: str = None,
    artifact_prefix: str = None,
    chunk_num: int = 1,
    extra_hint: str = None,
    skip_models: tuple = (),
) -> dict:
    """
    Single LLM call for one chunk of page text.
    extra_hint: per-site note from sources.SITE_HINTS, appended to the instructions.
    skip_models: models to avoid for this call (used to retry a suspicious empty result on the fallback model).

    Args:
        text: Cleaned text chunk
        current_url: URL of the page (for context in prompt)
        site_hint: Short label like "Gilbert Gov"
        is_last_chunk: If False, skip pagination search (links only in last chunk)
        retries: Max retry attempts on 503/429 errors (defaults to config.LLM_MAX_RETRIES)

    Returns:
        Dict with 'events' list and 'next_page_url' (str or None)
    """
    if retries is None:
        retries = config.LLM_MAX_RETRIES
    
    prompt = build_extraction_prompt(text, current_url, site_hint, is_last_chunk, extra_hint)

    for attempt in range(retries):
        try:
            content = call_llm(
                messages=[{'role': 'user', 'content': prompt}],
                call_type='scraping',
                temperature=0.1,
                response_format=EVENT_SCHEMA,
                provider=provider,
                skip_models=skip_models,
            )
            parsed = json.loads(content)
            # Save artifacts on success (must not break the scrape under any circumstance)
            if artifact_prefix:
                try:
                    from scrape import artifacts as artifact_store
                    key, fname_base = artifact_prefix.rsplit('/', 1)
                    artifact_store.save(key, f'{fname_base}_chunk_{chunk_num}.txt', text)
                    artifact_store.save(key, f'{fname_base}_chunk_{chunk_num}_prompt.txt', prompt)
                    artifact_store.save(key, f'{fname_base}_chunk_{chunk_num}_response.json', content)
                except Exception as e:
                    log.warning(f"Artifact write failed: {e}")
            return parsed
        except openai.RateLimitError:
            # Rate limiting is handled inside call_llm() (key switching + waiting).
            # If we get here, all keys are exhausted and no fallback succeeded.
            raise
        except openai.BadRequestError as e:
            body = getattr(e, 'body', None) or {}
            # openai SDK already unwraps {"error": {...}} into e.body; accept both shapes.
            err_obj = body.get('error', body) if isinstance(body, dict) else {}
            failed_gen = err_obj.get('failed_generation') if isinstance(err_obj, dict) else None
            recovered = _recover_partial_json(failed_gen) if failed_gen else None
            if recovered and recovered.get('events'):
                n = len(recovered['events'])
                log.warning(f"json_validate_failed: salvaged {n} events from partial response")
                print(f"\n    json_validate_failed: salvaged {n} events from partial response")
                return recovered
            # gpt-oss models sometimes return an empty generation under JSON mode;
            # that's transient, so retry it instead of losing the chunk.
            code = err_obj.get('code') if isinstance(err_obj, dict) else None
            if code == 'json_validate_failed' and not failed_gen and attempt < retries - 1:
                log.warning("json_validate_failed with empty output, retrying chunk")
                print("\n    empty JSON response, retrying...", end='  ')
                continue
            raise
        except Exception as e:
            err = str(e)
            if '503' in err and attempt < retries - 1:
                wait = config.LLM_RETRY_BASE_DELAY * (attempt + 1)
                log.warning(f"503 error, retrying in {wait}s...")
                print(f"\n    503 error, retrying in {wait}s...")
                time.sleep(wait)
            else:
                raise


_DATEISH = re.compile(r'\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}\b|\b\d{1,2}/\d{1,2}\b|\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}(?::\d{2})?\s*[ap]\.?m\b', re.I)


def _single_with_empty_retry(chunk, current_url, site_hint, **kw):
    """One chunk; if the model returns NO events although the text is full of dates/times, retry once on the
    fallback model. (Seen Nov 2026: gpt-oss returned [] instantly for a 21-event library page.) This adds an
    LLM call only for suspicious empty results, so it stays within the 'don't add extra LLM calls' spirit."""
    result = _ask_llm_single(chunk, current_url, site_hint, **kw)
    if not result.get('events') and len(_DATEISH.findall(chunk)) >= 6 and len(config.LLM_SCRAPING_MODELS) > 1:
        log.warning("0 events from a date-rich chunk; retrying on the fallback model")
        print("\n    0 events from a date-rich chunk -> retrying on fallback model", end='  ')
        try:
            retry = _ask_llm_single(chunk, current_url, site_hint, skip_models=(config.LLM_SCRAPING_MODELS[0],), **kw)
            if retry.get('events'):
                return retry
        except Exception as e:   # retry is best-effort: never turn a successful (empty) result into a failure
            log.warning(f"fallback retry failed: {e}")
    return result


def ask_llm(text: str, current_url: str, site_hint: str = '', retries: int = None, provider: str = None,
            artifact_prefix: str = None, extra_hint: str = None) -> dict:
    """
    Extract events from page text, chunking automatically for large pages.

    Single call for pages <= config.LLM_CHUNK_SIZE chars. For larger pages, splits into
    overlapping chunks, merges results, and deduplicates by (title, date, time).

    Args:
        text: Full cleaned page text from clean_html()
        current_url: URL of the page being parsed
        site_hint: Short label for the LLM prompt
        retries: Passed through to each single-chunk call (defaults to config.LLM_MAX_RETRIES)

    Returns:
        Dict with 'events' (deduplicated list) and 'next_page_url' (str or None)
    """
    if retries is None:
        retries = config.LLM_MAX_RETRIES
    
    if len(text) <= config.LLM_CHUNK_SIZE:
        return _single_with_empty_retry(text, current_url, site_hint,
                                        is_last_chunk=True, retries=retries, provider=provider,
                                        artifact_prefix=artifact_prefix, chunk_num=1, extra_hint=extra_hint)

    chunks = list(_chunk_text(text))
    n = len(chunks)
    log.info(f"Large page: {len(text)} chars -> {n} chunks")
    print(f"\n    large page: {len(text)} chars -> {n} chunks", end='  ')

    all_events  = []
    seen_keys = set()
    next_page_url = None
    failed_chunks = 0
    last_error = None

    for i, (chunk, is_last) in enumerate(chunks):
        if i > 0:
            time.sleep(config.LLM_CHUNK_DELAY)
        try:
            result = _single_with_empty_retry(chunk, current_url, site_hint,
                                              is_last_chunk=is_last, retries=retries, provider=provider,
                                              artifact_prefix=artifact_prefix, chunk_num=i + 1, extra_hint=extra_hint)
        except Exception as e:
            # Don't let one failed chunk kill the entire page — log and continue.
            log.warning(f"Chunk {i+1}/{n} failed: {e}")
            print(f"\n    chunk {i+1}/{n} failed (continuing): {str(e)[:80]}")
            failed_chunks += 1
            last_error = e
            continue

        for ev in result.get('events', []):
            # Dedupe across overlapping chunks by (title, date, time): recurring events keep their other
            # dates and sessions. A copy WITHOUT a time is dropped if the same (title, date) has a timed copy,
            # and a timed copy replaces an earlier untimed one (overlap often loses the time line).
            title = (ev.get('title') or '').strip().lower()
            if not title:
                continue
            day = (ev.get('date') or '').strip()
            tm = re.sub(r'\s+', '', (ev.get('time') or '').lower()).lstrip('0')
            key = (title, day, tm)
            if key in seen_keys:
                continue
            if not tm and any(k[0] == title and k[1] == day for k in seen_keys):
                continue
            if tm and (title, day, '') in seen_keys:
                seen_keys.discard((title, day, ''))
                all_events = [e for e in all_events if not ((e.get('title') or '').strip().lower() == title
                                                            and (e.get('date') or '').strip() == day and not e.get('time'))]
            seen_keys.add(key)
            all_events.append(ev)

        if is_last:
            next_page_url = result.get('next_page_url')

    # Partial failures are salvaged above, but if EVERY chunk failed the page
    # produced nothing -- surface the error instead of reporting 0 events as success.
    if failed_chunks == n:
        raise RuntimeError(f"All {n} chunks failed; last error: {last_error}") from last_error

    return {'events': all_events, 'next_page_url': next_page_url}

# ---------------------------------------------------------------------------
# Page fetchers
# ---------------------------------------------------------------------------

def fetch_requests(url: str, user_agent: str | None = None) -> str:
    """
    Fetch a page or feed without a browser (no JavaScript). Used by every non-Selenium source.

    If the site refuses (403 blocked, 429 too many requests, 404, 5xx...) or doesn't answer, wait
    10 seconds and try once more; if it fails again, raise. That way a block is recorded as a failed
    scrape instead of the site's error page being handed to the LLM as if it were the event page.
    SSL verification is disabled (some small sites have broken certificates).
    user_agent: override the default browser-like User-Agent (a few firewalls block that one).
    """
    urllib3.disable_warnings()
    for attempt in (1, 2):
        try:
            r = requests.get(url, timeout=30, verify=False, headers={'User-Agent': user_agent or _SPOOF_UA})
            r.raise_for_status()
            return r.text
        except requests.RequestException:
            if attempt == 2:
                raise
            time.sleep(10)


# Module-level Selenium driver -- reused within a single site's page loop,
# closed and reopened between sites via fetch_selenium.
# Thread safety: Protected by a lock to prevent concurrent access
_selenium_driver = None
_driver_lock = threading.Lock()


def get_driver():
    """
    Create (or return existing) headless Chrome WebDriver.

    Uses `chromedriver` from PATH, else /usr/bin/chromedriver (no network downloads).
    
    Thread-safe: Uses a lock to prevent concurrent driver creation.
    """
    global _selenium_driver
    with _driver_lock:
        if _selenium_driver is None:
            from selenium import webdriver
            from selenium.webdriver.chrome.service import Service
            from selenium.webdriver.chrome.options import Options
            options = Options()
            options.add_argument('--headless')
            options.add_argument('--no-sandbox')
            options.add_argument('--disable-dev-shm-usage')
            options.add_argument('--ignore-certificate-errors')
            options.add_argument('--disable-gpu')
            options.add_argument('--window-size=1920,1080')
            options.add_experimental_option('excludeSwitches', ['enable-logging'])
            service = Service(shutil.which('chromedriver') or '/usr/bin/chromedriver')
            _selenium_driver = webdriver.Chrome(service=service, options=options)
            _selenium_driver.set_page_load_timeout(30)
            log.info("Created new Selenium WebDriver instance")
        return _selenium_driver


def close_driver():
    """
    Quit Chrome and release the driver reference.
    
    Thread-safe: Uses a lock to prevent concurrent access.
    """
    global _selenium_driver
    with _driver_lock:
        if _selenium_driver:
            _selenium_driver.quit()
            _selenium_driver = None
            log.info("Closed Selenium WebDriver")


def fetch_selenium(url: str, wait: int = 6, scroll_passes: int = 10) -> str:
    """
    Fetch a URL using Selenium with CDP user-agent spoofing.

    Closes and reopens the driver between sites to reset Akamai session state.
    CDP override patches both the HTTP User-Agent header and JS navigator.userAgent.

    Args:
        url: URL to fetch
        wait: Seconds to sleep after page load for JS rendering
        scroll_passes: Number of times to scroll to bottom (for lazy-loading pages)

    Returns:
        Page HTML string
    """
    close_driver()
    driver = get_driver()

    driver.execute_cdp_cmd('Network.setUserAgentOverride', {
        'userAgent': _SPOOF_UA,
        'acceptLanguage': 'en-US,en;q=0.9',
        'platform': 'Win32',
    })

    try:
        driver.get(url)
    except Exception as e:
        # TimeoutException on slow pages -- partial HTML is still useful
        # Log the error but continue with whatever HTML was loaded
        log.warning(f"Page load timeout/error (continuing with partial HTML): {type(e).__name__}")
        print(f"    Page load timeout/error (continuing with partial HTML): {type(e).__name__}")

    time.sleep(wait)

    # Scroll repeatedly to trigger lazy-loading
    last_height = 0
    for _ in range(scroll_passes):
        driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        time.sleep(2)
        new_height = driver.execute_script("return document.body.scrollHeight")
        if new_height == last_height:
            break  # No new content loaded
        last_height = new_height

    return driver.page_source


_CANCELLED = re.compile(r'\s*\W*\s*cancell?ed\b', re.I)


def apply_event_filters(key: str, events: list[dict]) -> tuple[list[dict], int]:
    """Drop cancelled events (title starts with "Canceled"/"Cancelled"), then apply the source's
    EVENT_FILTERS entry (sources.py). For ANY source type.
    'exclude': regex; drop events whose title, description or venue match it.
    'include': regex; keep only events whose title, description or venue match it.
    Returns (kept_events, number_dropped)."""
    from sources import EVENT_FILTERS
    # Always, for every source: sites mark cancelled events in the title ("Canceled: ...", "CANCELLED - ...")
    kept = [ev for ev in events if not _CANCELLED.match(ev.get('title') or '')]
    dropped = len(events) - len(kept)
    events = kept
    f = EVENT_FILTERS.get(key)
    if not f:
        return events, dropped
    # re.M: ^ and $ match per line, so a pattern like '^Museum Closed$' can target the title alone
    inc = re.compile(f['include'], re.I | re.M) if f.get('include') else None
    exc = re.compile(f['exclude'], re.I | re.M) if f.get('exclude') else None
    kept = []
    for ev in events:
        text = f"{ev.get('title') or ''}\n{ev.get('description') or ''}\n{ev.get('venue') or ''}"
        if (inc and not inc.search(text)) or (exc and exc.search(text)):
            continue
        kept.append(ev)
    return kept, dropped + len(events) - len(kept)


def beyond_lookahead(day) -> bool:
    """True if a date/datetime (or 'YYYY-MM-DD' string) is later than today + config.LOOKAHEAD_DAYS.
    The single look-ahead check, used when saving events and by the test tools."""
    from datetime import date, timedelta
    if isinstance(day, str):
        day = date.fromisoformat(day[:10])
    elif isinstance(day, datetime):
        day = day.date()
    return day > date.today() + timedelta(days=config.LOOKAHEAD_DAYS)
