#!/usr/bin/env bash
# Send a push alert via Telegram and ntfy.sh. Usage: notify.sh "Title" "Message"
# Optional: NTFY_PRIORITY=low|default|high|urgent (default high).
# Optional: NOTIFY_BUTTONS='<json rows>' adds Telegram buttons (tg_notify.py --buttons format). If the buttons are
# refused, the alert is sent again without them: a bad button never stops an alert.
# high/urgent alerts are sent twice: now, and a "(repeat)" that ntfy.sh itself
# delivers 30 min later (Delay header), in case the phone's push was dropped.
# Topic lives in ~/.config/homeserver-alerts/topic (subscribe to it in the ntfy app).
TOPIC_FILE="/home/ubuntu/.config/homeserver-alerts/topic"
[ -r "$TOPIC_FILE" ] || { echo "notify: topic file $TOPIC_FILE missing/unreadable - alert NOT sent" >&2; exit 1; }
URL="https://ntfy.sh/$(cat "$TOPIC_FILE")"
PRIORITY="${NTFY_PRIORITY:-high}"
case "$PRIORITY" in high|urgent) TAGS=warning ;; *) TAGS=white_check_mark ;; esac
# Telegram (primary since 2026-12-02; ntfy kept in parallel for now). low = silent. The full text is
# sent (Telegram shows up to 4096 chars; the ntfy Android app cuts at ~265). Skip with NOTIFY_TELEGRAM=0.
TG_OK=1
if [ "${NOTIFY_TELEGRAM:-1}" = 1 ] && [ -r /home/ubuntu/.config/homeserver-alerts/telegram_token ]; then
  QUIET=""; [ "$PRIORITY" = low ] || [ "$PRIORITY" = min ] && QUIET="--quiet"
  if [ -n "${NOTIFY_BUTTONS:-}" ]; then
    python3 /home/ubuntu/maintenance/tg_notify.py "$1" "$2" $QUIET --buttons "$NOTIFY_BUTTONS"; rc=$?
    if [ "$rc" = 2 ]; then   # buttons refused (nothing was sent): send without them
      python3 /home/ubuntu/maintenance/tg_notify.py "$1" "$2" $QUIET || TG_OK=0
    elif [ "$rc" != 0 ]; then TG_OK=0; fi
  else
    python3 /home/ubuntu/maintenance/tg_notify.py "$1" "$2" $QUIET || TG_OK=0
  fi
fi
curl -fsS --max-time 15 -H "Title: $1" -H "Priority: $PRIORITY" -H "Tags: $TAGS" \
  -d "$2" "$URL" > /dev/null || { [ "$TG_OK" = 1 ] && [ "${NOTIFY_TELEGRAM:-1}" = 1 ] || exit 1; }
if [ "$PRIORITY" = high ] || [ "$PRIORITY" = urgent ]; then
  curl -fsS --max-time 15 -H "Title: $1 (2nd reminder)" -H "Priority: $PRIORITY" -H "Tags: $TAGS" \
    -H "Delay: 30m" -d "SECOND REMINDER of an alert first sent 30 min ago ($(date '+%a %-I:%M %p')). It may have cleared since; a later \"all clear\" message would say so.

$2" "$URL" > /dev/null \
    || echo "notify: repeat could not be scheduled (first alert WAS sent)" >&2
fi
exit 0
