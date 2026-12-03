"""
sources.py -- Single source of truth for all scraped event sources.

Each entry in SITES defines everything about a source:
  - Scraping config  (url, selenium, wait, max_pages, pagination_config)
  - Display metadata (display_name, color)

TRIM_PATTERNS strips site-specific boilerplate (nav menus, filter sidebars,
cookie consent walls) from cleaned HTML before it reaches the LLM.  This
reduces token usage and speeds up local models significantly.

llm_scraper.py and server/app.py import SITES from here; scrape/core.py imports EVENT_FILTERS;
scrape/pagination.py imports TRIM_PATTERNS, SITE_HINTS and LINK_FROM_TEXT.
Adding a new site means editing only this file.

SITES entry format:
    key: (display_name, url, use_selenium, wait_secs, max_pages, note, color, pagination_config)

color: (background, border, text) CSS hex strings for calendar chips.
pagination_config: Dict defining pagination behavior (see scrape/pagination.py for details)
    - If None or omitted: Uses default LLM pagination (LLM extracts next_page_url)
    - Otherwise: Dict with 'type' key and type-specific config

TRIM_PATTERNS entry format:
    key: one of
         - string:       head trim only  — marks the END of pre-event boilerplate
                         (inclusive). Everything up to and including this string
                         is stripped.
         - (str, str):   (head, tail)    — also strips from the tail marker to end,
                         useful when a filter sidebar or footer follows the events.
         - None:         no trim (page starts directly with events).
         See HOW_TO_ADD_SCRAPERS.md for how to find and verify trim patterns.
"""

from datetime import datetime, timedelta


def _today():
    return datetime.now().strftime('%Y-%m-%d')


def _until():
    import config
    return (datetime.now() + timedelta(days=config.LOOKAHEAD_DAYS)).strftime('%Y-%m-%d')


def _today_long():
    # CivicPlus date-filter format: "Mon D YYYY" with %20 between tokens
    # (e.g. "May%2031%202026"). Used for mesa's Events-directory URL.
    return datetime.now().strftime('%b %-d %Y').replace(' ', '%20')


def resolve_url(url: str) -> str:
    """Fill the date placeholders a SITES url may contain: {today}, {until} (today + config.LOOKAHEAD_DAYS),
    {today_long}. Other {placeholders} (e.g. {month}) belong to the pagination engine and pass through."""
    class _PassThrough(dict):
        def __missing__(self, key):
            return '{' + key + '}'
    return url.format_map(_PassThrough(today=_today(), until=_until(), today_long=_today_long()))

# ---------------------------------------------------------------------------
# Site registry
# ---------------------------------------------------------------------------
# use_selenium=True  -- site requires JavaScript to render events
# use_selenium=False -- static HTML, requests is sufficient (faster)
# wait_secs          -- sleep after page load; increase for slow/Akamai sites
# max_pages          -- safety cap on pagination depth
# note               -- documents quirks for future reference
# color              -- (background, border, text) for calendar chip display
# pagination_config  -- dict defining pagination behavior (None = default LLM pagination)
# ---------------------------------------------------------------------------

