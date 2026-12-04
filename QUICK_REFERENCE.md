# Quick Reference Card

## Common Commands

```bash
# Scraping
python llm_scraper.py                    # Scrape all sites
python llm_scraper.py fibber mesa        # Scrape specific sites
python llm_scraper.py list               # List all available sites
python llm_scraper.py --no-purge         # Append without deleting existing events

# Scoring  (runs daily via events-score.timer; NOT triggered by scraping or profile changes)
python score_events.py                   # Score only events where score IS NULL
python score_events.py --all             # Re-score every future event (after profile change)

# Web Interface
python server/app.py                     # Start web server (http://localhost:5000)

# Testing
python tools/test_scraper.py <site>        # Test individual scraper
python tools/test_scraper.py <site> --dump # Test with HTML dump
python tools/check_groq_quota.py           # Check per-minute tokens & daily requests (NOT daily tokens)
```

> **Quota caveat:** `tools/check_groq_quota.py` only shows per-minute token (TPM) and daily request (RPD) limits from Groq's API headers. Groq does **not** expose daily token (TPD) usage in headers. The `/llm-usage` dashboard computes rolling 24h token usage from the DB and is the authoritative source for daily token budget status.

## File Locations

| File | Purpose |
|------|---------|
| `sources.py` | **EDIT THIS** to add new scrapers -- contains `SITES` AND `TRIM_PATTERNS` |
| `scrape/pagination.py` | Pagination logic (rarely edit) |
| `scrape/core.py` | Low-level utilities (rarely edit) |
| `scrape/artifacts.py` | Per-scrape artifact writer (rarely edit) |
| `llm/provider.py` | Unified Groq/Ollama call path (rarely edit) |
| `llm/rate_limiter.py` | Multi-key TPM/TPD rate limiter (rarely edit) |
| `debug/` | Step-by-step debug pipeline tools |
| `tools/` | CLI utilities (`test_scraper.py`, `tools/check_groq_quota.py`) |
| `llm_scraper.py` | Main scraper (rarely edit) |
| `HOW_TO_ADD_SCRAPERS.md` | Guide for adding scrapers |
| `ARCHITECTURE.md` | Complete system documentation |
| `.env` | API keys (create from `.env.example`) |
| `events.db` | SQLite database (auto-created) |
| `debug_artifacts/` | Cleaned-text artifacts used for trim pattern research |

## Adding a New Scraper (10-15 minutes)

1. **Open** `sources.py`
2. **Add** to `SITES` dict:
   ```python
   'mykey': (
       'Display Name',
       'https://example.com/events',
       True,  # Selenium? (True for JS sites, False for static)
       5,     # Wait seconds after page load
       5,     # Max pages to scrape
       '',    # Optional notes
       ('#ffffff', '#000000', '#333333'),  # Colors (bg, border, text)
       None,  # Pagination config (see below)
   ),
   ```
3. **Collect artifact and find trim pattern:**
   ```bash
   python3 debug/collect_artifacts.py     # saves debug_artifacts/<key>/page_1_cleaned.txt
   head -200 debug_artifacts/mykey/page_1_cleaned.txt
   # Find last line of boilerplate before first event; pick a 2-3 line span
   python3 -c "print(open('debug_artifacts/mykey/page_1_cleaned.txt').read().count('your pattern'))"
   # must print 1
   ```
4. **Add** to `TRIM_PATTERNS` dict (same file, section below `SITES`):
   ```python
   'mykey': "\nLast Filter Item\nAnother Stable Line\n",
   # or None if page starts directly with events
   ```
5. **Test**: `python llm_scraper.py mykey`

## Pagination Types

| Type | When to Use | Config Example |
|------|-------------|----------------|
| `None` (LLM) | Most sites with standard pagination | `None` |
| `multi_month` | Monthly calendars | `{'type': 'multi_month', 'url_template': '...'}` |
| `url_param` | ?page=N in URL | `{'type': 'url_param', 'param_name': 'page', 'start_index': 1}` |
| `js_button` | JavaScript "Next" buttons | `{'type': 'js_button', 'button_selector': 'a.next'}` |
| `calendar_grid` | Month grids needing date context | `{'type': 'calendar_grid', 'url_template': '...'}` |

## Troubleshooting

| Problem | Solution |
|---------|----------|
| "Access Denied" / 403 | Increase `wait` to 10-15 seconds |
| No events found | Check if `use_selenium` should be `True` |
| Pagination not working | Try different pagination type |
| API quota exceeded | Check `/llm-usage` dashboard for daily token status; `tools/check_groq_quota.py` does NOT show daily tokens |
| Scraper fails | Check `/health` dashboard for details |

## Architecture Flow

```
User runs: python llm_scraper.py fibber
    │
    ├─▶ Load config from sources.py (SITES + TRIM_PATTERNS)
    ├─▶ scrape.pagination.scrape_with_pagination()
    │   ├─▶ fetch_selenium() or fetch_requests()
    │   ├─▶ clean_html()       -- strips tags, inlines links
    │   ├─▶ apply_trim()       -- strips site-specific boilerplate
    │   └─▶ ask_llm() → Groq API
    ├─▶ Save events to database
    └─▶ Print summary
```

