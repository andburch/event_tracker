"""
server/app.py — Flask web application for the Phoenix Events Recommender.

Routes
------
GET  /           Event listing with source filter, date range filter, sort order
POST /feedback   Record a thumbs-up / thumbs-down for an event
GET  /health     Scraper health dashboard (yield trends, error rates)
GET  /calendar   Monthly calendar view of events
GET  /profile    View user taste profile and feedback history
POST /profile    Save updated taste_prompt
GET  /api/events Upcoming events as JSON (for the Telegram bot)
POST /pin        Pin/unpin an event (toggle, or an explicit "pinned")
POST /score      Start a background scoring run (score_events.py)
GET  /llm-usage  LLM token usage dashboard
POST /profile/summary  Save a hand-edited preference summary
GET  /shortlist.ics, /event/<id>.ics  Calendar files for pinned events / one event

Run with:
    python server/app.py
Server starts on http://localhost:5000
"""

from flask import Flask, render_template, request, jsonify, redirect, Response
from types import SimpleNamespace
from urllib.parse import urlencode
import sys
import os

# Add project root to path so imports work when running from the server/ directory
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database.models import (
    Session, Event, FeedbackHistory, UserProfile,
    PreferenceProfileHistory, ScraperRun, LLMCall, GroqModelLimit, GroqRateLimitEvent,
    utcnow,
)
from recommender.llm_filter import score_events, maybe_update_preference_summary
from datetime import datetime, timedelta, date
import calendar
from sqlalchemy import func, or_
from sources import SITES, SOURCE_NAMES, SOURCE_COLORS, SOURCE_URLS
import config

app = Flask(__name__)


# ---------------------------------------------------------------------------
# Phoenix timezone helpers
# ---------------------------------------------------------------------------
# Phoenix does not observe DST — America/Phoenix is UTC-7 year-round (MST),
# so we can convert to/from UTC with a fixed 7h offset without pytz or
# zoneinfo. All metadata timestamps in the database (llm_calls, scraper_runs,
# feedback_history, preference_profile_history, groq_rate_limit_events, etc.)
# are stored as naive UTC via utcnow(); the UI converts them to
# Phoenix local time for display via the phoenix_time Jinja filter.
#
# NOTE: Event.date is a SEPARATE concept — those values are Phoenix local
# already (scraped verbatim from Phoenix-area websites), so they are NOT
# run through this conversion. See `index.html` / `calendar.html` where
# `event.date` is rendered with raw strftime.
#
# The sentinel time 12:34 (see CLAUDE.md) means "no specific time given" —
# treat those events as all-day when exporting to GCal/ICS.

_PHOENIX_UTC_OFFSET = timedelta(hours=7)


def phoenix_now() -> datetime:
    """Return the current time as a naive Phoenix datetime."""
    return utcnow() - _PHOENIX_UTC_OFFSET


def phoenix_time_filter(dt: datetime, fmt: str = '%Y-%m-%d %H:%M:%S') -> str:
    """
    Jinja filter: convert a UTC datetime to Phoenix time and format it.

    Usage in templates:
        {{ some_utc_datetime | phoenix_time }}
        {{ some_utc_datetime | phoenix_time('%m-%d %H:%M') }}

    Returns an empty string for None so templates don't have to guard.
    """
    if dt is None:
        return ''
    return (dt - _PHOENIX_UTC_OFFSET).strftime(fmt)


def _today_start() -> datetime:
    """Midnight today (local Phoenix time). Use this, not now(), for "upcoming" cutoffs, so today's
    no-time events (stored at 12:34) don't vanish at 12:34 PM."""
    return datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)


def _sources_for_filter(session) -> list:
    """Source keys that have events, sorted by display name (the source filter dropdowns)."""
    keys = [row[0] for row in session.query(Event.source).distinct().all()]
    return sorted(keys, key=lambda key: SOURCE_NAMES.get(key, key))


def _is_paused(key) -> bool:
    """A source whose note (SITES[key][5]) starts with "PAUSED" is kept in config but not scheduled."""
    return (SITES[key][5] or '').upper().startswith('PAUSED')


def _display_name_key(key) -> str:
    return SOURCE_NAMES.get(key, key).lower()


def _is_all_day(dt: datetime) -> bool:
    """Events with the 12:34 sentinel time are treated as all-day."""
    return dt.hour == 12 and dt.minute == 34


def _description_with_source(event) -> str:
    """The event's description (first 1500 characters), then a blank line and 'Source: <url>'.
    Either part may be missing; '' if both are. Used by the Google Calendar link and the .ics files."""
    parts = []
    if event.description:
        parts.append(event.description[:1500])
    if event.url:
        if parts:
            parts.append('\n\n')
        parts.append(f'Source: {event.url}')
    return ''.join(parts)