SITES = {
    # --- Music venues ---
    'fibber': (
        'Fibber Magees',
        'https://www.fibbermageespub.com/fibber-magees-events',
        False, 3, 5, '',
        ('#fff7ed', '#c2410c', '#7c2d12'),
        None,  # Default LLM pagination
    ),
    'dirtydrummer': (
        'Dirty Drummer',
        'https://www.thedirtydrummer.com/events',
        True, 8, 5, 'Squarespace',
        ('#fdf2f8', '#9d174d', '#500724'),
        {
            'type': 'multi_month',
            'url_template': 'https://www.thedirtydrummer.com/events?view=calendar&month={month:02d}-{year}'
        },
    ),
    'yuccatap': (
        'Yucca Tap Room',
        'https://yuccatap.com/events',
        True, 8, 5, 'Squarespace infinite scroll',
        ('#fef2f2', '#b91c1c', '#450a0a'),
        None,  # Default LLM pagination
    ),

    # --- Government / community calendars ---
    'rak': (
        'Raising Arizona Kids',
        'https://www.raisingarizonakids.com/calendar/',
        True, 8, 10, 'WordPress /page/N/ pagination',
        ('#ecfeff', '#0891b2', '#164e63'),
        None,  # Default LLM pagination (LLM extracts /page/N/ URLs)
    ),
    'chandler': (
        'City of Chandler',
        'https://www.chandleraz.gov/events-result',
        True, 5, 10, '?page=N zero-indexed pagination',
        ('#fce7f3', '#db2777', '#831843'),
        {
            'type': 'url_param',
            'param_name': 'page',
            'start_index': 0,  # Zero-indexed
        },
    ),
    'scottsdale': (
        'City of Scottsdale',
        # BeWith (withapps.io) iCal subscription feeds, one per calendar (list: api.withapps.io/api/v2/
        # organizations/16/calendar/icals?displayCommunityId=190). 50 events per page, so paged.
        'https://api.withapps.io/api/v2/organizations/16/calendar/ical?calendarId=6a32ef0fa0ed5c7139f5ebc8&communityIds%5B0%5D=204',
        False, 0, 1, 'BeWith iCal feeds (5 calendars, paged). Old page scraper archived as scottsdale_page',
        ('#fee2e2', '#dc2626', '#7f1d1d'),
        {
            'type': 'feed', 'format': 'ics', 'page_param': 'page',
            'feeds': ['https://api.withapps.io/api/v2/organizations/16/calendar/ical?' + q for q in [
                'calendarId=6a32ef0fa0ed5c7139f5ebc8&communityIds%5B0%5D=204',                                   # City events
                'calendarId=68cb003f332e225acc390e69&communityIds%5B0%5D=99&pinnedFilters%5B0%5D=Old+Town',      # Old Town
                'calendarId=685b146aff66a127e738e732&communityIds%5B0%5D=142',                                   # Library
                'calendarId=67d1a7edadf1cbd26ba00414&communityIds%5B0%5D=52&pinnedFilters%5B0%5D=Horse+Shows+and+Rodeos',  # WestWorld equine
                'calendarId=67c788dd99cc814a6e6e0940&communityIds%5B0%5D=52',                                    # WestWorld main
            ]],
        },
    ),
    'scottsdale_page': (
        'City of Scottsdale (page scraper, archived)',
        # ARCHIVED 2026-11-29, replaced by the 'scottsdale' iCal feeds (5x more events, exact links).
        # Kept because the event-grid page also shows calendars that have no feed (senior and
        # neighborhood centers, council meetings, some Old Town businesses): ~7 events per 90 days.
        # To re-enable: add 'scottsdale_page' to scripts/weekly_scrape.sh.
        'https://main.withapps.io/event-grid?organizationId=16&communityId=190&isPrivate=0&isApprovedOnly=0&isRestrictedView=0&view=list',
        True, 12, 1, 'PAUSED (archived): replaced by the scottsdale iCal feeds. BeWith event-grid iframe, list view, single page',
        ('#fee2e2', '#dc2626', '#7f1d1d'),
        None,  # Single page
    ),
    'gilbert': (
        'City of Gilbert',
        'https://www.gilbertaz.gov/residents/calendar-month-view/',
        True, 15, 5, 'Akamai bot detection',
        ('#ffedd5', '#ea580c', '#7c2d12'),
        {
            'type': 'calendar_grid',
            'url_template': 'https://www.gilbertaz.gov/residents/calendar-month-view/-curm-{month}/-cury-{year}',
            'inject_dates': True
        },
    ),
    'phoenix': (
        'City of Phoenix',
        'https://www.phoenix.gov/calendar.html',
        True, 6, 5, '',
        ('#dbeafe', '#2563eb', '#1e3a8a'),
        {
            'type': 'js_button',
            'button_selector': 'a.cmp-searchCustom__pagination-btn',
            'disabled_check': 'attribute',
            'scroll_before_click': True,
            'wait_after_click': 3
        },
    ),
    'mesa': (
        'City of Mesa',
        'https://www.mesaaz.gov/Events-directory?dlv_OC%20CL%20Public%20Events%20Listing=(=)(dd_OC%20Composite%20Date={today_long})(dd_OC%20Event%20Categories=Community%20Class%2FProgram|Groundbreaking-Ribbon%20Cutting|Special%20Event%2FFestival|Parks%2C%20Recreation%20and%20Community%20Facilities)(pageindex=1)',
        True, 6, 5, 'pageindex=N pagination, no times on events',
        ('#ede9fe', '#7c3aed', '#4c1d95'),
        {
            'type': 'url_param',
            'param_name': 'pageindex',
            'start_index': 1,
        },
    ),

    # --- Libraries ---
    'chandler_lib': (
        'Chandler Public Library',
        'https://gateway.bibliocommons.com/v2/libraries/chandler/rss/events',
        False, 0, 1, 'BiblioCommons events RSS, paged; start/end from bc: fields; cancelled skipped (was: LLM on the events page)',
        ('#dcfce7', '#16a34a', '#14532d'),
        {'type': 'feed', 'format': 'rss', 'page_param': 'page',
         'start_field': 'bc_start_date_local', 'end_field': 'bc_end_date_local', 'skip_if': {'bc_is_cancelled': 'true'}},
    ),
    'tempe_lib': (
        'Tempe Public Library',
        'https://tempepubliclibrary.libnet.info/events?start={today}&end={until}',
        True, 8, 5, 'date-range URL required',
        ('#d1fae5', '#059669', '#064e3b'),
        None,  # Default LLM pagination
    ),

    # --- Arts / museums ---
    'azmnh': (
        'AZ Museum of Natural History',
        'https://www.azmnh.org/azmnh-events',
        True, 5, 5, '',
        ('#ecfdf5', '#10b981', '#064e3b'),
        {
            'type': 'js_button',
            'button_selector': 'li.nextLink a.page-link',
            'disabled_check': 'style',  # Check parent li for display:none
            'scroll_before_click': False,
            'wait_after_click': 3
        },
    ),
    'chandler_center': (
        'Chandler Center for the Arts',
        'https://www.chandlercenter.org/events',
        True, 5, 5, '',
        ('#fdf4ff', '#a21caf', '#581c87'),
        None,  # Default LLM pagination
    ),
    'mesa_arts': (
        'Mesa Arts Center',
        'https://www.mesaartscenter.com/shows/',
        True, 5, 5, '',
        ('#fce7f3', '#be185d', '#500724'),
        None,  # Default LLM pagination
    ),
    'scottsdale_arts': (
        'Scottsdale Arts',
        'https://scottsdalearts.org/whats-on/?categories=performances,events,programs-workshops',
        True, 15, 5, 'Akamai bot detection + category filter URL',
        ('#ffe4e6', '#e11d48', '#881337'),
        None,  # Default LLM pagination
    ),
    'asu_kerr': (
        'ASU Kerr Cultural Center',
        'https://asukerr.com/events/list/?ical=1',
        False, 0, 1, 'The Events Calendar iCal export, paged (was: LLM on the events page)',
        ('#fef3c7', '#d97706', '#78350f'),
        {'type': 'feed', 'format': 'ics', 'page_param': 'tribe_paged'},
    ),
    'tca': (
        'Tempe Center for the Arts',
        'https://www.tempecenterforthearts.com/events/tca-advanced-components/events-calendar',
        True, 15, 5, 'Akamai bot detection',
        ('#f5d0fe', '#c026d3', '#4a044e'),
        {
            'type': 'calendar_grid',
            'url_template': 'https://www.tempecenterforthearts.com/events/tca-advanced-components/events-calendar/-curm-{month}/-cury-{year}',
            'inject_dates': True
        },
    ),
    'downtown_tempe': (
        'Downtown Tempe',
        'https://www.downtowntempe.com/events',
        False, 0, 5, 'PAUSED: site 403s this server IP (Nov 2026)',
        ('#fef9c3', '#b45309', '#78350f'),
        None,  # Default LLM pagination
    ),

    # --- Previously disabled venues (now using LLM scraper) ---
    'dbg': (
        'Desert Botanical Garden',
        'https://www.dbg.org/events/list/?ical=1',
        False, 0, 1, 'The Events Calendar iCal export, paged (was: LLM; it was finding only a handful of events)',
        ('#f0fdf4', '#22c55e', '#14532d'),
        {'type': 'feed', 'format': 'ics', 'page_param': 'tribe_paged'},
    ),
    'odysea': (
        'OdySea Aquarium',
        'https://www.odyseaaquarium.com/events/',
        True, 10, 5, '',
        ('#e0f2fe', '#0284c7', '#0c4a6e'),
        None,  # Default LLM pagination
    ),
    'az_mushroom': (
        'Arizona Mushroom Society',
        'https://www.arizonamushroomsociety.org/coming-events',
        True, 10, 3, 'Community events',
        ('#f0fdf4', '#16a34a', '#14532d'),
        None,  # Default LLM pagination
    ),
    'az_worm_farm': (
        'AZ Worm Farm',
        'https://app.acuityscheduling.com/schedule.php?owner=23178578&appointmentType=category:Class',
        True, 12, 3, 'Acuity Scheduling widget (iframe-extracted from arizonawormfarm.com/classes-1); MORE TIMES sliding-window pagination',
        ('#f0fdf4', '#15803d', '#14532d'),
        {
            'type': 'js_button',
            'button_selector': 'button.css-mcp49d',
            'disabled_check': 'attribute',
            'scroll_before_click': True,
            'wait_after_click': 4,
        },
    ),
    'backcountry_hunters': (
        'Backcountry Hunters & Anglers - Arizona',
        # BHA moved events to myeventscenter.com (Nov 2026); the old URL now
        # redirects to the national list. This page is Arizona-only.
        'https://backcountryhunters.myeventscenter.com/browseByState/AZ/1',
        True, 8, 2, 'Arizona events (myeventscenter.com state page)',
        ('#fef3c7', '#ca8a04', '#713f12'),
        None,  # Default LLM pagination
    ),

    # --- Bookstores ---
    'changing_hands': (
        'Changing Hands Bookstore',
        'https://www.changinghands.com/upcoming-events',
        True, 15, 5, 'PAUSED: Cloudflare challenge blocks this server (Nov 2026)',
        ('#fce4ec', '#c62828', '#4e0000'),
        {
            'type': 'url_param',
            'param_name': 'page',
            'start_index': 1,
        },
    ),

    # --- Farms / gardens ---
    'farm_south_mtn': (
        'The Farm at South Mountain',
        'https://thefarmatsouthmountain.com/events/list/?ical=1',
        False, 0, 1, 'The Events Calendar iCal export (was: LLM on the events page)',
        ('#e8f5e9', '#2e7d32', '#1b5e20'),
        {'type': 'feed', 'format': 'ics'},
    ),
    'summerwinds': (
        'SummerWinds Nursery',
        'https://www.summerwindsnursery.com/az/events/',
        True, 5, 1, 'All events on single page, no pagination',
        ('#f1f8e9', '#558b2f', '#33691e'),
        None,  # Single page
    ),

    # --- Music venues ---
    'valley_bar': (
        'Valley Bar',
        'https://www.valleybarphx.com/calendar/',
        True, 8, 4, 'FullCalendar month view (TicketWeb links); "Next Month" button for later months',
        ('#e3f2fd', '#1565c0', '#0d47a1'),
        # The page shows one month at a time (it used to load every event at once); click through ~4 months.
        {'type': 'js_button', 'button_selector': '.next-btn', 'disabled_check': 'simple', 'wait_after_click': 5},
    ),

    # --- Beer bars ---
    'sleepy_whale': (
        'The Sleepy Whale',
        'https://www.thesleepywhale.com/events',
        True, 10, 1, 'Squarespace; tap takeovers, tastings, community events in downtown Chandler',
        ('#e1f5fe', '#0277bd', '#01579b'),
        None,  # Single page
    ),

    # --- Cooking schools ---
    'sweet_basil': (
        'Sweet Basil Cooking School',
        'https://sweetbasilgourmet.com/{month_name}-class-schedule-2/',
        True, 8, 3, 'WordPress; separate page per month, named by month',
        ('#fff3e0', '#e65100', '#bf360c'),
        {
            'type': 'multi_month',
            'url_template': 'https://sweetbasilgourmet.com/{month_name}-class-schedule-2/',
        },
    ),

    # --- Astronomy clubs ---
    'evac': (
        'East Valley Astronomy Club',
        'https://calendar.google.com/calendar/ical/evaccalendar1%40gmail.com/public/basic.ics',
        False, 0, 1, 'Google Calendar iCal (was: AGENDA embed read by the LLM)',
        ('#e8eaf6', '#283593', '#1a237e'),
        {'type': 'feed', 'format': 'ics'},
    ),

    # --- Clubs / organizations ---
    'az_flycasters': (
        'Arizona Flycasters',
        'https://azflycasters.clubexpress.com/content.aspx?page_id=4001&club_id=989798',
        True, 5, 3, 'ClubExpress calendar grid, month navigation',
        ('#e0f7fa', '#00838f', '#004d40'),
        {
            'type': 'js_button',
            'button_selector': 'a[title="Go to the next month"]',
            'disabled_check': 'simple',
            'wait_after_click': 3,
        },
    ),

    # --- Feed sources: read straight from RSS/iCal, no LLM (scrape/feeds.py) ---
    'tempe_gov': (
        'City of Tempe',
        'https://www.tempe.gov/Home/Components/RssFeeds/RssFeed/View?ctID=6&cateIDs=15',
        False, 0, 1, 'RSS category feeds (pages 403 to scripts; feeds are open). Same feeds the old Valley Events app used',
        ('#e0e7ff', '#4f46e5', '#312e81'),
        {
            'type': 'feed', 'format': 'rss',
            # Title carries the date: "Lowrider Stories (12/03/2026 6:30 PM - 8:30 PM)". Category -> default venue.
            'feeds': [{'url': f'https://www.tempe.gov/Home/Components/RssFeeds/RssFeed/View?ctID=6&cateIDs={c}', 'venue': v}
                      for c, v in [(15, ''), (267, ''), (29, 'Tempe Public Library'), (129, 'Tempe Public Library'),
                                   (140, ''), (338, 'Tempe Public Library'), (34, 'Tempe Center for the Arts'),
                                   (310, 'Tempe Center for the Arts'), (311, 'Tempe Center for the Arts'),
                                   (36, 'Tempe History Museum'), (125, 'Tempe Town Lake'), (313, 'Mill Avenue, Tempe'),
                                   (321, 'Kiwanis Park, Tempe')]],
        },
    ),
    'aba': (
        'Arizona Bluegrass Association',
        'https://aba18.wildapricot.org/calendar/RSS',
        False, 0, 1, 'Wild Apricot RSS: one item per jam session; pubDate = start time. Statewide, so far-away towns are excluded',
        ('#fef9c3', '#a16207', '#713f12'),
        {
            'type': 'feed', 'format': 'rss', 'when': 'pubdate',
        },
    ),
    'mcld': (
        'Maricopa County Library (Southeast Regional, Guadalupe)',
        'https://events.mcldaz.org/rss?locations=1030',
        False, 0, 1, 'Communico RSS, one feed per branch (?locations=ID). Date/time in the description',
        ('#ecfccb', '#4d7c0f', '#365314'),
        {
            'type': 'feed', 'format': 'rss',
            'feeds': [{'url': 'https://events.mcldaz.org/rss?locations=1030', 'venue': 'Southeast Regional Library, Gilbert'},
                      {'url': 'https://events.mcldaz.org/rss?locations=1025', 'venue': 'Guadalupe Library'}],
        },
    ),
    'audubon': (
        'Desert Rivers Audubon',
        'https://desertriversaudubon.org/events/list/?ical=1',
        False, 0, 1, 'The Events Calendar iCal export (one VEVENT per event)',
        ('#e0f2fe', '#0369a1', '#0c4a6e'),
        {'type': 'feed', 'format': 'ics'},
    ),
    'aznps': (
        'Arizona Native Plant Society (Phoenix)',
        'https://aznps.com/events/list/?ical=1',
        False, 0, 1, 'The Events Calendar iCal export; statewide, filtered to Phoenix chapter',
        ('#dcfce7', '#15803d', '#14532d'),
        {'type': 'feed', 'format': 'ics'},
    ),

    # --- Added 2026-11-28 from the event-sources research topic (LLM path) ---
    'heatsync': (
        'HeatSync Labs',
        'https://calendar.google.com/calendar/ical/heatsynclabs.org_p9rcn09d64q56m7rg07jptmrqc%40group.calendar.google.com/public/basic.ics',
        False, 0, 1, 'Google Calendar iCal (repeating events expanded by recurring-ical-events)',
        ('#f5f3ff', '#6d28d9', '#4c1d95'),
        {'type': 'feed', 'format': 'ics'},
    ),
    'idea_museum': (
        'i.d.e.a. Museum',
        'https://www.ideamuseum.org/workshops',
        False, 0, 1, 'ARTdynamix CMS (same vendor as mesa_arts); workshop list in plain HTML',
        ('#fff1f2', '#be123c', '#881337'),
        None,
    ),
    'idea_museum_free': (
        'i.d.e.a. Museum (free days)',
        'https://www.ideamuseum.org/events-and-free-admission-days',
        False, 0, 1, 'Free family nights / free admission days',
        ('#fff1f2', '#be123c', '#881337'),
        None,
    ),
    'ua_extension': (
        'UA Cooperative Extension (Maricopa)',
        'https://extension.arizona.edu/local-offices/maricopa-county/calendar',
        False, 0, 2, 'Drupal calendar list, ?page=N',
        ('#fef2f2', '#ab0520', '#0c234b'),
        {'type': 'url_param', 'param_name': 'page', 'start_index': 0},
    ),

    # --- Added 2026-11-29 from the event-sources research (second sweep) ---
    'mesa_lib': (
        'Mesa Public Library (Main, Dobson Ranch)',
        'https://events.mesalibrary.org/events/feed/ical?branches%5B82%5D=82',
        False, 0, 1, 'LibraryMarket LibraryCalendar iCal, one feed per branch (branches[ID]=ID)',
        ('#fefce8', '#a16207', '#713f12'),
        {'type': 'feed', 'format': 'ics',
         'feeds': [{'url': 'https://events.mesalibrary.org/events/feed/ical?branches%5B82%5D=82', 'venue': 'Mesa Main Library'},
                   {'url': 'https://events.mesalibrary.org/events/feed/ical?branches%5B164%5D=164', 'venue': 'Dobson Ranch Library, Mesa'}]},
    ),
    'hdsouth': (
        'HD SOUTH (Gilbert Historical Museum)',
        'https://hdsouth.org/calendar/list/?ical=1',
        False, 0, 1, 'The Events Calendar iCal, paged. Its firewall blocks our browser-like User-Agent, so a plain one is sent',
        ('#fdf4ff', '#a21caf', '#701a75'),
        {'type': 'feed', 'format': 'ics', 'page_param': 'tribe_paged', 'user_agent': 'Mozilla/5.0'},
    ),
    'santan': (
        'SanTan Gardens / SanTan Brewing',
        'https://santanbrewing.com/events-calendar/list/?ical=1',
        False, 0, 1, 'The Events Calendar iCal, paged. Mostly rock/tribute bands; folk occasionally',
        ('#fff7ed', '#ea580c', '#7c2d12'),
        {'type': 'feed', 'format': 'ics', 'page_param': 'tribe_paged'},
    ),
    'rio_salado': (
        'Rio Salado Audubon Center',
        'https://www.audubon.org/events?location=Rio%20Salado%20Audubon%20Center&state=Arizona',
        False, 0, 1, 'audubon.org event cards (data from Mobilize; no RSS/iCal)',
        ('#ecfeff', '#0e7490', '#164e63'),
        None,
    ),
    'phxtmd': (
        'Phoenix Traditional Music & Dance (contra)',
        'https://phxtmd.org/contra-dance',
        False, 0, 1, 'GoDaddy site, contra dance calendar on one page. Evening dances with live old-time bands',
        ('#fef3c7', '#b45309', '#78350f'),
        None,
    ),
    'cacss': (
        'Central AZ Cactus & Succulent Society',
        'https://centralarizonacactus.org/cacss-2027-meetings-and-events.html',
        False, 0, 1, 'Static page; the URL is season-specific (cacss-YYYY-...) and will change each year',
        ('#f0fdf4', '#16a34a', '#14532d'),
        None,
    ),
    'asu_events': (
        'ASU Events (family friendly, Tempe)',
        'https://asuevents.asu.edu/?category%5B1405%5D=1405&location%5B26%5D=26',
        False, 0, 3, 'Drupal list, ?page=N; "family friendly" filter is noisy (sports, recitals): see EVENT_FILTERS',
        ('#fef9c3', '#8c1d40', '#4c0519'),
        {'type': 'url_param', 'param_name': 'page', 'start_index': 0},
    ),
    'azrailway': (
        'Arizona Railway Museum',
        'https://azrymuseum.org/events/events.html',
        False, 0, 1, 'Static page; newest festival first, then years of past ones (2-3 free festivals a year)',
        ('#f1f5f9', '#475569', '#1e293b'),
        None,
    ),
}

