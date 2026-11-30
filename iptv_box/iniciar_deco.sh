#!/bin/bash
set -euo pipefail

export DISPLAY="${DISPLAY:-:0.0}"

# 1. Configurar salida HDMI, audio HDMI y desactivar DPMS/salvapantallas
/home/ericm/configurar_hdmi.sh

# 2. Asegurar que el servidor backend esté activo
systemctl --user start iptv-deco.service 2>/dev/null || true

# 3. Esperar a que el servidor web responda en localhost:8080
for _ in $(seq 1 20); do
    if curl -sS --max-time 1 http://127.0.0.1:8080/api/status >/dev/null 2>&1; then
        break
    fi
    sleep 0.5
done

# 4. Evitar instancias duplicadas usando PID file y abrir la pantalla minimalista de TV
PIDFILE="/tmp/iptv-tv-window.pid"
if [ -f "$PIDFILE" ]; then
    OLD_PID="$(cat "$PIDFILE" 2>/dev/null || true)"
    if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
        kill -TERM "$OLD_PID" 2>/dev/null || true
        sleep 1
    fi
fi
echo $$ > "$PIDFILE"
exec /usr/bin/python3 /home/ericm/iptv_box/tv_window.py