def event_to_gcal_url(event) -> str:
    """
    Build a Google Calendar render-template URL that pre-fills a new event.

    Clicking the returned URL opens Google Calendar in a new tab with the
    title, date/time, description, and location already populated — the user
    just has to click Save.

    All-day events use the YYYYMMDD date format (end date is exclusive, so
    we add one day). Timed events default to a 2-hour block because the
    scraper rarely captures an end time.
    """
    start = event.date
    if _is_all_day(start):
        start_str = start.strftime('%Y%m%d')
        end_str = (start + timedelta(days=1)).strftime('%Y%m%d')
    else:
        end = start + timedelta(hours=2)
        start_str = start.strftime('%Y%m%dT%H%M%S')
        end_str = end.strftime('%Y%m%dT%H%M%S')

    params = {
        'action': 'TEMPLATE',
        'text': event.title or 'Event',
        'dates': f'{start_str}/{end_str}',
        'ctz': 'America/Phoenix',
    }

    details = _description_with_source(event)
    if details:
        params['details'] = details

    if event.venue:
        params['location'] = event.venue

    return 'https://calendar.google.com/calendar/render?' + urlencode(params)


def _ics_escape(s) -> str:
    """Escape text for insertion into an ICS property value per RFC 5545."""
    if s is None:
        return ''
    return (
        str(s)
        .replace('\\', '\\\\')
        .replace(';', '\\;')
        .replace(',', '\\,')
        .replace('\r\n', '\\n')
        .replace('\n', '\\n')
        .replace('\r', '\\n')
    )


def _ics_fold(line: str) -> str:
    """
    RFC 5545 line folding: lines longer than 75 octets must be split, with
    continuation lines starting with a single space. Most modern clients
    tolerate long lines, but folding is cheap and avoids surprises.
    """
    if len(line) <= 75:
        return line
    chunks = [line[:75]]
    rest = line[75:]
    while rest:
        chunks.append(' ' + rest[:74])
        rest = rest[74:]
    return '\r\n'.join(chunks)


@app.template_filter('event_when')
def event_when(dt):
    """'Nov 28, 2026 at 04:00 PM', or 'Nov 28, 2026 · Time TBA' for the 12:34 no-time sentinel."""
    return dt.strftime('%b %d, %Y') + (' · Time TBA' if _is_all_day(dt) else dt.strftime(' at %I:%M %p'))


@app.template_filter('event_chip_time')
def event_chip_time(dt):
    """Calendar-grid prefix: '4:00PM' or 'TBA' for no-time events."""
    return 'TBA' if _is_all_day(dt) else dt.strftime('%I:%M%p').lstrip('0')


@app.template_filter('short_error')
def short_error(msg):
    """Pull the human-readable 'message' out of a raw API error string."""
    import re
    m = re.search(r"""'message':\s*(["'])(.*?)\1\s*,\s*'type'""", msg or '')
    return (m.group(2) if m else (msg or '—'))[:160]


def events_to_ics(events, calendar_name: str = 'Phoenix Events') -> str:
    """
    Build a minimal RFC 5545 ICS calendar containing the given events.

    Timed events are converted from Phoenix local time to UTC via the fixed
    +7h offset and emitted with the `Z` suffix, so no VTIMEZONE block is
    required. All-day events use `VALUE=DATE` with an exclusive end date.

    The returned string is ready to be served with
    `Content-Type: text/calendar`.
    """
    now_utc_stamp = utcnow().strftime('%Y%m%dT%H%M%SZ')

    lines = [
        'BEGIN:VCALENDAR',
        'VERSION:2.0',
        'PRODID:-//Phoenix Events Recommender//EN',
        'CALSCALE:GREGORIAN',
        'METHOD:PUBLISH',
        f'X-WR-CALNAME:{_ics_escape(calendar_name)}',
    ]

    for ev in events:
        if _is_all_day(ev.date):
            dtstart_line = f'DTSTART;VALUE=DATE:{ev.date.strftime("%Y%m%d")}'
            dtend_line = f'DTEND;VALUE=DATE:{(ev.date + timedelta(days=1)).strftime("%Y%m%d")}'
        else:
            start_utc = ev.date + _PHOENIX_UTC_OFFSET
            end_utc = start_utc + timedelta(hours=2)
            dtstart_line = f'DTSTART:{start_utc.strftime("%Y%m%dT%H%M%SZ")}'
            dtend_line = f'DTEND:{end_utc.strftime("%Y%m%dT%H%M%SZ")}'

        # Compose description: event body + source URL footer
        description = _description_with_source(ev)

        event_lines = [
            'BEGIN:VEVENT',
            f'UID:phoenix-events-{ev.id}@localhost',
            f'DTSTAMP:{now_utc_stamp}',
            dtstart_line,
            dtend_line,
            f'SUMMARY:{_ics_escape(ev.title)}',
        ]
        if description:
            event_lines.append(f'DESCRIPTION:{_ics_escape(description)}')
        if ev.venue:
            event_lines.append(f'LOCATION:{_ics_escape(ev.venue)}')
        if ev.url:
            event_lines.append(f'URL:{ev.url}')
        event_lines.append('END:VEVENT')

        lines.extend(_ics_fold(l) for l in event_lines)

    lines.append('END:VCALENDAR')
    return '\r\n'.join(lines) + '\r\n'