# ---------------------------------------------------------------------------
# Boilerplate trim patterns
# ---------------------------------------------------------------------------
# Many sites prepend nav menus, filter sidebars, cookie banners, or calendar
# grids to their event pages.  This text wastes LLM tokens and slows local
# models by 1.5–2.6×.  TRIM_PATTERNS removes it before the text reaches
# ask_llm().
#
# HOW IT WORKS
# Each value is either:
#   - a string: marks the END of head boilerplate (inclusive). scrape/pagination.py
#     apply_trim() finds the first occurrence and discards everything up to and
#     including it.
#   - a (head, tail) tuple: head works as above; ALSO strips everything from the
#     first occurrence of `tail` to the end of the text. Use this when events
#     are followed by a filter sidebar or footer that inflates chunking.
#   - None: no trim (page opens directly with events).
#
# HOW TO FIND THE RIGHT STRING FOR A NEW SITE
#  1. Run: python3 debug/collect_artifacts.py          # saves debug_artifacts/<key>/page_1_cleaned.txt
#  2. Read the artifact: head -200 debug_artifacts/<key>/page_1_cleaned.txt
#  3. Find the last line of boilerplate before the first real event appears
#  4. Pick a multi-line span (2–3 lines) that:
#       - Is specific to the UI (not something that could be an event title/venue)
#       - Does NOT change month-to-month (avoid category names on rotating sites)
#       - Is stable across pagination pages (appears on page 2, 3, etc.)
#  5. Verify it appears exactly once: python3 -c "
#         text = open('debug_artifacts/<key>/page_1_cleaned.txt').read()
#         print(text.count('your pattern here'))
#     "
#  6. Add the entry here. Set to None if the page opens directly with events.
# ---------------------------------------------------------------------------
TRIM_PATTERNS = {
    # Fibber Magee's — nav header (stable); category filters follow but are only
    # 8 harmless lines.  Don't key on category names — they change.
    'fibber':              "Upcoming Events\nCalender View [/menu-1]\n",

    # Dirty Drummer — full 7-day calendar header row; far more specific than Fr/Sa alone
    'dirtydrummer':        "\nSu\nMo\nTu\nWe\nTh\nFr\nSa\n",

    # Yucca Tap Room — page opens directly with events; nothing to trim
    'yuccatap':            None,

    # Raising Arizona Kids — filter widget label before events (head trim), then the
    # huge Category/Age/Neighborhood filter sidebar after the pagination links (tail trim).
    # The sidebar is ~230 lines / ~3k chars and pushed the "Next >" pagination link into
    # a non-last chunk, causing the LLM to skip pages 2-7.
    'rak':                 ("Displaying:\nAll\n", "Calendar\nsearch our Calendar"),

    # City of Chandler — 3-line sequence at end of location filter + submit button;
    # more robust than just "\nGo\n" which is a single common word
    'chandler':            "\nWindmills West Park\nWinn Park\nGo\n",

    # City of Scottsdale — filter sidebar with 70+ category options
    'scottsdale':          None,   # feed source
    'scottsdale_page':     "Scottsdale Public Meetings\nView All Events\n",

    # City of Gilbert — CivicPlus calendar; full day-of-week header row (appears once)
    'gilbert':             "\nSunday\nMonday\nTuesday\nWednesday\nThursday\nFriday\nSaturday\n",

    # City of Phoenix — featured event + browse-by-topic nav; hidden menu marker
    'phoenix':             "\nclose menu\n",

    # City of Mesa — minimal 3-line header before event list
    'mesa':                "\nEvents listing\n",

    # Chandler Public Library (BiblioCommons) — filter sidebar before listing
    'chandler_lib':        None,   # feed source

    # Tempe Public Library — complex calendar UI (~175 lines); cut right before events
    'tempe_lib':           "\nCreate Brochure\n",

    # AZ Museum of Natural History — slideshow nav (8 lines)
    'azmnh':               "\nCalendar [/azmnh-calendar]\n",

    # Chandler Center for the Arts — genre filter list
    'chandler_center':     "\nSearch by Title\n",

    # Mesa Arts Center — featured carousel + date-picker filter UI (~210 lines)
    'mesa_arts':           "\nYour selection will automatically update the results below.\n",

    # Scottsdale Arts — genre/location/setting filter lists; view-mode toggle
    'scottsdale_arts':     "\nCalendar View\nFilter\n",

    # ASU Kerr Cultural Center — filter accordions; last accordion is Series
    'asu_kerr':            None,   # feed source

    # Tempe Center for the Arts — CivicPlus calendar (same pattern as gilbert)
    'tca':                 "\nSunday\nMonday\nTuesday\nWednesday\nThursday\nFriday\nSaturday\n",

    # Downtown Tempe — featured-events hero + filter UI; end of category list
    'downtown_tempe':      "\nWalks / Runs\nTempe Beach Park\nASU\n",

    # Desert Botanical Garden — enormous cookie-consent block (~1000 lines before events)
    'dbg':                 None,   # feed source

    # OdySea Aquarium — Cloudflare-blocked; no usable artifact, no trim possible
    'odysea':              None,



    # Arizona Mushroom Society — nav menu (duplicated) + login form before events;
    # tail trim drops the long "Past events" archive (~330 lines of historical events)
    'az_mushroom':         ("\nAMS EVENT CALENDAR\n", "Past events\n"),

    # AZ Worm Farm (Acuity widget) — 3-line timezone header before first event;
    # same marker appears on page 2 after an extra "Previous times" line is added above
    'az_worm_farm':        "\nArizona Time (GMT-07:00)\nMore times\n",

    # Backcountry Hunters & Anglers — US state chapter list + interest filters
    'backcountry_hunters': "Stewardship [https://backcountryhunters.myeventscenter.com/search/?query=Stewardship]\nPolicy [https://backcountryhunters.myeventscenter.com/search/?query=Policy]\n",

    # Changing Hands Bookstore — Drupal; 403 blocks headless Chrome currently
    'changing_hands':      None,

    # The Farm at South Mountain — WordPress Events Calendar search/view nav
    'farm_south_mtn':      None,   # feed source

    # SummerWinds Nursery — intro paragraph + location filter tabs
    'summerwinds':         "\nOnline\n(0)\n",

    # Valley Bar — TicketWeb calendar header + GDPR cookie consent footer (~2.5K)
    'valley_bar':          ("\nSun\nMon\nTue\nWed\nThu\nFri\nSat\n",
                            "\nPrivacy & Cookies Policy\n"),

    # The Sleepy Whale — weekly specials header before event listings
    'sleepy_whale':        "\nEVENTS\n",

    # Sweet Basil Cooking School — category/instructor filter + calendar mode toggle
    'sweet_basil':         "\nTag\nReset\nMonthly\nList\n",

    # East Valley Astronomy Club — Wix JS; general info before event details
    'evac':                None,   # feed source

    # Arizona Flycasters — ClubExpress search/filter panel + day-of-week header
    'az_flycasters':       "\nSunday\nMonday\nTuesday\nWednesday\nThursday\nFriday\nSaturday\n",

    # Feed sources: no HTML text, nothing to trim
    'tempe_gov':           None,
    'aba':                 None,
    'mcld':                None,
    'audubon':             None,
    'aznps':               None,
    # Checked 2026-11-28: cleaned text opens directly with events
    'heatsync':            None,   # feed source
    'idea_museum':         None,
    'idea_museum_free':    None,
    'ua_extension':        None,

    # Added 2026-11-29 (checked against cleaned text)
    'mesa_lib':            None,   # feed source
    'hdsouth':             None,   # feed source
    'santan':              None,   # feed source
    'rio_salado':          "\nShow Events\nShowing ",
    'phxtmd':              "\nContra Dance & Event Calendar\n",
    'cacss':               "\nCACSS 2026-2027 Meetings & Events\n",    # season-specific, like the URL
    'asu_events':          "(MST)\nTempe campus\nApplied filters\nClear all filters [/#results]\n",   # page shows a grid then a list view; keep the list (full titles/venues)
    'azrailway':           None,   # opens with the newest festival
}

