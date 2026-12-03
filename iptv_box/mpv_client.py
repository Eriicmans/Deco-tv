"""Cliente de control para mpv: ciclo de vida del proceso, IPC Unix y overlays ASS."""

from __future__ import annotations

import json
import os
import socket
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from config import MPV_SOCK
except ImportError:
    from .config import MPV_SOCK

LANG_NAMES = {
    "spa": "Español",
    "es": "Español",
    "eng": "Inglés",
    "en": "Inglés",
    "cat": "Catalán",
    "ca": "Catalán",
    "eus": "Euskera",
    "baq": "Euskera",
    "eu": "Euskera",
    "glg": "Gallego",
    "gl": "Gallego",
    "por": "Portugués",
    "pt": "Portugués",
    "fra": "Francés",
    "fre": "Francés",
    "fr": "Francés",
    "ita": "Italiano",
    "it": "Italiano",
    "deu": "Alemán",
    "ger": "Alemán",
    "de": "Alemán",
    "qaa": "V.O. / Alternativo",
    "qad": "Audiodescripción",
    "mul": "Múltiple",
    "und": "",
}


def format_audio_tracks(raw_tracks: Any) -> List[Dict[str, Any]]:
    """Convierte la lista `track-list` de mpv en pistas de audio legibles para el mando."""
    tracks: List[Dict[str, Any]] = []
    if not isinstance(raw_tracks, list):
        return tracks

    for t in raw_tracks:
        if not isinstance(t, dict) or t.get("type") != "audio":
            continue
        tid = t.get("id")
        if tid is None:
            continue
        title = str(t.get("title") or "").strip()
        lang_code = str(t.get("lang") or "").strip().lower()
        lang_label = LANG_NAMES.get(lang_code, lang_code.upper() if lang_code else "")
        codec = str(t.get("codec") or "").strip().upper()
        channels = str(t.get("demux-channels") or "").strip()
        if not channels and t.get("audio-channels"):
            ch_count = t.get("audio-channels")
            channels = "stereo" if ch_count == 2 else ("mono" if ch_count == 1 else f"{ch_count}ch")

        if title:
            label = title
            if lang_label and lang_label.lower() not in title.lower():
                label = f"{title} ({lang_label})"
        elif lang_label:
            label = f"Pista {tid} · {lang_label}"
        else:
            label = f"Pista {tid}"

        meta_parts = [p for p in (codec, channels) if p]
        tracks.append(
            {
                "id": tid,
                "label": label,
                "title": title,
                "lang": lang_label or lang_code,
                "meta": " · ".join(meta_parts),
                "selected": bool(t.get("selected")),
            }
        )
    return tracks


