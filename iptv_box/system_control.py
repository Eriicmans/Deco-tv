"""Operaciones de sistema operativo Linux: volumen (pactl), ayuda remota (agy) y energía."""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from typing import Any, Dict, Optional

try:
    from config import AGY_BIN, log
except ImportError:
    from .config import AGY_BIN, log


def get_volume() -> Dict[str, Any]:
    """Consulta el volumen y estado de silencio del sink por defecto vía pactl."""
    vol = 75
    muted = False
    try:
        out = subprocess.check_output(
            ["pactl", "get-sink-volume", "@DEFAULT_SINK@"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        m = re.search(r"(\d+)%", out)
        if m:
            vol = max(0, min(100, int(m.group(1))))
        mout = subprocess.check_output(
            ["pactl", "get-sink-mute", "@DEFAULT_SINK@"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        muted = "yes" in mout.lower() or "sí" in mout.lower()
    except Exception:
        pass
    return {"volume": vol, "muted": muted}


def set_volume(
    level: Optional[int] = None,
    delta: Optional[int] = None,
    mute: Optional[bool] = None,
) -> Dict[str, Any]:
    """Ajusta el volumen o silencio del sistema y devuelve el estado resultante."""
    try:
        if mute is not None:
            subprocess.run(
                ["pactl", "set-sink-mute", "@DEFAULT_SINK@", "1" if mute else "0"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
        elif level is not None:
            val = max(0, min(100, int(level)))
            subprocess.run(
                ["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
            subprocess.run(
                ["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{val}%"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
        elif delta is not None:
            cur = get_volume()["volume"]
            val = max(0, min(100, cur + int(delta)))
            subprocess.run(
                ["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
            subprocess.run(
                ["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{val}%"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
    except Exception as exc:
        log.warning("Error ajustando volumen: %s", exc)
    return get_volume()


def is_help_daemon_active() -> bool:
    """Comprueba si el servicio antigravity-cli-daemon está activo."""
    try:
        res = subprocess.run(
            ["systemctl", "--user", "is-active", "antigravity-cli-daemon.service"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        return res.returncode == 0 and res.stdout.strip() == "active"
    except Exception:
        return False


def start_remote_help() -> Dict[str, Any]:
    if not AGY_BIN.exists():
        return {"ok": False, "error": "No se encontró Antigravity CLI (agy)"}
    try:
        proc = subprocess.run(
            [str(AGY_BIN), "remote-control", "start", "--name", "deco-tv", "--session"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        active = is_help_daemon_active()
        if proc.returncode == 0 or active:
            log.info("Asistencia remota Antigravity (deco-tv) activada desde el móvil.")
            return {
                "ok": True,
                "active": True,
                "instance": "deco-tv",
                "message": "Asistencia remota activada (deco-tv)",
            }
        err = (proc.stderr or proc.stdout or "").strip()
        return {"ok": False, "error": err or "No se pudo iniciar remote-control"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def stop_remote_help() -> Dict[str, Any]:
    if not AGY_BIN.exists():
        return {"ok": False, "error": "No se encontró Antigravity CLI (agy)"}
    try:
        proc = subprocess.run(
            [str(AGY_BIN), "remote-control", "stop"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        active = is_help_daemon_active()
        if proc.returncode == 0 or not active:
            log.info("Asistencia remota Antigravity desactivada desde el móvil.")
            return {
                "ok": True,
                "active": False,
                "message": "Asistencia remota desactivada",
            }
        err = (proc.stderr or proc.stdout or "").strip()
        return {"ok": False, "error": err or "No se pudo detener remote-control"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def schedule_poweroff() -> None:
    """Programa el apagado del equipo en segundo plano tras responder al cliente HTTP."""
    def _do_poweroff() -> None:
        time.sleep(0.6)
        env = os.environ.copy()
        env.setdefault("DISPLAY", ":0.0")
        try:
            res = subprocess.run(
                ["xfce4-session-logout", "--halt", "--fast"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            if res.returncode == 0:
                return
        except Exception:
            pass
        try:
            subprocess.run(
                [
                    "dbus-send",
                    "--system",
                    "--print-reply",
                    "--dest=org.freedesktop.login1",
                    "/org/freedesktop/login1",
                    "org.freedesktop.login1.Manager.PowerOff",
                    "boolean:true",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except Exception as exc:
            log.error("Error apagando el equipo: %s", exc)

    threading.Thread(target=_do_poweroff, daemon=True).start()


def schedule_suspend() -> None:
    """Programa la suspensión del equipo en segundo plano tras responder al cliente HTTP."""
    def _do_suspend() -> None:
        time.sleep(0.6)
        env = os.environ.copy()
        env.setdefault("DISPLAY", ":0.0")
        commands = [
            ["systemctl", "suspend"],
            ["xfce4-session-logout", "--suspend"],
            [
                "dbus-send",
                "--system",
                "--print-reply",
                "--dest=org.freedesktop.login1",
                "/org/freedesktop/login1",
                "org.freedesktop.login1.Manager.Suspend",
                "boolean:true",
            ],
        ]
        for cmd in commands:
            try:
                res = subprocess.run(
                    cmd,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
                if res.returncode == 0:
                    return
            except Exception:
                continue
        log.error("No se pudo suspender el equipo con ninguno de los métodos configurados.")

    threading.Thread(target=_do_suspend, daemon=True).start()
