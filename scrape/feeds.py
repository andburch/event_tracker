"""
Feed sources: read events straight from a site's RSS or iCal feed. No HTML cleaning, no LLM.

Used when a site publishes a calendar feed (pagination config {'type': 'feed', ...} in sources.py).
Feeds give exact titles, dates, times and links, cost no Groq tokens, and can't hallucinate.
The events returned have the same keys the LLM produces (title, date, end_date, time, description,
venue, url), so they go through the same parse/dedupe/save path in llm_scraper.scrape_and_save().

Config keys (all optional except 'format'):
    'format':     'rss' or 'ics'
    'feeds':      list of feed URLs, or of {'url': ..., 'venue': ...} (default venue for that feed's
                  events). If omitted, the source's start URL is the only feed.
    'when':       RSS only. 'text' (default): find the date/time in the item title, else its description.
                  'pubdate': the item's pubDate IS the event start (some calendars publish it that way).
    (To filter events by text, e.g. towns or meetings, use EVENT_FILTERS in sources.py: it applies to all sources.)
    'delay':      seconds between a source's feeds/pages (default 2).
    'page_param': the feed is paged (e.g. 'page' -> url&page=1, 2, ...). Pages are read until one is empty
                  or reaches past config.LOOKAHEAD_DAYS.
    'venue':      default venue for all items (a feed's own 'venue' or an iCal LOCATION wins).

Failure is loud: if every feed fails, this raises. If only some fail, the error is printed, logged
and returned in the stats, and the events from the working feeds are kept.
"""
import html as _html
import logging
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import feedparser
import requests

log = logging.getLogger(__name__)
LOCAL_TZ = ZoneInfo('America/Phoenix')
MAX_FEED_PAGES = 30   # safety cap for paged feeds
_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
       '(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36')
