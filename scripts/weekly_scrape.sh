#!/usr/bin/env bash
# Run the subset of scrapers assigned to today. Invoked by events-scrape.timer.
set -euo pipefail

cd /home/ubuntu/event_tracker

# Map ISO weekday (1=Mon .. 7=Sun) to site keys.
case "$(date +%u)" in
  1) KEYS="fibber dirtydrummer yuccatap valley_bar sleepy_whale" ;;
  2) KEYS="chandler gilbert phoenix mesa" ;;
  3) KEYS="tempe_lib azmnh odysea rio_salado phxtmd" ;;
  4) KEYS="chandler_center mesa_arts scottsdale_arts tca" ;;
  # downtown_tempe and changing_hands are paused (not deleted): both block this
  # server's IP (see CHANGELOG 2026-11-24). Add them back here to re-enable.
  5) KEYS="sweet_basil summerwinds ua_extension asu_events" ;;
  6) KEYS="az_mushroom az_worm_farm backcountry_hunters az_flycasters" ;;
  7) KEYS="rak idea_museum idea_museum_free cacss azrailway" ;;
esac
# Feed sources (RSS/iCal) use no LLM calls, so they run every day.
# scottsdale_page (archived page scraper) is intentionally not scheduled.
KEYS="$KEYS tempe_gov aba mcld audubon aznps scottsdale heatsync evac asu_kerr dbg farm_south_mtn chandler_lib mesa_lib hdsouth santan"

echo "[$(date -Iseconds)] weekly_scrape: $KEYS"
exec docker compose --profile scraper run --rm scraper python llm_scraper.py $KEYS