## Debug Pipeline

```bash
python3 debug/fetch.py <key>             # Stage 1: fetch raw HTML
python3 debug/clean.py <key>             # Stage 2: clean HTML + apply trim
python3 debug/chunk.py <key>             # Stage 3: visualize chunking
python3 debug/llm.py <key>               # Stage 4+5: LLM call + parse
python3 debug/pipeline.py <key>          # Full pipeline, interactive pauses
python3 debug/collect_artifacts.py       # Collect page_1_cleaned.txt for all sites
```

## Web Interface Routes

| Route | Purpose |
|-------|---------|
| `/` | Event list (sorted by score) |
| `/calendar` | Monthly calendar view |
| `/profile` | User preferences |
| `/health` | Scraper health dashboard |
| `/feedback` | Submit interested/not interested |
| `/pin` | Pin/unpin an event: `{"event_id"}` toggles (web UI); `{"event_id", "pinned": true}` sets it (Telegram bot) |
| `/api/events` | Upcoming events as JSON for the Telegram bot: `?start=&end=&sort=score\|date&q=&limit=` |

## Database Tables

| Table | Purpose |
|-------|---------|
| `Event` | Scraped events |
| `ScraperRun` | Scraping history |
| `UserProfile` | User preferences |
| `FeedbackHistory` | User feedback |
| `PreferenceProfileHistory` | Preference evolution |

## Configuration Files

| File | Purpose |
|------|---------|
| `.env` | API keys (GROQ_API_KEY) |
| `config.py` | App settings (DB path, coordinates, LLM params) |
| `sources.py` | Scraper configurations |

## Key Design Principles

1. **Configuration Over Code** - Add scrapers by editing config, not writing code
2. **LLM-First** - No brittle CSS selectors, resilient to redesigns
3. **Separation of Concerns** - Config → Engine → Utilities → API
4. **Fail-Safe** - Retry logic, graceful degradation, comprehensive logging

## Performance

- Static sites: ~2-5 seconds per page
- JavaScript sites: ~8-15 seconds per page
- LLM extraction: ~5-10 seconds per page
- Single site: 30-60 seconds
- All 23 sites: 15-30 minutes

## Getting Help

1. Check [HOW_TO_ADD_SCRAPERS.md](HOW_TO_ADD_SCRAPERS.md) for detailed examples
2. Check [ARCHITECTURE.md](ARCHITECTURE.md) for system documentation
3. Check `/health` dashboard for scraper status
4. Test individual scrapers: `python tools/test_scraper.py <key>`
5. Check logs for error messages

## Example: Adding Fibber Magees

```python
# In sources.py SITES dict:
'fibber': (
    'Fibber Magees',                              # Display name
    'https://www.fibbermageespub.com/events',     # URL
    False,                                        # Static HTML (no JS)
    3,                                            # Wait 3 seconds
    5,                                            # Max 5 pages
    '',                                           # No special notes
    ('#fff7ed', '#c2410c', '#7c2d12'),           # Orange theme
    None,                                         # LLM pagination (default)
),
```

Test: `python llm_scraper.py fibber`

Result: ✅ Found 25 events, added 7 new ones in 47s

## Maintenance Checklist

- [ ] Backup `events.db` before major changes
- [ ] Test scrapers after adding new ones
- [ ] Monitor `/health` dashboard for failures
- [ ] Check daily token budget on `/llm-usage` dashboard (not `tools/check_groq_quota.py` — that only shows per-minute limits)
- [ ] Update documentation when adding features
- [ ] Commit changes to git regularly

## Quick Debugging

```bash
# Test a scraper
python llm_scraper.py mysite

# See raw HTML
python tools/test_scraper.py mysite --dump

# Check health
python server/app.py
# Visit http://localhost:5000/health

# Check per-minute quota (daily tokens are on /llm-usage dashboard)
python tools/check_groq_quota.py

# Check database
sqlite3 events.db "SELECT COUNT(*) FROM event;"
```

## Docker workflow

Three services: `web` (Flask UI, always up), `scraper` (ephemeral, profile-gated), `ollama` (optional, profile-gated). `web` + `scraper` share the events DB via the `events_data` named volume; `.:/app` is bind-mounted so code edits and scrape artifacts (`debug_artifacts/`) are live on the host.

```bash
# Default: web only (Groq handles all LLM work)
docker compose up -d --build
docker compose logs -f web

# One-shot scraping / scoring via ephemeral scraper container
docker compose run --rm scraper python llm_scraper.py <key>
docker compose run --rm scraper python score_events.py
docker compose run --rm scraper python score_events.py --all
docker compose run --rm scraper python tools/test_scraper.py <key>
docker compose run --rm scraper python debug/collect_artifacts.py
docker compose run --rm scraper python tools/check_groq_quota.py

# Optional local Ollama (only needed if Groq is exhausted)
docker compose --profile ollama up -d
docker compose exec ollama ollama pull gemma3:4b    # one-time
docker compose exec ollama ollama list

# Scrape artifacts are live at ./debug_artifacts/<source>/ on the host

docker compose down                                 # stop; named volumes preserved
```