# Register Jinja filters so templates can write `{{ event | gcal_url }}` and
# `{{ ts | phoenix_time('%m-%d %H:%M') }}` without extra route-side plumbing.
app.jinja_env.filters['gcal_url'] = event_to_gcal_url
app.jinja_env.filters['phoenix_time'] = phoenix_time_filter


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route('/')
def index():
    """
    Main event listing page.

    Query parameters:
        sources     (multi-value) — Filter to specific source codes
        start_date  (YYYY-MM-DD)  — Only show events on or after this date
        end_date    (YYYY-MM-DD)  — Only show events on or before this date
        sort        'date'|'score' — Sort order (default: date)

    Events are scored via score_events() which reads cached Event.score values.
    No live LLM calls happen here.
    """
    session = Session()
    try:
        selected_sources = request.args.getlist('sources')  # Empty list = show all
        start_date = request.args.get('start_date', '')
        end_date   = request.args.get('end_date', '')
        sort_by    = request.args.get('sort', 'date')

        # Base query: events from the start of today onward.
        # Floor at midnight (not datetime.now()) so today's events stay visible
        # all day and match the calendar's per-day grouping. Using now() would
        # silently drop events whose start time already passed today — including
        # the 12:34 sentinel "no specified time" events, which have unknown times
        # and shouldn't disappear just because 12:34 PM is in the past.
        today_start = _today_start()
        query = session.query(Event).filter(Event.date >= today_start)

        # Apply optional filters
        if selected_sources:
            query = query.filter(Event.source.in_(selected_sources))

        if start_date:
            try:
                query = query.filter(Event.date >= datetime.strptime(start_date, '%Y-%m-%d'))
            except ValueError:
                pass  # Ignore malformed date params

        if end_date:
            try:
                end_dt = datetime.strptime(end_date, '%Y-%m-%d').replace(hour=23, minute=59, second=59)
                query = query.filter(Event.date <= end_dt)
            except ValueError:
                pass

        events = query.all()

        # Pinned events (shortlist) — always shown regardless of filters
        pinned_events = session.query(Event).filter(
            Event.pinned == True,
            Event.date >= today_start,
        ).order_by(Event.date).all()

        # Build source list sorted alphabetically by display name for the filter dropdown
        sources = _sources_for_filter(session)

        # Attach cached scores and sort
        scored_events = score_events(events)
        if sort_by == 'score':
            scored_events.sort(key=lambda x: x[1], reverse=True)
        else:
            scored_events.sort(key=lambda x: x[0].date)

        return render_template(
            'index.html',
            events=scored_events,
            pinned_events=pinned_events,
            sources=sources,
            source_names=SOURCE_NAMES,
            source_urls=SOURCE_URLS,
            selected_sources=selected_sources,
            start_date=start_date,
            end_date=end_date,
            sort_by=sort_by,
        )
    finally:
        session.close()


@app.route('/feedback', methods=['POST'])
def feedback():
    """
    Record a thumbs-up or thumbs-down for an event.

    Expects JSON body: {"event_id": <int>, "interested": <bool>}

    Snapshots the event's current content into FeedbackHistory so the record
    remains meaningful even if the event is later deleted or re-scraped.

    After writing feedback, calls maybe_update_preference_summary() which
    checks if enough new feedback has accumulated to trigger a summary refresh.
    """
    data = request.json
    if not data:
        return jsonify({'status': 'error', 'message': 'No JSON data provided'}), 400
    
    event_id = data.get('event_id')
    interested = data.get('interested')
    
    # Validate input
    if event_id is None:
        return jsonify({'status': 'error', 'message': 'event_id is required'}), 400
    if not isinstance(event_id, int) or isinstance(event_id, bool):   # JSON true is an int in Python
        return jsonify({'status': 'error', 'message': 'event_id must be an integer'}), 400
    if interested is None:
        return jsonify({'status': 'error', 'message': 'interested is required'}), 400
    if not isinstance(interested, bool):
        return jsonify({'status': 'error', 'message': 'interested must be a boolean'}), 400

    session = Session()
    try:
        event = session.query(Event).get(event_id)
        if not event:
            return jsonify({'status': 'error', 'message': 'Event not found'}), 404

        # Snapshot event content at click time
        fb = FeedbackHistory(
            event_id=event.id,
            event_title=event.title,
            event_description=event.description,
            event_source=event.source,
            event_category=event.category,
            event_venue=event.venue,
            interested=interested,
        )
        session.add(fb)
        session.commit()
    finally:
        session.close()

    # Potentially regenerate the AI preference summary (every SUMMARY_THRESHOLD feedbacks)
    maybe_update_preference_summary()

    return jsonify({'status': 'success'})