# ---------------------------------------------------------------------------
# Derived display dicts (used by server/app.py)
# ---------------------------------------------------------------------------
# Built automatically from SITES so they never drift out of sync.

SOURCE_NAMES = {key: entry[0] for key, entry in SITES.items()}
SOURCE_COLORS = {key: entry[6] for key, entry in SITES.items()}
SOURCE_URLS = {key: entry[1].split('{')[0] for key, entry in SITES.items()}


# ---------------------------------------------------------------------------
# SITE_HINTS: optional per-site notes appended to the extraction prompt.
# Use sparingly, only for a layout quirk the model gets wrong (keep it config, not code).
# ---------------------------------------------------------------------------
SITE_HINTS = {
}


# ---------------------------------------------------------------------------
# LINK_FROM_TEXT: per-site deterministic link repair (scrape/relink.py), no LLM calls.
# For layouts where the model attaches a neighbouring event's link. Each event's url is taken
# from the page text: the first link scanning from its title line in `position` direction,
# optionally only on lines starting with `label`.
# ---------------------------------------------------------------------------
LINK_FROM_TEXT = {
    # BeWith list view: "More Info [url]" sits ABOVE each title. Models took the next
    # event's link ~90% of the time, even with a prompt hint (Nov 2026: 23/271 right; relink 269/271).
    'scottsdale_page': {'position': 'before', 'label': 'More Info'},
}


