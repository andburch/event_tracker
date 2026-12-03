#!/usr/bin/env bash
# Thursday evening digest: score any unscored events, then push the weekend's top picks.
# Telegram: the bot's digest (same list as /weekend, with 📌/👎/🔗 buttons). If that fails for any reason
# (bot venv broken, etc.), the plain-text digest below goes to Telegram instead. ntfy always gets the plain text.
cd /home/ubuntu/event_tracker
docker compose --profile scraper run --rm scraper python score_events.py >/dev/null 2>&1 || echo "scoring failed (digest uses existing scores)" >&2
msg=$(docker exec event_tracker-web-1 python /app/scripts/weekly_digest.py) || exit 1
title=$(head -1 <<<"$msg"); body=$(tail -n +2 <<<"$msg")
if (cd /home/ubuntu/telegram-bot && timeout 120 venv/bin/python -m bot.digest); then
  NOTIFY_TELEGRAM=0 NTFY_PRIORITY=default /home/ubuntu/event_tracker/scripts/notify.sh "$title" "$body"
else
  echo "button digest failed; sending the plain digest to Telegram too" >&2
  NTFY_PRIORITY=default /home/ubuntu/event_tracker/scripts/notify.sh "$title" "$body"
fi