@app.route('/health')
def health():
    """
    Scraper health dashboard.

    Per-scraper stats: last run, event yield, average events per run, success rate.
    The status badge rules (Healthy / Flaky / Warning / Error ...) live in the template,
    health.html (its status block), not here.
    """
    session = Session()
    try:
        # Sources whose note starts with "PAUSED" (see sources.py) are kept in
        # config but not scheduled; show them under "Disabled" with the reason.
        active_scrapers   = sorted([k for k in SITES if not _is_paused(k)], key=_display_name_key)
        disabled_scrapers = sorted([k for k in SITES if _is_paused(k)], key=_display_name_key)
        source_notes      = {k: SITES[k][5] for k in SITES}

        # Event counts per source (total and future)
        from sqlalchemy import case
        event_counts = session.query(
            Event.source,
            func.count(Event.id).label('total'),
            func.sum(case((Event.date >= _today_start(), 1), else_=0)).label('future'),
        ).group_by(Event.source).all()

        event_stats = {
            row.source: {'total': row.total, 'future': row.future}
            for row in event_counts
        }

        # Distinct month count per source (future events only) — flags scrapers
        # whose pagination may not be reaching far enough into the future.
        month_spread_rows = session.query(
            Event.source,
            func.count(func.distinct(func.strftime('%Y-%m', Event.date))).label('months'),
        ).filter(Event.date >= _today_start()).group_by(Event.source).all()
        month_spread = {row.source: row.months for row in month_spread_rows}

        # All scraper runs, sorted newest first — no time cutoff so the
        # "last scrape" column always shows the most recent run even if
        # it was more than a week ago.
        all_runs = session.query(ScraperRun).order_by(
            ScraperRun.run_timestamp.desc()
        ).all()

        # Compute per-scraper stats dict (all runs, not just recent)
        scraper_stats = {}
        for source in active_scrapers + disabled_scrapers:
            runs = [r for r in all_runs if r.source == source]
            if runs:
                last_run        = runs[0]  # Most recent (already sorted desc)
                successful_runs = [r for r in runs if r.success]

                scraper_stats[source] = {
                    'total_runs':        len(runs),
                    'successful_runs':   len(successful_runs),
                    'success_rate':      (len(successful_runs) / len(runs) * 100),
                    'last_run':          last_run.run_timestamp,
                    'last_success':      last_run.success,
                    'last_events_found': last_run.events_found,
                    'last_events_added': last_run.events_added,
                    'last_duration':     last_run.duration_seconds,
                    'last_error':        last_run.error_message,
                    'avg_events':        (sum(r.events_found for r in runs if r.events_found > 0) /
                                          max(len([r for r in runs if r.events_found > 0]), 1)),
                    'avg_duration':      sum(r.duration_seconds for r in runs) / len(runs),
                }
            else:
                # No runs recorded — show zeroes
                scraper_stats[source] = {
                    'total_runs': 0, 'successful_runs': 0, 'success_rate': 0,
                    'last_run': None, 'last_success': None,
                    'last_events_found': 0, 'last_events_added': 0,
                    'last_duration': 0, 'last_error': None,
                    'avg_events': 0, 'avg_duration': 0,
                }

        # Aggregate totals for the summary banner
        total_events        = sum(stats['total']  for stats in event_stats.values())
        total_future        = sum(stats['future'] for stats in event_stats.values())
        total_runs          = len(all_runs)
        successful_runs     = len([r for r in all_runs if r.success])
        overall_success_rate = (successful_runs / total_runs * 100) if total_runs > 0 else 0

        return render_template(
            'health.html',
            active_scrapers=active_scrapers,
            disabled_scrapers=disabled_scrapers,
            source_notes=source_notes,
            event_stats=event_stats,
            scraper_stats=scraper_stats,
            source_names=SOURCE_NAMES,
            month_spread=month_spread,
            total_events=total_events,
            total_future=total_future,
            total_runs=total_runs,
            overall_success_rate=overall_success_rate,
            current_time=phoenix_now(),
        )
    finally:
        session.close()