# ---------------------------------------------------------------------------
# EVENT_FILTERS: per-source event filters, applied to EVERY source type (LLM or feed) before saving
# (scrape/core.apply_event_filters). Regexes are matched against title + description + venue.
#   'exclude': drop matching events.  'include': keep only matching events.
# For location filters prefer 'exclude' (far-away places): events that list no location stay in.
# ---------------------------------------------------------------------------
EVENT_FILTERS = {
    # City calendar's Community Events category also carries city meetings and "Museum Closed" notices
    'tempe_gov': {'exclude': r"^Museum Closed$|\b(Meeting|Commission|Hearing Officer|Advisory Board|Subcommittee|Council)\b(?!.*Chorus)"},
    # Statewide calendar: drop far-away places (some items, e.g. the Chandler Home Grown festival, list no
    # location, so a nearby-town 'include' dropped them). MIM: owner finds it too pricey for family outings.
    'aba': {'exclude': r"\b(Yuma|Show Low|Payson|Cave Creek|Glendale|Apache Junction|Wickenburg|Webb Center|Tucson|Toole|Lake Havasu|Colorado|Prescott|Flagstaff|Sedona)\b|\bMIM\b|Musical Instrument Museum"},
    # Statewide society: Phoenix chapter only
    'aznps': {'include': r"\bPhoenix\b"},
    # "Open Hours" just means the space is open (~60 entries per 90 days), not an event
    'heatsync': {'exclude': r"^Open Hours$"},
    # Daily/nightly attractions included with admission (~165 copies per 90 days): clutter, not events
    'dbg': {'exclude': r"^(Winter Garden After Dark|Cactus Clubhouse|Super Bloom Art Exhibit)$"},
    'cacss': {'exclude': r"Board Meeting"},
    # "Family friendly" tag also returns athletics and degree recitals/ceremonies
    'asu_events': {'exclude': r"Sun Devil|\bvs\.?\s|Basketball|Football|Volleyball|Baseball|Softball|Hockey|Soccer|Wrestling|Gymnastics|Swim|Tennis|Doctoral|Graduate Student Recital|Commencement|Convocation|Graduation"},
}
