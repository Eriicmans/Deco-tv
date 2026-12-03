#!/usr/bin/env python3
"""Servidor HTTP ligero para Deco TV IPTV (mando web móvil + pantalla TV + API REST)."""

from __future__ import annotations

import json
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

try:
    import qrcode
    import qrcode.image.svg
except ImportError:
    qrcode = None  # type: ignore[assignment]

try:
    from config import PORT, STATIC_DIR, get_local_ip, log
    from controller import IPTVController
except ImportError:
    from .config import PORT, STATIC_DIR, get_local_ip, log
    from .controller import IPTVController

STATIC_CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}

WALLPAPER_CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}

APP_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">'
    '<rect width="128" height="128" rx="28" fill="#09090b"/>'
    '<rect x="18" y="28" width="92" height="62" rx="12" fill="none" stroke="#3b82f6" stroke-width="8"/>'
    '<polygon points="55,46 55,72 79,59" fill="#f4f4f5"/>'
    '<line x1="42" y1="104" x2="86" y2="104" stroke="#3b82f6" stroke-width="8" stroke-linecap="round"/>'
    "</svg>"
).encode("utf-8")


class IPTVHTTPServer(ThreadingHTTPServer):
    """Servidor HTTP multihilo con referencia inyectada al IPTVController."""

    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], controller: IPTVController) -> None:
        self.controller = controller
        super().__init__(server_address, Handler)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def controller(self) -> IPTVController:
        return self.server.controller  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        # Silenciar logs de polling frecuente para no escribir en disco
        if args and isinstance(args[0], str) and "/api/status" in args[0]:
            return
        log.info("%s - %s", self.address_string(), fmt % args)

    def _send_bytes(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, obj: Any, status: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(raw, "application/json; charset=utf-8", status=status)

    def _send_file(self, path: Path, content_type: str) -> None:
        if not path.exists():
            self._send_bytes(b"Not found", "text/plain", status=HTTPStatus.NOT_FOUND)
            return
        self._send_bytes(path.read_bytes(), content_type)

    def _send_safe_static(self, root: Path, rel_path: str, allowed_types: Dict[str, str]) -> None:
        """Sirve un archivo dentro de `root` bloqueando cualquier intento de path traversal."""
        try:
            root_resolved = root.resolve()
            candidate = (root_resolved / urllib.parse.unquote(rel_path).lstrip("/")).resolve()
            candidate.relative_to(root_resolved)
        except (ValueError, OSError):
            self._send_bytes(b"Not Found", "text/plain", status=HTTPStatus.NOT_FOUND)
            return

        ctype = allowed_types.get(candidate.suffix.lower())
        if ctype and candidate.is_file():
            self._send_file(candidate, ctype)
        else:
            self._send_bytes(b"Not Found", "text/plain", status=HTTPStatus.NOT_FOUND)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 65536))
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        ctrl = self.controller

        if path in ("/", "/index.html", "/remote"):
            self._send_file(STATIC_DIR / "remote.html", "text/html; charset=utf-8")
        elif path in ("/tv", "/tv.html"):
            self._send_file(STATIC_DIR / "tv.html", "text/html; charset=utf-8")
        elif path.startswith("/static/"):
            self._send_safe_static(STATIC_DIR, path[len("/static/"):], STATIC_CONTENT_TYPES)
        elif path == "/api/wallpapers":
            wp_dir = STATIC_DIR / "wallpapers"
            files = []
            if wp_dir.is_dir():
                for p in sorted(wp_dir.iterdir()):
                    if p.is_file() and p.suffix.lower() in WALLPAPER_CONTENT_TYPES:
                        files.append(f"/wallpapers/{urllib.parse.quote(p.name)}")
            self._send_json({"wallpapers": files})
        elif path.startswith("/wallpapers/"):
            self._send_safe_static(
                STATIC_DIR / "wallpapers", path[len("/wallpapers/"):], WALLPAPER_CONTENT_TYPES
            )
        elif path == "/manifest.json":
            manifest = {
                "name": "Mi Deco IPTV",
                "short_name": "Deco TV",
                "start_url": "/",
                "display": "standalone",
                "background_color": "#09090b",
                "theme_color": "#09090b",
                "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
            }
            self._send_json(manifest)
        elif path == "/icon.svg":
            self._send_bytes(APP_ICON_SVG, "image/svg+xml")
        elif path == "/api/qr.svg":
            remote_url = f"http://{get_local_ip()}:{PORT}"
            if qrcode is None:
                fallback_svg = (
                    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 240">'
                    '<rect width="240" height="240" fill="#ffffff"/>'
                    '<text x="120" y="120" text-anchor="middle" font-family="sans-serif" font-size="14" fill="#111">'
                    f"{remote_url}</text></svg>"
                ).encode("utf-8")
                self._send_bytes(fallback_svg, "image/svg+xml")
                return
            qr = qrcode.QRCode(border=2, box_size=10)
            qr.add_data(remote_url)
            qr.make(fit=True)
            img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
            svg_bytes = img.to_string(encoding="utf-8")
            self._send_bytes(svg_bytes, "image/svg+xml")
        elif path == "/api/status":
            self._send_json(ctrl.get_status())
        elif path == "/api/audio":
            self._send_json(ctrl.get_audio_tracks())
        elif path == "/api/metrics":
            self._send_json(ctrl.metrics.collect())
        elif path == "/api/agenda":
            qs = urllib.parse.parse_qs(parsed.query)
            force = (qs.get("force", ["0"])[0] or "0").lower() in ("1", "true", "yes")
            self._send_json(ctrl.get_agenda(force=force))
        elif path == "/api/scores":
            qs = urllib.parse.parse_qs(parsed.query)
            force = (qs.get("force", ["0"])[0] or "0").lower() in ("1", "true", "yes")
            self._send_json(ctrl.get_live_scores(force=force))
        elif path == "/api/channels":
            ctrl.reload_channels_if_needed()
            with ctrl.lock:
                self._send_json(
                    {
                        "channels": ctrl.channels,
                        "groups": ctrl.get_groups(),
                        "favorites": list(ctrl.favorites),
                        "updated_at": int(ctrl.m3u_mtime),
                    }
                )
        else:
            self._send_bytes(b"Not Found", "text/plain", status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self._read_json()
        ctrl = self.controller

        if path == "/api/play":
            res = ctrl.play(
                channel_id=body.get("id"),
                index=body.get("index"),
                event=body.get("event"),
                preserve_event=bool(body.get("preserve_event")),
            )
            self._send_json(res, status=200 if res.get("ok") else 400)
        elif path == "/api/stop":
            self._send_json(ctrl.stop())
        elif path == "/api/pause":
            self._send_json(ctrl.toggle_pause())
        elif path == "/api/audio":
            tid = body.get("id") if body.get("id") is not None else body.get("aid")
            if tid is not None:
                res = ctrl.set_audio_track(tid)
                self._send_json(res, status=200 if res.get("ok") else 400)
            else:
                self._send_json(ctrl.cycle_audio())
        elif path == "/api/zap":
            direction = int(body.get("dir", 1))
            self._send_json(ctrl.zap(1 if direction >= 0 else -1))
        elif path == "/api/volume":
            res = ctrl.set_volume(
                level=body.get("level"),
                delta=body.get("delta"),
                mute=body.get("mute"),
            )
            self._send_json({"ok": True, **res})
        elif path == "/api/favorite":
            cid = str(body.get("id", ""))
            if not cid:
                self._send_json({"ok": False, "error": "Falta id"}, status=400)
                return
            is_fav = ctrl.toggle_favorite(cid)
            self._send_json({"ok": True, "favorite": is_fav, "favorites": list(ctrl.favorites)})
        elif path == "/api/refresh":
            self._send_json(ctrl.refresh_channels_remote())
        elif path == "/api/help":
            res = ctrl.toggle_remote_help(action=body.get("action"))
            self._send_json(res, status=200 if res.get("ok") else 500)
        elif path == "/api/suspend":
            self._send_json(ctrl.suspend_system())
        elif path == "/api/poweroff":
            self._send_json(ctrl.poweroff_system())
        elif path == "/api/auto-suspend/cancel":
            self._send_json(ctrl.cancel_auto_suspend())
        elif path == "/api/auto-suspend/test":
            self._send_json(
                ctrl.trigger_auto_suspend_test(
                    grace_seconds=body.get("grace_seconds"),
                    warning_seconds=body.get("warning_seconds"),
                )
            )
        else:
            self._send_json({"ok": False, "error": "Endpoint no encontrado"}, status=404)


def create_server(
    host: str = "0.0.0.0",
    port: int = PORT,
    controller: Optional[IPTVController] = None,
) -> IPTVHTTPServer:
    """Crea el servidor HTTP listo para servir peticiones."""
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    ctrl = controller if controller is not None else IPTVController()
    return IPTVHTTPServer((host, port), ctrl)


def main() -> None:
    server = create_server()
    log.info(
        "Servidor IPTV Deco escuchando en http://0.0.0.0:%d (LAN: http://%s:%d)",
        PORT,
        get_local_ip(),
        PORT,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.controller.stop()
        server.server_close()


if __name__ == "__main__":
    main()