@app.route('/calendar')
def calendar_view():
    """
    Monthly calendar grid view.

    Query parameters:
        year, month     — Which month to display (defaults to current)
        sources         — Multi-value source filter (same as index)

    Events are grouped by day number and passed to the template as
    events_by_day = {day_int: [Event, ...]}. The template renders a standard
    7-column calendar grid using Python's calendar.monthcalendar().
    """
    session = Session()
    try:
        now = datetime.now()
        try:
            year  = int(request.args.get('year',  now.year))
            month = int(request.args.get('month', now.month))
        except ValueError:
            year, month = now.year, now.month

        # Wrap month boundaries (e.g. month=0 -> December of previous year)
        if month < 1:  month, year = 12, year - 1
        if month > 12: month, year = 1,  year + 1

        selected_sources = request.args.getlist('sources')

        last_day = date(year, month, calendar.monthrange(year, month)[1])

        query = session.query(Event).filter(
            Event.date >= datetime(year, month, 1),
            Event.date <= datetime(year, month, last_day.day, 23, 59, 59),
        )
        if selected_sources:
            query = query.filter(Event.source.in_(selected_sources))

        events = query.order_by(Event.date).all()

        # Group events by calendar day number for the template
        events_by_day = {}
        for ev in events:
            events_by_day.setdefault(ev.date.day, []).append(ev)

        # calendar.monthcalendar returns a list of weeks; each week is 7 ints (0 = padding)
        # setfirstweekday(6) = Sunday, matching the Sun-Mon-...-Sat column headers in the template
        calendar.setfirstweekday(6)
        cal = calendar.monthcalendar(year, month)

        # Compute prev/next month for navigation links
        prev_year,  prev_month = (year - 1, 12) if month == 1  else (year, month - 1)
        next_year,  next_month = (year + 1, 1)  if month == 12 else (year, month + 1)

        sources = _sources_for_filter(session)

        return render_template(
            'calendar.html',
            year=year, month=month,
            month_name=calendar.month_name[month],
            cal=cal,
            events_by_day=events_by_day,
            sources=sources,
            source_names=SOURCE_NAMES,
            source_urls=SOURCE_URLS,
            source_colors=SOURCE_COLORS,
            selected_sources=selected_sources,
            prev_year=prev_year, prev_month=prev_month,
            next_year=next_year, next_month=next_month,
            today=date.today(),
            total_events=len(events),
        )
    finally:
        session.close()


@app.route('/profile', methods=['GET', 'POST'])
def profile():
    """
    User taste profile page.

    GET  — Display current taste_prompt, AI-generated preference_summary,
           recent feedback history, and summary generation history.
    POST — Save an updated taste_prompt (form field 'taste_prompt').
           Redirects back to GET after saving.
    """
    session = Session()
    try:
        if request.method == 'POST':
            taste_prompt = request.form.get('taste_prompt', '').strip()
            profile_row  = session.query(UserProfile).first()
            if not profile_row:
                profile_row = UserProfile()
                session.add(profile_row)
            profile_row.taste_prompt = taste_prompt
            session.commit()
            return redirect('/profile')

        profile_row     = session.query(UserProfile).first()
        feedback_count  = session.query(FeedbackHistory).count()
        liked_count     = session.query(FeedbackHistory).filter_by(interested=True).count()
        disliked_count  = session.query(FeedbackHistory).filter_by(interested=False).count()

        # Most recent 10 feedback entries for the activity feed
        recent_feedback = session.query(FeedbackHistory).order_by(
            FeedbackHistory.created_at.desc()
        ).limit(10).all()

        # Most recent 10 archived summaries for the history section
        profile_history = session.query(PreferenceProfileHistory).order_by(
            PreferenceProfileHistory.created_at.desc()
        ).limit(10).all()

        return render_template(
            'profile.html',
            profile=profile_row,
            feedback_count=feedback_count,
            liked_count=liked_count,
            disliked_count=disliked_count,
            recent_feedback=recent_feedback,
            profile_history=profile_history,
        )
    finally:
        session.close()


@app.route('/shortlist.ics')
def shortlist_ics():
    """
    Download all pinned (shortlist) future events as an ICS file.

    Google Calendar has no bulk-import URL, so this is the only way to get
    every shortlist event into GCal in one step: import this file via
    Google Calendar → Settings → Import & export → Import.
    """
    session = Session()
    try:
        pinned = session.query(Event).filter(
            Event.pinned == True,
            Event.date >= _today_start(),   # midnight: keep today's no-time (12:34) events all day
        ).order_by(Event.date).all()

        body = events_to_ics(pinned, calendar_name='Phoenix Events Shortlist')
        return Response(
            body,
            mimetype='text/calendar',
            headers={
                'Content-Disposition': 'attachment; filename="phoenix-events-shortlist.ics"',
            },
        )
    finally:
        session.close()


@app.route('/event/<int:event_id>.ics')
def event_ics(event_id):
    """Download a single event as an ICS file."""
    session = Session()
    try:
        event = session.query(Event).get(event_id)
        if not event:
            return 'Event not found', 404
        body = events_to_ics([event], calendar_name=f'Event: {event.title}')
        # Sanitize filename: keep alphanumerics and dashes only
        safe_title = ''.join(c if c.isalnum() else '-' for c in (event.title or 'event'))[:50]
        return Response(
            body,
            mimetype='text/calendar',
            headers={
                'Content-Disposition': f'attachment; filename="{safe_title}.ics"',
            },
        )
    finally:
        session.close()


