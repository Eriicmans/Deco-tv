"""Configuración central, rutas y utilidades de red para Deco TV IPTV."""

from __future__ import annotations

import logging
import os
import socket
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
M3U_PATH = Path(os.environ.get("IPTV_M3U_PATH", str(Path.home() / "canales.m3u")))
FAVORITES_PATH = APP_DIR / "favorites.json"

_DEFAULT_UPDATER = APP_DIR.parent / "actualizar_canales.py"
UPDATER_SCRIPT = Path(
    os.environ.get(
        "IPTV_UPDATER_SCRIPT",
        str(_DEFAULT_UPDATER if _DEFAULT_UPDATER.exists() else Path.home() / "actualizar_canales.py"),
    )
)

AGY_BIN = Path(os.environ.get("AGY_BIN", str(Path.home() / ".local/bin/agy")))
MPV_SOCK = Path("/tmp/iptv-mpv.sock")
ACESTREAM_API = os.environ.get(
    "ACESTREAM_API", "http://127.0.0.1:6878/webui/api/service?method=get_version"
)
PORT = int(os.environ.get("IPTV_PORT", "8080"))

# Auto-suspensión tras finalizar el partido:
# 27 minutos (1620s) de espera post-partido + 3 minutos (180s) de aviso en pantalla y móvil.
AUTO_SUSPEND_GRACE_SECONDS = int(os.environ.get("IPTV_POST_MATCH_GRACE_SECS", "1620"))
AUTO_SUSPEND_WARNING_SECONDS = int(os.environ.get("IPTV_POST_MATCH_WARN_SECS", "180"))
AUTO_SUSPEND_SCORE_POLL_INTERVAL = 20.0

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("iptv_box")


def get_local_ip() -> str:
    """Devuelve la IP LAN local del equipo (o 127.0.0.1 si no hay salida)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
