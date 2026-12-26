#!/usr/bin/env bash
set -eu

export HOME=/home/fish
export XDG_CONFIG_HOME=/home/fish/.config
export XDG_RUNTIME_DIR=/home/fish/run
export PATH="/opt/node/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export DISPLAY=:99
export NERONET_UPDATE_CHECK=0

BOT_QQ="${DAFEIYU_BOT_QQ:-849697616}"
WS_URL="${ASTRBOT_WS_URL:-ws://astrbot:16199/ws}"
WS_TOKEN="${ONEBOT_WS_TOKEN:-dafeiyu_neronet_ws_token_2026}"

mkdir -p /home/fish/neronet/config /home/fish/.config/QQ /home/fish/run /tmp/.X11-unix
chmod 1777 /tmp/.X11-unix
chown -R fish:fish /home/fish/neronet /home/fish/.config /home/fish/run

CONTAINER_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
MGMT_HOSTS='["127.0.0.1", "::1", "localhost"]'
if [ -n "$CONTAINER_IP" ]; then
  MGMT_HOSTS="[\"127.0.0.1\", \"::1\", \"localhost\", \"${CONTAINER_IP}\"]"
fi

cat > /home/fish/neronet-profile.json <<EOF
{
  "schema": 1,
  "mode": "portable",
  "allowedComputerName": null,
  "qqExecutable": "/opt/QQ/qq",
  "installRoot": "/opt",
  "homeRoot": "/home/fish",
  "qqArguments": ["--no-sandbox", "--disable-gpu"],
  "restartRunningQQ": false,
  "managementHosts": ${MGMT_HOSTS}
}
EOF
chown fish:fish /home/fish/neronet-profile.json

# Start virtual X display + tiny window manager + VNC + browser noVNC on 6080
rm -f /tmp/.X99-lock
gosu fish Xvfb :99 -screen 0 1120x760x24 -nolisten tcp >/tmp/xvfb.log 2>&1 &
sleep 1
gosu fish fluxbox >/tmp/fluxbox.log 2>&1 &
gosu fish x11vnc -display :99 -localhost -forever -shared -nopw -rfbport 5900 >/tmp/x11vnc.log 2>&1 &
websockify --web=/usr/share/novnc 0.0.0.0:6080 127.0.0.1:5900 >/tmp/novnc.log 2>&1 &

echo "[neronet] noVNC QQ login page ready on :6080/vnc.html (bind host 127.0.0.1:6080)"

# Background watcher: as soon as NeroNet generates config/onebot_<QQ>.json, wire reverse WS -> AstrBot automatically
(
  WIRED_FILE=""
  while true; do
    sleep 4
    CFG="$(ls -1 /home/fish/neronet/config/onebot_*.json 2>/dev/null | head -n 1 || true)"
    if [ -n "$CFG" ] && [ "$CFG" != "$WIRED_FILE" ]; then
      echo "[neronet] Wiring OneBot reverse WS -> ${WS_URL} for ${CFG}"
      if gosu fish /opt/node/bin/node /opt/neronet/integrations/astrbot/connect-astrbot.mjs \
          --home /home/fish/neronet --url "$WS_URL" --token "$WS_TOKEN" >/tmp/wire.log 2>&1; then
        WIRED_FILE="$CFG"
        echo "[neronet] Reverse WS wired successfully; reloading NeroNet if needed."
        cat /tmp/wire.log
        # Restart NeroNet cleanly once so the newly wired reverse-WS takes effect immediately
        gosu fish /bin/bash -lc "cd /opt/neronet && ./stop.sh --home /home/fish/neronet || true"
        sleep 2
        gosu fish /bin/bash -lc "cd /opt/neronet && ./start.sh --profile /home/fish/neronet-profile.json --home /home/fish/neronet --node /opt/node/bin/node --wait 15 || true"
      else
        cat /tmp/wire.log || true
      fi
    fi
  done
) &

# Start NeroNet (launches LinuxQQ inside Xvfb :99)
gosu fish /bin/bash -lc "cd /opt/neronet && ./start.sh --profile /home/fish/neronet-profile.json --home /home/fish/neronet --node /opt/node/bin/node --wait 15 || true"

# Keep container alive and forward stop signals cleanly
cleanup() {
  echo "[neronet] Shutting down..."
  gosu fish /bin/bash -lc "cd /opt/neronet && ./stop.sh --home /home/fish/neronet || true"
  exit 0
}
trap cleanup TERM INT

while true; do
  sleep 10
done