def ass_escape(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def ass_rounded_rect(x1: int, y1: int, x2: int, y2: int, r: int) -> str:
    """Dibuja un rectángulo con esquinas redondeadas en sintaxis vectorial ASS."""
    r = min(r, max(0, (x2 - x1) // 2), max(0, (y2 - y1) // 2))
    k = int(round(r * 0.55228))
    return (
        f"m {x1 + r} {y1} "
        f"l {x2 - r} {y1} "
        f"b {x2 - r + k} {y1} {x2} {y1 + r - k} {x2} {y1 + r} "
        f"l {x2} {y2 - r} "
        f"b {x2} {y2 - r + k} {x2 - r + k} {y2} {x2 - r} {y2} "
        f"l {x1 + r} {y2} "
        f"b {x1 + r - k} {y2} {x1} {y2 - r + k} {x1} {y2 - r} "
        f"l {x1} {y1 + r} "
        f"b {x1} {y1 + r - k} {x1 + r - k} {y1} {x1 + r} {y1}"
    )


class MpvClient:
    """Encapsula el subproceso mpv, el socket IPC y el overlay de auto-suspensión."""

    def __init__(self, sock_path: Path = MPV_SOCK) -> None:
        self.sock_path = sock_path
        self.proc: Optional[subprocess.Popen] = None
        self._osd_sock: Optional[socket.socket] = None

    @property
    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def command(self, cmd: Any, timeout: float = 0.8) -> Optional[Dict[str, Any]]:
        """Envía un comando JSON-IPC a mpv y devuelve la respuesta."""
        if not self.sock_path.exists() or not hasattr(socket, "AF_UNIX"):
            return None
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(timeout)
                sock.connect(str(self.sock_path))
                payload = (json.dumps({"command": cmd}) + "\n").encode("utf-8")
                sock.sendall(payload)
                buf = b""
                while b"\n" not in buf:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                for line in buf.decode("utf-8", errors="replace").splitlines():
                    try:
                        obj = json.loads(line)
                        if "error" in obj:
                            return obj
                    except json.JSONDecodeError:
                        continue
        except Exception:
            return None
        return None

    def spawn(self, media_title: str, stream_url: str) -> None:
        """Lanza mpv en pantalla completa reproduciendo stream_url."""
        env = os.environ.copy()
        env.setdefault("DISPLAY", ":0.0")
        cmd = [
            "mpv",
            "--fs",
            "--ontop",
            "--no-border",
            "--no-terminal",
            "--no-ytdl",
            "--force-window=no",
            "--hwdec=auto-safe",
            "--scale=spline36",
            "--cscale=spline36",
            "--dscale=mitchell",
            "--deband=no",
            "--cache=yes",
            "--cache-secs=20",
            "--demuxer-max-bytes=64MiB",
            "--demuxer-max-back-bytes=16MiB",
            "--network-timeout=25",
            "--no-osc",
            "--osd-level=1",
            "--osd-font-size=34",
            "--osd-duration=3000",
            "--osd-color=#F4F4F5",
            "--osd-border-color=#09090B",
            "--osd-border-size=2.0",
            "--cursor-autohide=always",
            f"--force-media-title={media_title}",
            f"--input-ipc-server={self.sock_path}",
            stream_url,
        ]
        self.proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def cleanup_socket(self) -> None:
        try:
            if self.sock_path.exists():
                self.sock_path.unlink()
        except OSError:
            pass

    def kill(self) -> None:
        """Cierra limpiamente mpv (quit por IPC, luego terminate/kill) y borra el socket."""
        self.close_osd_socket()
        proc = self.proc
        self.proc = None
        if proc is not None and proc.poll() is None:
            try:
                self.command(["quit"], timeout=0.4)
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        self.cleanup_socket()

    # ---------- Overlays ASS sobre vídeo ----------
    def close_osd_socket(self) -> None:
        sock = self._osd_sock
        self._osd_sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    def _send_osd_overlay(self, payload: Dict[str, Any]) -> bool:
        if not self.sock_path.exists() or not hasattr(socket, "AF_UNIX"):
            self.close_osd_socket()
            return False
        raw = (json.dumps({"command": payload}) + "\n").encode("utf-8")
        for _ in range(2):
            try:
                if self._osd_sock is None:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.settimeout(0.5)
                    s.connect(str(self.sock_path))
                    self._osd_sock = s
                self._osd_sock.sendall(raw)
                buf = b""
                while b"\n" not in buf:
                    chunk = self._osd_sock.recv(4096)
                    if not chunk:
                        raise OSError("EOF")
                    buf += chunk
                return True
            except Exception:
                self.close_osd_socket()
        return False

    def clear_suspend_osd(self) -> None:
        if self._osd_sock is not None:
            self._send_osd_overlay({"name": "osd-overlay", "id": 1, "format": "none", "data": ""})
        self.close_osd_socket()

    def show_suspend_osd(self, remaining: int, total: int, reason: str) -> None:
        """Dibuja la tarjeta flotante '¿Sigues ahí?' con cuenta atrás sobre mpv."""
        if self.proc is None:
            return
        total = max(1, total)
        ratio = max(0.0, min(1.0, remaining / float(total)))
        critical = remaining <= 30

        # Paleta cálida estilo Smart TV (colores ASS en BGR: &HBBGGRR&)
        accent_bgr = "&H7171F8&" if critical else "&H8FC6F3&"
        pill_text_bgr = "&HFFFFFF&" if critical else "&H12181C&"
        border_bgr = "&H808AF4&" if critical else "&HE8F8FF&"
        border_alpha = "&H70&" if critical else "&HBE&"

        mins, secs = divmod(remaining, 60)
        t_str = f"{mins}:{secs:02d}" if mins else f"{secs}s"
        reason_clean = ass_escape(reason[:58]) if reason else "El partido ha terminado"
        sub_line = f"{reason_clean} · El deco entrará en reposo pronto"

        card_path = ass_rounded_rect(440, 443, 1480, 637, 28)
        pill_path = ass_rounded_rect(1262, 471, 1436, 543, 36)
        bar_x1, bar_x2, bar_y1, bar_y2 = 486, 1436, 567, 575
        bar_track = ass_rounded_rect(bar_x1, bar_y1, bar_x2, bar_y2, 4)
        fill_w = max(8, int(round((bar_x2 - bar_x1) * ratio)))
        bar_fill = ass_rounded_rect(bar_x1, bar_y1, bar_x1 + fill_w, bar_y2, 4)

        lines = [
            f"{{\\an7\\pos(0,0)\\bord2\\shad0\\1c&H141A1E&\\1a&H16&\\3c{border_bgr}\\3a{border_alpha}\\p1}}{card_path}{{\\p0}}",
            f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c{accent_bgr}\\1a&H0A&\\p1}}{pill_path}{{\\p0}}",
            f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&HF7FBFC&\\1a&HD8&\\p1}}{bar_track}{{\\p0}}",
            f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c{accent_bgr}\\1a&H0C&\\p1}}{bar_fill}{{\\p0}}",
            "{\\an4\\pos(486,491)\\fnDejaVu Sans\\fs34\\b1\\bord0\\shad0\\1c&HF7FBFC&}¿Sigues ahí?",
            f"{{\\an4\\pos(486,533)\\fnDejaVu Sans\\fs21\\b0\\bord0\\shad0\\1c&HB8C2CC&}}{sub_line}",
            f"{{\\an5\\pos(1349,507)\\fnDejaVu Sans\\fs34\\b1\\bord0\\shad0\\1c{pill_text_bgr}}}{t_str}",
            "{\\an4\\pos(486,603)\\fnDejaVu Sans\\fs19\\b0\\bord0\\shad0\\1c&H9AB0C4&}Toca en cualquier parte de tu móvil para seguir viendo",
        ]
        self._send_osd_overlay(
            {
                "name": "osd-overlay",
                "id": 1,
                "format": "ass-events",
                "data": "\n".join(lines),
                "res_x": 1920,
                "res_y": 1080,
            }
        )