@app.route('/pin', methods=['POST'])
def pin():
    """Pin/unpin an event (the shortlist). JSON: {"event_id": <int>, "pinned": <bool, optional>}.
    Without "pinned" it toggles (the web UI). With it, it sets that value, so a repeated or late
    request can't undo itself (the Telegram bot always sends it)."""
    data = request.json
    if not data:
        return jsonify({'status': 'error', 'message': 'No JSON data provided'}), 400
    
    event_id = data.get('event_id')
    
    # Validate input
    if event_id is None:
        return jsonify({'status': 'error', 'message': 'event_id is required'}), 400
    if not isinstance(event_id, int) or isinstance(event_id, bool):
        return jsonify({'status': 'error', 'message': 'event_id must be an integer'}), 400
    want = data.get('pinned')
    if want is not None and not isinstance(want, bool):
        return jsonify({'status': 'error', 'message': 'pinned must be a boolean'}), 400

    session = Session()
    try:
        event = session.query(Event).get(event_id)
        if not event:
            return jsonify({'status': 'error', 'message': 'Event not found'}), 404
        event.pinned = (not event.pinned) if want is None else want
        session.commit()
        pinned = event.pinned
        return jsonify({'status': 'success', 'pinned': pinned})
    finally:
        session.close()


API_EVENTS_MAX_LIMIT = 200


@app.route('/api/events')
def api_events():
    """Upcoming events as JSON, for the Telegram bot (~/telegram-bot). Read-only.

    Query parameters (all optional):
        start, end  YYYY-MM-DD, inclusive. Always upcoming only: the floor is midnight today.
        sort        'score' (pinned first, then score, then date) or 'date' (default)
        q           words; every word must appear in the title, venue or description
        limit       1..200 (default 50)
    Bad parameters return 400 (unlike the UI, which ignores them), so a caller bug is loud.

    Returns [{id, title, date, end_date, time_tba, venue, source, source_name, score, pinned, url}].
    `date` is Phoenix local ISO time. `end_date` is always null (end dates aren't stored).
    `time_tba` is true for the 12:34 "no time given" sentinel. `score` is null when unscored.
    """
    args = request.args
    try:
        floor = _today_start()
        start = max(datetime.strptime(args['start'], '%Y-%m-%d'), floor) if args.get('start') else floor
        end = (datetime.strptime(args['end'], '%Y-%m-%d').replace(hour=23, minute=59, second=59)
               if args.get('end') else None)
        limit = int(args.get('limit', 50))
    except ValueError:
        return jsonify({'error': 'start/end must be YYYY-MM-DD and limit an integer'}), 400
    sort = args.get('sort', 'date')
    if sort not in ('date', 'score'):
        return jsonify({'error': "sort must be 'date' or 'score'"}), 400
    if not 1 <= limit <= API_EVENTS_MAX_LIMIT:
        return jsonify({'error': f'limit must be 1..{API_EVENTS_MAX_LIMIT}'}), 400

    session = Session()
    try:
        query = session.query(Event).filter(Event.date >= start)
        if end:
            query = query.filter(Event.date <= end)
        for word in (args.get('q') or '').split()[:10]:
            like = '%' + word.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
            query = query.filter(or_(Event.title.ilike(like, escape='\\'),
                                     Event.venue.ilike(like, escape='\\'),
                                     Event.description.ilike(like, escape='\\')))
        if sort == 'score':
            # Unscored events rank as 0.5, like the web UI (score_events()).
            query = query.order_by(Event.pinned.desc(), func.coalesce(Event.score, 0.5).desc(), Event.date)
        else:
            query = query.order_by(Event.date, Event.id)
        return jsonify([{
            'id': e.id,
            'title': e.title,
            'date': e.date.isoformat(),
            'end_date': None,
            'time_tba': _is_all_day(e.date),
            'venue': e.venue,
            'source': e.source,
            'source_name': SOURCE_NAMES.get(e.source, e.source),
            'score': e.score,
            'pinned': bool(e.pinned),
            'url': e.url,
        } for e in query.limit(limit).all()])
    finally:
        session.close()


_scoring_proc = None  # per gunicorn worker; poll() reaps the finished child


@app.route('/score', methods=['POST'])
def trigger_scoring():
    """Kick off batch scoring of unscored events in a background process."""
    global _scoring_proc
    import subprocess
    if _scoring_proc is not None and _scoring_proc.poll() is None:
        return jsonify({'status': 'already_running'})
    _scoring_proc = subprocess.Popen(
        [sys.executable, 'score_events.py'],
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    )
    return jsonify({'status': 'started'})


@app.route('/profile/summary', methods=['POST'])
def profile_summary():
    """Save a manually-edited preference_summary."""
    summary = request.form.get('preference_summary', '').strip()
    
    # Validate input length (prevent abuse)
    if len(summary) > 10000:
        return jsonify({'status': 'error', 'message': 'Preference summary too long (max 10000 characters)'}), 400
    
    session = Session()
    try:
        profile_row = session.query(UserProfile).first()
        if not profile_row:
            profile_row = UserProfile()
            session.add(profile_row)
        profile_row.preference_summary = summary
        session.commit()
        return redirect('/profile')
    finally:
        session.close()


