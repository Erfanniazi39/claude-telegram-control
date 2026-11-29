#!/bin/sh
# Alert once through the Telegram Bot API when the ctc service is down (ctc-ping.timer).
# "Down" means two checks in a row, so a restart in progress stays quiet.
set -eu
env_file="${CTC_ENV_FILE:-$HOME/.config/ctc/.env}"
state="${XDG_RUNTIME_DIR:-/tmp}/ctc-ping"

if systemctl --user is-active --quiet ctc; then
    rm -f "$state.down" "$state.sent"
    exit 0
fi
[ -e "$state.sent" ] && exit 0
if [ ! -e "$state.down" ]; then
    touch "$state.down"
    exit 0
fi

# Read single values; the file is never executed.
value() {
    sed -n "s/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}$1=//p" "$env_file" |
        tail -n 1 | tr -d "\r\"'"
}
token=$(value TELEGRAM_BOT_TOKEN)
chat=$(value ALLOWED_USER_ID)
if [ -z "$token" ] || [ -z "$chat" ]; then
    echo "ctc-ping: token or user id missing in the env file" >&2
    exit 1
fi
proxy=$(value HTTPS_PROXY)
if [ -n "$proxy" ]; then
    export HTTPS_PROXY="$proxy"
fi

# The URL holds the token, so it goes to curl on stdin, not on the command line.
printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$token" |
    curl --silent --fail --max-time 30 --output /dev/null --config - \
        --data-urlencode "chat_id=$chat" \
        --data-urlencode "text=⚠️ CTC is down: the ctc service is not running. Check: systemctl --user status ctc"
touch "$state.sent"