_MONTHS = {m: i for i, m in enumerate(
    ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'], 1)}

# Date (+ optional time) patterns found in feed text, most specific first.
_TIME = r'(\d{1,2}(?::\d{2})?\s*[ap]\.?m\.?)'
_DATE_PATTERNS = [
    # 12/03/2026 6:30 PM
    (re.compile(r'\b(\d{1,2})/(\d{1,2})/(\d{4})(?:,?\s+' + _TIME + r')?', re.I), 'mdy'),
    # November 27, 2026 7:30 PM  /  Nov 27, 2026
    (re.compile(r'\b([a-z]{3,9})\.?\s+(\d{1,2}),\s*(\d{4})(?:,?\s+(?:at\s+)?' + _TIME + r')?', re.I), 'Mdy'),
    # 1 Nov 2026, 9:00am
    (re.compile(r'\b(\d{1,2})\s+([a-z]{3,9})\.?\s+(\d{4})(?:,?\s+' + _TIME + r')?', re.I), 'dMy'),
]


def _clean(s: str) -> str:
    """HTML -> plain text, whitespace collapsed."""
    s = re.sub(r'<br\s*/?>|</p>|</div>|</li>', '\n', s or '', flags=re.I)
    s = _html.unescape(re.sub(r'<[^>]+>', ' ', s))
    return re.sub(r'[ \t\r\f\v]+', ' ', re.sub(r'\n\s*\n+', '\n', s)).strip()


def _fmt_time(t: str | None) -> str | None:
    """'6:30pm' / '9 a.m.' -> '6:30 PM' / '9:00 AM'."""
    if not t:
        return None
    m = re.match(r'(\d{1,2})(?::(\d{2}))?\s*([ap])', t.strip(), re.I)
    if not m:
        return None
    return f"{int(m.group(1))}:{m.group(2) or '00'} {m.group(3).upper()}M"


def _find_dates(text: str) -> list[tuple[date, str | None, int]]:
    """All (date, time, position) matches in text, in reading order. Invalid dates are skipped."""
    found = []
    for rx, kind in _DATE_PATTERNS:
        for m in rx.finditer(text):
            try:
                if kind == 'mdy':
                    d = date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
                else:
                    mon, day = (m.group(1), m.group(2)) if kind == 'Mdy' else (m.group(2), m.group(1))
                    mi = _MONTHS.get(mon[:3].lower())
                    if not mi:
                        continue
                    d = date(int(m.group(3)), mi, int(day))
            except ValueError:
                continue
            if any(abs(p - m.start()) < 3 for _, _, p in found):   # same spot matched by two patterns
                continue
            found.append((d, _fmt_time(m.group(4)), m.start()))
    return sorted(found, key=lambda x: x[2])


def _when_from_text(text: str) -> tuple[date | None, str | None, date | None]:
    """Start date, start time and end date from a title/description.
    End date only when the text reads as a range: '<date> ... - <date>' within a short span."""
    ds = _find_dates(text)
    if not ds:
        return None, None, None
    start_d, start_t, pos = ds[0]
    end_d = None
    if len(ds) > 1:
        between = text[pos:ds[1][2]]
        if len(between) < 40 and re.search(r'[-–—]|\bto\b|\bthrough\b|\buntil\b', between, re.I) \
                and ds[1][0] > start_d:
            end_d = ds[1][0]
    return start_d, start_t, end_d


def _fetch(url: str) -> str:
    """GET with one retry: some city sites throttle bursts of requests (tempe.gov: 9 of 13 feeds failed
    when re-run back to back)."""
    import time
    for attempt in (1, 2):
        try:
            r = requests.get(url, headers={'User-Agent': _UA}, timeout=30)
            r.raise_for_status()
            return r.text
        except requests.RequestException:
            if attempt == 2:
                raise
            time.sleep(10)


# --------------------------------------------------------------------------- RSS

def _rss_items(raw: str, cfg: dict, feed_venue: str) -> tuple[list[dict], int]:
    """Returns (events, items_without_a_date)."""
    parsed = feedparser.parse(raw)
    if parsed.bozo and not parsed.entries:
        raise ValueError(f"not a readable feed ({parsed.bozo_exception})")
    out, undated = [], 0
    for e in parsed.entries:
        title = _clean(e.get('title', ''))
        desc = _clean(e.get('summary', '') or e.get('description', ''))
        if cfg.get('when') == 'pubdate':
            pp = e.get('published_parsed')
            if not pp:
                undated += 1
                continue
            dt = datetime(*pp[:6], tzinfo=timezone.utc).astimezone(LOCAL_TZ)
            start_d, start_t, end_d = dt.date(), _fmt_time(dt.strftime('%I:%M%p')), None
            if dt.hour == 0 and dt.minute == 0:
                start_t = None
        else:
            start_d, start_t, end_d = _when_from_text(title)
            if start_d is None:
                start_d, start_t, end_d = _when_from_text(desc)
        if start_d is None:
            undated += 1
            continue
        # "Title (12/03/2026 6:30 PM - 8:30 PM)": the date in parentheses is noise in the title
        title = re.sub(r'\s*\((?=[^)]*\d{4})[^)]*\)\s*$', '', title).strip() or title
        out.append(dict(title=title, date=start_d.isoformat(), end_date=end_d.isoformat() if end_d else None,
                        time=start_t, description=desc[:500] or None, venue=feed_venue or None,
                        url=e.get('link') or None))
    return out, undated


# --------------------------------------------------------------------------- iCal

def _ics_unfold(raw: str) -> list[str]:
    lines = []
    for line in raw.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        if line[:1] in (' ', '\t') and lines:
            lines[-1] += line[1:]
        else:
            lines.append(line)
    return lines


def _ics_text(v: str) -> str:
    return v.replace('\\n', '\n').replace('\\N', '\n').replace('\\,', ',').replace('\\;', ';').replace('\\\\', '\\')


def _ics_dt(params: str, value: str) -> tuple[datetime | date | None, bool]:
    """(local datetime or date, is_all_day). Returns (None, False) if unparseable."""
    try:
        if 'VALUE=DATE' in params.upper() and 'DATE-TIME' not in params.upper() or re.fullmatch(r'\d{8}', value):
            return datetime.strptime(value[:8], '%Y%m%d').date(), True
        dt = datetime.strptime(value[:15], '%Y%m%dT%H%M%S')
        if value.endswith('Z'):
            return dt.replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ), False
        m = re.search(r'TZID=([^;:]+)', params)
        if m:
            try:
                return dt.replace(tzinfo=ZoneInfo(m.group(1).strip('"'))).astimezone(LOCAL_TZ), False
            except Exception:
                pass
        return dt.replace(tzinfo=LOCAL_TZ), False   # floating time: assume local
    except ValueError:
        return None, False


def _ics_items(raw: str, cfg: dict, feed_venue: str) -> tuple[list[dict], int, int]:
    """Returns (events, undated, recurring_skipped). Recurring masters (RRULE) are skipped and
    counted: most calendar plugins export one VEVENT per occurrence; Google exports rules, which
    would need expansion (use the LLM path on the Google agenda page for those sources)."""
    out, undated, recurring = [], 0, 0
    ev = None
    in_alarm = False
    for line in _ics_unfold(raw):
        if line == 'BEGIN:VALARM':      # an alarm's DESCRIPTION/SUMMARY isn't the event's
            in_alarm = True
        elif line == 'END:VALARM':
            in_alarm = False
        elif in_alarm:
            continue
        elif line == 'BEGIN:VEVENT':
            ev = {}
        elif line == 'END:VEVENT' and ev is not None:
            if 'RRULE' in ev:
                recurring += 1
            elif ev.get('STATUS', ('', ''))[1].upper() != 'CANCELLED':
                start, all_day = _ics_dt(*ev.get('DTSTART', ('', '')))
                if start is None:
                    undated += 1
                else:
                    end_d = None
                    if 'DTEND' in ev:
                        end, _ = _ics_dt(*ev['DTEND'])
                        if end is not None:
                            end_day = end if isinstance(end, date) and not isinstance(end, datetime) else end.date()
                            if all_day:
                                end_day -= timedelta(days=1)      # all-day DTEND is exclusive
                            start_day = start if all_day else start.date()
                            if end_day > start_day:
                                end_d = end_day
                    start_day = start if all_day else start.date()
                    out.append(dict(
                        title=_clean(_ics_text(ev.get('SUMMARY', ('', ''))[1])),
                        date=start_day.isoformat(), end_date=end_d.isoformat() if end_d else None,
                        time=None if all_day else _fmt_time(start.strftime('%I:%M%p')),
                        description=_clean(_ics_text(ev.get('DESCRIPTION', ('', ''))[1]))[:500] or None,
                        venue=_ics_text(ev.get('LOCATION', ('', ''))[1]).strip() or feed_venue or None,
                        url=ev.get('URL', ('', ''))[1].strip() or None))
            ev = None
        elif ev is not None and ':' in line:
            head, value = line.split(':', 1)
            name, _, params = head.partition(';')
            ev.setdefault(name.upper(), (params, value))
    return out, undated, recurring


# --------------------------------------------------------------------------- entry point

def _page_urls(url: str, cfg: dict):
    """The URLs to read for one feed: just `url`, or, when cfg['page_param'] is set, url&page=1, 2, ...
    (the caller stops when a page is empty or reaches past the look-ahead window)."""
    if not cfg.get('page_param'):
        yield url
        return
    sep = '&' if '?' in url else '?'
    for p in range(1, MAX_FEED_PAGES + 1):
        yield f"{url}{sep}{cfg['page_param']}={p}"


def fetch_feed_events(key: str, start_url: str, cfg: dict) -> tuple[list[dict], dict]:
    """Read every configured feed (and every page of a paged feed). Returns (events, stats).
    Raises if every feed fails."""
    import time
    import config as app_config
    fmt = cfg.get('format', 'rss')
    if fmt not in ('rss', 'ics'):
        raise ValueError(f"{key}: feed format must be 'rss' or 'ics', not {fmt!r}")
    feeds = cfg.get('feeds') or [start_url]
    until = (datetime.now(LOCAL_TZ).date() + timedelta(days=app_config.LOOKAHEAD_DAYS)).isoformat()

    stats = dict(feeds=len(feeds), pages=0, items=0, kept=0, undated=0,
                 recurring_skipped=0, duplicates=0, errors=[])
    events, seen, raws = [], set(), []
    failed_feeds = 0
    for f in feeds:
        url, venue = (f['url'], f.get('venue', cfg.get('venue', ''))) if isinstance(f, dict) else (f, cfg.get('venue', ''))
        feed_worked = False
        for page_url in _page_urls(url, cfg):
            if raws or stats['errors']:
                time.sleep(cfg.get('delay', 2))   # be polite to sites with several feeds or pages
            try:
                raw = _fetch(page_url)
                if fmt == 'rss':
                    items, undated = _rss_items(raw, cfg, venue); recurring = 0
                else:
                    items, undated, recurring = _ics_items(raw, cfg, venue)
            except Exception as e:
                msg = f"{page_url}: {type(e).__name__}: {e}"[:300]
                stats['errors'].append(msg)
                log.warning(f"[{key}] feed failed: {msg}")
                print(f"\n    WARNING: feed failed: {msg}")
                break
            feed_worked = True
            raws.append((page_url, raw))
            stats['pages'] += 1
            stats['items'] += len(items) + undated + recurring
            stats['undated'] += undated
            stats['recurring_skipped'] += recurring
            for ev in items:
                k = (ev.get('url') or ev['title'].lower(), ev['date'], ev.get('time'))
                if k in seen:                      # same event listed in several feeds or pages
                    stats['duplicates'] += 1
                    continue
                seen.add(k)
                events.append(ev)
            # Stop at an empty page, or once a whole page is past the window (a single odd date can't end it early)
            if not items or min(ev['date'] for ev in items) > until:
                break
        if not feed_worked:
            failed_feeds += 1
    if failed_feeds == len(feeds):
        raise RuntimeError(f"all {len(feeds)} feed(s) failed: " + ' | '.join(stats['errors'])[:500])
    stats['kept'] = len(events)
    if stats['recurring_skipped']:
        print(f"\n    NOTE: skipped {stats['recurring_skipped']} recurring (RRULE) entries; not expanded", end='')
    try:
        from scrape import artifacts as artifact_store
        for i, (u, raw) in enumerate(raws, 1):
            artifact_store.save(key, f'feed_{i}.{"xml" if fmt == "rss" else "ics"}', raw)
    except Exception as e:
        log.warning(f"feed artifact write failed: {e}")
    return events, stats


def show_feed(key: str, url: str, cfg: dict) -> None:
    """Print what a feed source would save (after EVENT_FILTERS). Used by the test and debug tools."""
    from scrape.core import apply_event_filters
    events, stats = fetch_feed_events(key, url, cfg)
    events, dropped = apply_event_filters(key, events)
    for e in events:
        end = f"  -> {e['end_date']}" if e.get('end_date') else ''
        print(f"  {e['date']} {e.get('time') or 'TBA':>8}  {e['title'][:60]:60}  {e.get('venue') or ''}"[:140] + end)
    print(f"\n  {len(events)} events (filtered out {dropped})  |  feed stats: {stats}")