@app.route('/llm-usage')
def llm_usage():
    """
    LLM token usage dashboard.

    Renders six sections (template: llm_usage.html; the sixth is "LLM Errors"):
      1. Today's budget     — Per (key, model) rolling 24h token usage vs TPD,
                              plus "next tick" (when the oldest in-window call
                              rolls off) and "free at" (if currently over limit).
      2. Usage chart        — Line chart of rolling 24h % of TPD over the last
                              7 days, per model. Not stacked, because percentages
                              of different TPDs can't be summed.
      3. Daily table        — Token usage by day × (key, model) over last 7 days.
      4. All-time totals    — Per model: total calls, tokens, avg tokens/call.
      5. Recent calls log   — Last 25 Groq calls with full details.

    All data is queried fresh from the llm_calls table; rate limits are
    cross-referenced against groq_model_limits.
    """
    session = Session()
    try:
        now      = utcnow()
        day_ago  = now - timedelta(hours=24)
        week_ago = now - timedelta(days=7)

        # All model limits from DB
        limits = {r.model: r for r in session.query(GroqModelLimit).all()}

        # --- Today's budget usage per (key, model) ---
        budget_rows = session.query(
            LLMCall.api_key_label,
            LLMCall.model,
            func.count(LLMCall.id).label('calls'),
            func.sum(LLMCall.prompt_tokens + LLMCall.completion_tokens).label('tokens'),
            func.avg(LLMCall.duration_seconds).label('avg_dur'),
        ).filter(
            LLMCall.timestamp >= day_ago,
            LLMCall.provider == 'groq',
        ).group_by(LLMCall.api_key_label, LLMCall.model).all()

        # For reset-time calculations, fetch the actual calls in the 24h window
        # ordered by timestamp. We use these to compute when the oldest call
        # rolls off (budget tick) and, if over-budget, when usage drops under.
        window_calls = session.query(
            LLMCall.api_key_label,
            LLMCall.model,
            LLMCall.timestamp,
            (LLMCall.prompt_tokens + LLMCall.completion_tokens).label('tokens'),
        ).filter(
            LLMCall.timestamp >= day_ago,
            LLMCall.provider == 'groq',
        ).order_by(LLMCall.timestamp.asc()).all()

        # Group window_calls by (key, model)
        calls_by_pair = {}
        for c in window_calls:
            calls_by_pair.setdefault((c.api_key_label, c.model), []).append(c)

        # Always show every configured (key, model) pair, even with zero usage,
        # so a fallback model's remaining budget is visible before it's needed.
        from llm.rate_limiter import _available_keys
        configured = list(dict.fromkeys(config.LLM_SCRAPING_MODELS + config.LLM_SCORING_MODELS))
        seen = {(r.api_key_label, r.model) for r in budget_rows}
        unused = [SimpleNamespace(api_key_label=k, model=m, calls=0, tokens=0, avg_dur=0)   # an empty usage row
                  for m in configured for k, _ in _available_keys() if (k, m) not in seen]
        budget_rows = list(budget_rows) + unused

        budget = []
        for r in budget_rows:
            lim = limits.get(r.model)
            tpd = lim.tpd if lim and lim.tpd else None
            tokens_used = r.tokens or 0
            pct = (tokens_used / tpd * 100) if tpd else None

            pair_calls = calls_by_pair.get((r.api_key_label, r.model), [])

            # Next tick: when the oldest call in the window rolls out of the
            # 24h window, freeing up its tokens.
            next_tick_at = None
            next_tick_tokens = 0
            if pair_calls:
                oldest = pair_calls[0]
                next_tick_at = oldest.timestamp + timedelta(hours=24)
                next_tick_tokens = oldest.tokens or 0

            # Free-at: only meaningful if currently over TPD. Iterate through
            # the calls from oldest, subtracting each; the first call whose
            # removal brings usage under TPD is when we become usable again.
            free_at = None
            if tpd and tokens_used >= tpd:
                remaining = tokens_used
                for c in pair_calls:
                    remaining -= (c.tokens or 0)
                    if remaining < tpd:
                        free_at = c.timestamp + timedelta(hours=24)
                        break

            budget.append({
                'key':   r.api_key_label,
                'model': r.model,
                'calls': r.calls,
                'tokens': tokens_used,
                'tpd':   tpd,
                'pct':   pct,
                'avg_dur': r.avg_dur or 0,
                'next_tick_at': next_tick_at,
                'next_tick_tokens': next_tick_tokens,
                'free_at': free_at,
                'configured': r.model in configured,
            })
        order = {m: i for i, m in enumerate(configured)}
        budget.sort(key=lambda x: (not x['configured'], order.get(x['model'], 99), x['key']))

        # --- Per-day usage for last 7 days ---
        # SQLite strftime to group by date. We shift the timestamp by -7h so
        # buckets align with Phoenix calendar days; otherwise a 9pm Phoenix
        # call (4am UTC next day) would land in the wrong column.
        daily_rows = session.query(
            func.strftime('%Y-%m-%d', LLMCall.timestamp, '-7 hours').label('day'),
            LLMCall.api_key_label,
            LLMCall.model,
            func.count(LLMCall.id).label('calls'),
            func.sum(LLMCall.prompt_tokens + LLMCall.completion_tokens).label('tokens'),
        ).filter(
            LLMCall.timestamp >= week_ago,
            LLMCall.provider == 'groq',
        ).group_by('day', LLMCall.api_key_label, LLMCall.model
        ).order_by('day').all()

        # Collect unique (key, model) combos and days seen
        combos = sorted({(r.api_key_label, r.model) for r in daily_rows})
        days   = sorted({r.day for r in daily_rows})
        daily_lookup = {(r.day, r.api_key_label, r.model): r for r in daily_rows}

        # --- Hourly chart data (last 7 days, per model) ---
        # Query hourly token buckets in Phoenix-local hours, then compute a
        # ROLLING 24h window as a percentage of each model's TPD. This mirrors
        # how the rate limiter actually sees usage (a rolling window, not a
        # calendar day). The -7h SQL shift keeps the bucket keys consistent
        # with the Phoenix-local timeline we build below.
        chart_window_start = now - timedelta(days=8)  # extra day for rolling window warmup
        chart_rows = session.query(
            func.strftime('%Y-%m-%d %H:00', LLMCall.timestamp, '-7 hours').label('hour'),
            LLMCall.api_key_label,
            LLMCall.model,
            func.sum(LLMCall.prompt_tokens + LLMCall.completion_tokens).label('tokens'),
        ).filter(
            LLMCall.timestamp >= chart_window_start,
            LLMCall.provider == 'groq',
        ).group_by('hour', LLMCall.api_key_label, LLMCall.model).order_by('hour').all()

        # Build full hourly timeline (last 7 days) in Phoenix local time so
        # labels and rolling-sum lookups match the -7h SQL buckets above.
        now_phx = now - _PHOENIX_UTC_OFFSET
        timeline = []
        cursor = (now_phx - timedelta(days=7)).replace(minute=0, second=0, microsecond=0)
        end    = now_phx.replace(minute=0, second=0, microsecond=0)
        while cursor <= end:
            timeline.append(cursor)
            cursor += timedelta(hours=1)

        # Bucket raw hourly tokens per model (keys are Phoenix-local hours)
        # One line per (key, model): Groq's daily token limit applies per key.
        chart_models = sorted({(r.api_key_label, r.model) for r in chart_rows})
        hourly_tokens = {m: {} for m in chart_models}
        for r in chart_rows:
            hourly_tokens[(r.api_key_label, r.model)][r.hour] = r.tokens or 0

        # For each hour in timeline, compute rolling 24h sum / TPD * 100
        chart_datasets = []
        for m in chart_models:
            lim = limits.get(m[1])
            tpd = lim.tpd if lim and lim.tpd else None
            data = []
            for pt in timeline:
                total = 0
                for h in range(24):
                    key = (pt - timedelta(hours=h)).strftime('%Y-%m-%d %H:00')
                    total += hourly_tokens[m].get(key, 0)
                if tpd:
                    data.append(round(total / tpd * 100, 2))
                else:
                    data.append(None)
            chart_datasets.append({'label': f"{m[1]} ({m[0]})", 'data': data, 'tpd': tpd})

        # Axis labels: "MM-DD HH" in Phoenix local time
        chart_labels = [pt.strftime('%m-%d %H') for pt in timeline]

        # --- Recent calls ---
        recent = session.query(LLMCall).filter(
            LLMCall.provider == 'groq'
        ).order_by(LLMCall.id.desc()).limit(25).all()

        # --- All-time totals per model ---
        totals = session.query(
            LLMCall.model,
            func.count(LLMCall.id).label('calls'),
            func.sum(LLMCall.prompt_tokens + LLMCall.completion_tokens).label('tokens'),
            func.avg(LLMCall.duration_seconds).label('avg_dur'),
        ).filter(LLMCall.provider == 'groq'
        ).group_by(LLMCall.model).order_by(func.count(LLMCall.id).desc()).all()

        # --- 429 audit log (most recent 25) ---
        rate_limit_events = session.query(GroqRateLimitEvent).filter(
            GroqRateLimitEvent.timestamp >= week_ago
        ).order_by(GroqRateLimitEvent.id.desc()).limit(25).all()

        return render_template(
            'llm_usage.html',
            budget=budget,
            days=days,
            combos=combos,
            daily_lookup=daily_lookup,
            limits=limits,
            recent=recent,
            totals=totals,
            now=now,
            chart_labels=chart_labels,
            chart_datasets=chart_datasets,
            rate_limit_events=rate_limit_events,
            configured_models=configured,
        )
    finally:
        session.close()


if __name__ == '__main__':
    app.run(host='0.0.0.0', debug=os.environ.get('FLASK_DEBUG', 'true').lower() == 'true', port=5000)
