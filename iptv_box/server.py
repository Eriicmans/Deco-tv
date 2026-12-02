#!/usr/bin/env python3
"""Backend ligero para decodificador IPTV propio (mpv IPC + mando web móvil + pantalla TV)."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

import qrcode
import qrcode.image.svg

from agenda import AgendaCache
from scores import LiveScoresCache, _teams_match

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
# 29 minutos (1740s) de espera post-partido + 1 minuto (60s) de aviso en pantalla y móvil.
AUTO_SUSPEND_GRACE_SECONDS = int(os.environ.get("IPTV_POST_MATCH_GRACE_SECS", "1620"))
AUTO_SUSPEND_WARNING_SECONDS = int(os.environ.get("IPTV_POST_MATCH_WARN_SECS", "180"))
AUTO_SUSPEND_SCORE_POLL_INTERVAL = 20.0

EXTINF_ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
BASE_NAME_STRIP_RE = re.compile(
    r"\s*(?:\(?\s*opci[oó]n\s*\d+\s*\)?|\b(?:1080p|720p|4k|uhd|fhd|hd|sd)\b|\*+|\s*-\s*\d+)\s*$",
    re.IGNORECASE,
)

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("iptv_box")


def get_local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


def normalize_base_name(name: str) -> str:
    prev = name.strip()
    for _ in range(4):
        cleaned = BASE_NAME_STRIP_RE.sub("", prev).strip(" -–|")
        if cleaned == prev or not cleaned:
            break
        prev = cleaned
    return prev.lower()


def extract_ace_id(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)
    if "id" in qs and qs["id"]:
        return qs["id"][0].strip().lower()
    return url.strip()


def parse_m3u(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    channels: List[Dict[str, Any]] = []
    attrs: Dict[str, str] = {}
    name = ""
    idx = 0
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            meta, _, title = line.partition(",")
            attrs = {k.lower(): v for k, v in EXTINF_ATTR_RE.findall(meta)}
            name = title.strip() or "Canal"
            continue
        if line.startswith("#"):
            continue
        ace_id = extract_ace_id(line)
        channels.append(
            {
                "index": idx,
                "id": ace_id,
                "name": name or f"Canal {idx + 1}",
                "base_key": normalize_base_name(name or f"Canal {idx + 1}"),
                "group": attrs.get("group-title", "Otros") or "Otros",
                "logo": attrs.get("tvg-logo", ""),
                "tvg_id": attrs.get("tvg-id", ""),
                "url": line,
            }
        )
        idx += 1
        attrs = {}
        name = ""
    return channels


class SystemMetricsCollector:
    """Recolector ligero de métricas de hardware leyendo solo /proc y /sys (sin escribir en HDD)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._prev_ts: float = 0.0
        self._prev_cpu: Optional[tuple[int, int]] = None
        self._prev_net: Optional[tuple[int, int]] = None
        self._prev_disk: Optional[tuple[int, int, int]] = None

    @staticmethod
    def _read_text(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""

    @staticmethod
    def _read_cpu_ticks() -> Optional[tuple[int, int]]:
        try:
            first = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0]
            parts = [int(x) for x in first.split()[1:]]
            idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
            total = sum(parts)
            return total - idle, total
        except Exception:
            return None

    @staticmethod
    def _read_cpu_freq_mhz() -> Optional[int]:
        p = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
        if p.exists():
            try:
                return int(round(int(p.read_text().strip()) / 1000.0))
            except Exception:
                pass
        try:
            for line in Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace").splitlines():
                if line.lower().startswith("cpu mhz"):
                    return int(round(float(line.split(":", 1)[1].strip())))
        except Exception:
            pass
        return None

    @staticmethod
    def _read_mem() -> Dict[str, Any]:
        info: Dict[str, int] = {}
        try:
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                parts = v.strip().split()
                if parts and parts[0].isdigit():
                    info[k] = int(parts[0])  # KiB
        except Exception:
            pass
        total_kb = info.get("MemTotal", 0)
        avail_kb = info.get("MemAvailable", info.get("MemFree", 0))
        used_kb = max(0, total_kb - avail_kb)
        pct = round((used_kb / total_kb) * 100.0, 1) if total_kb > 0 else 0.0
        swap_total_kb = info.get("SwapTotal", 0)
        swap_used_kb = max(0, swap_total_kb - info.get("SwapFree", 0))
        return {
            "percent": pct,
            "used_gb": round(used_kb / (1024 * 1024), 2),
            "total_gb": round(total_kb / (1024 * 1024), 2),
            "swap_used_gb": round(swap_used_kb / (1024 * 1024), 2),
            "swap_total_gb": round(swap_total_kb / (1024 * 1024), 2),
        }

    @staticmethod
    def _read_gpu() -> Optional[Dict[str, Any]]:
        drm = Path("/sys/class/drm")
        if not drm.exists():
            return None
        for card in sorted(drm.glob("card[0-9]*")):
            if "-" in card.name:
                continue
            cur_p = card / "gt_cur_freq_mhz"
            max_p = card / "gt_max_freq_mhz"
            rp0_p = card / "gt_RP0_freq_mhz"
            if cur_p.exists():
                try:
                    cur = int(cur_p.read_text().strip())
                    mx_raw = max_p.read_text().strip() if max_p.exists() else (rp0_p.read_text().strip() if rp0_p.exists() else "0")
                    mx = int(mx_raw) if mx_raw.isdigit() else 0
                    pct = round(min(100.0, (cur / mx) * 100.0), 1) if mx > 0 else 0.0
                    return {"name": "Intel iGPU", "freq_mhz": cur, "max_mhz": mx, "percent": pct}
                except Exception:
                    continue
        return None

    @staticmethod
    def _read_disk_io() -> tuple[str, Optional[tuple[int, int, int]]]:
        try:
            for line in Path("/proc/diskstats").read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) < 14:
                    continue
                name = parts[2]
                if re.fullmatch(r"(sd[a-z]|nvme\d+n\d+|vd[a-z]|mmcblk\d+)", name):
                    sectors_read = int(parts[5])
                    sectors_written = int(parts[9])
                    io_ms = int(parts[12])
                    return name, (sectors_read, sectors_written, io_ms)
        except Exception:
            pass
        return "sda", None

    @staticmethod
    def _read_net() -> tuple[str, tuple[int, int]]:
        rx_total = 0
        tx_total = 0
        primary_label = "Red"
        best_bytes = -1
        try:
            lines = Path("/proc/net/dev").read_text(encoding="utf-8").splitlines()[2:]
            for line in lines:
                if ":" not in line:
                    continue
                iface, rest = line.split(":", 1)
                iface = iface.strip()
                if iface == "lo" or iface.startswith(("docker", "veth", "br-", "virbr", "tailscale", "tun")):
                    continue
                cols = rest.split()
                if len(cols) < 10:
                    continue
                rx = int(cols[0])
                tx = int(cols[8])
                rx_total += rx
                tx_total += tx
                if rx + tx > best_bytes:
                    best_bytes = rx + tx
                    if iface.startswith(("wl", "wlan")):
                        primary_label = f"Wi-Fi ({iface})"
                    elif iface.startswith(("en", "eth")):
                        primary_label = f"Ethernet ({iface})"
                    else:
                        primary_label = iface
        except Exception:
            pass
        return primary_label, (rx_total, tx_total)

    @classmethod
    def _friendly_sensor_name(cls, driver: str, label: str, idx: int) -> str:
        d = driver.lower()
        lbl = label.strip()
        if lbl:
            low = lbl.lower()
            if low.startswith("package id"):
                return "CPU Package"
            if low.startswith("core "):
                return f"Núcleo {lbl.split()[-1]}"
            if low in ("composite", "sensor 1"):
                return f"{driver} {lbl}"
            return lbl
        if "coretemp" in d or "k10temp" in d or "zenpower" in d:
            return "CPU" if idx == 1 else f"CPU #{idx}"
        if "acpitz" in d:
            return "Placa / ACPI" if idx == 1 else f"Placa #{idx}"
        if "iwlwifi" in d or "ath" in d or "rtw" in d:
            return "Wi-Fi"
        if "drivetemp" in d:
            return "Disco HDD"
        if "pch" in d:
            return "Chipset"
        if "bat" in d:
            return "Batería"
        return driver or f"Sensor {idx}"

    @classmethod
    def _read_temperatures_and_fans(cls) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], Optional[float]]:
        temps: List[Dict[str, Any]] = []
        fans: List[Dict[str, Any]] = []
        cpu_temp: Optional[float] = None
        seen_keys: set[str] = set()

        hwmon_root = Path("/sys/class/hwmon")
        if hwmon_root.exists():
            for hw in sorted(hwmon_root.glob("hwmon*")):
                driver = cls._read_text(hw / "name")
                for idx, inp in enumerate(sorted(hw.glob("temp*_input")), start=1):
                    raw = cls._read_text(inp)
                    if not raw:
                        continue
                    try:
                        val = round(int(raw) / 1000.0, 1)
                    except ValueError:
                        continue
                    if not (-10.0 < val < 130.0):
                        continue
                    prefix = inp.name.replace("_input", "")
                    label = cls._read_text(hw / f"{prefix}_label")
                    friendly = cls._friendly_sensor_name(driver, label, idx)
                    key = f"{friendly}:{driver}"
                    if key in seen_keys:
                        friendly = f"{friendly} ({idx})"
                    seen_keys.add(key)
                    is_cpu = any(k in driver.lower() for k in ("coretemp", "k10temp", "zenpower")) or "cpu" in friendly.lower()
                    temps.append({"label": friendly, "temp_c": val, "driver": driver, "is_cpu": is_cpu})
                    if is_cpu:
                        if cpu_temp is None or "package" in friendly.lower():
                            cpu_temp = val

                for idx, finp in enumerate(sorted(hw.glob("fan*_input")), start=1):
                    raw = cls._read_text(finp)
                    if raw.isdigit():
                        rpm = int(raw)
                        prefix = finp.name.replace("_input", "")
                        flabel = cls._read_text(hw / f"{prefix}_label") or (f"Ventilador {idx}" if idx > 1 else "Ventilador")
                        fans.append({"label": flabel, "rpm": rpm})

        if not temps:
            tz_root = Path("/sys/class/thermal")
            if tz_root.exists():
                for idx, tz in enumerate(sorted(tz_root.glob("thermal_zone*")), start=1):
                    raw = cls._read_text(tz / "temp")
                    if not raw:
                        continue
                    try:
                        val = round(int(raw) / 1000.0, 1)
                    except ValueError:
                        continue
                    if not (-10.0 < val < 130.0):
                        continue
                    ztype = cls._read_text(tz / "type") or f"Zona {idx}"
                    friendly = cls._friendly_sensor_name(ztype, "", idx)
                    is_cpu = "pkg" in ztype.lower() or "cpu" in ztype.lower()
                    temps.append({"label": friendly, "temp_c": val, "driver": ztype, "is_cpu": is_cpu})
                    if is_cpu and cpu_temp is None:
                        cpu_temp = val

        if cpu_temp is None and temps:
            cpu_temp = temps[0]["temp_c"]
        return temps, fans, cpu_temp

    @staticmethod
    def _format_uptime(seconds: int) -> str:
        days, rem = divmod(seconds, 86400)
        hours, rem = divmod(rem, 3600)
        mins = rem // 60
        if days > 0:
            return f"{days}d {hours}h {mins}m"
        if hours > 0:
            return f"{hours}h {mins}m"
        return f"{mins}m"

    def collect(self) -> Dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            # Si es la primera lectura o ha pasado mucho tiempo, tomar una muestra corta (150ms)
            if self._prev_cpu is None or (now - self._prev_ts) > 30.0:
                self._prev_cpu = self._read_cpu_ticks()
                _, self._prev_net = self._read_net()
                _, self._prev_disk = self._read_disk_io()
                self._prev_ts = now
                time.sleep(0.15)
                now = time.monotonic()

            dt = max(0.05, now - self._prev_ts)

            # CPU %
            cur_cpu = self._read_cpu_ticks()
            cpu_pct = 0.0
            if cur_cpu and self._prev_cpu:
                d_busy = cur_cpu[0] - self._prev_cpu[0]
                d_total = cur_cpu[1] - self._prev_cpu[1]
                if d_total > 0:
                    cpu_pct = round(max(0.0, min(100.0, (d_busy / d_total) * 100.0)), 1)
            self._prev_cpu = cur_cpu

            # Network KB/s
            net_iface, cur_net = self._read_net()
            rx_kbps = 0.0
            tx_kbps = 0.0
            if self._prev_net:
                rx_kbps = round(max(0.0, (cur_net[0] - self._prev_net[0]) / 1024.0 / dt), 1)
                tx_kbps = round(max(0.0, (cur_net[1] - self._prev_net[1]) / 1024.0 / dt), 1)
            self._prev_net = cur_net

            # Disk I/O & capacity
            disk_name, cur_disk = self._read_disk_io()
            read_kbps = 0.0
            write_kbps = 0.0
            disk_busy = 0.0
            if cur_disk and self._prev_disk:
                read_kbps = round(max(0.0, ((cur_disk[0] - self._prev_disk[0]) * 512.0) / 1024.0 / dt), 1)
                write_kbps = round(max(0.0, ((cur_disk[1] - self._prev_disk[1]) * 512.0) / 1024.0 / dt), 1)
                disk_busy = round(max(0.0, min(100.0, ((cur_disk[2] - self._prev_disk[2]) / (dt * 1000.0)) * 100.0)), 1)
            self._prev_disk = cur_disk
            self._prev_ts = now

        # Disk space (VFS cached)
        try:
            st = os.statvfs("/")
            disk_total_gb = round((st.f_blocks * st.f_frsize) / (1024 ** 3), 1)
            disk_avail_gb = round((st.f_bavail * st.f_frsize) / (1024 ** 3), 1)
            disk_used_gb = round(max(0.0, disk_total_gb - disk_avail_gb), 1)
            disk_pct = round((disk_used_gb / disk_total_gb) * 100.0, 1) if disk_total_gb > 0 else 0.0
        except OSError:
            disk_total_gb = disk_used_gb = disk_pct = 0.0

        try:
            load_1m, load_5m, _ = os.getloadavg()
        except OSError:
            load_1m = load_5m = 0.0

        uptime_sec = 0
        try:
            uptime_sec = int(float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0]))
        except Exception:
            pass

        temps, fans, cpu_temp = self._read_temperatures_and_fans()
        max_temp = max((t["temp_c"] for t in temps), default=None)
        if max_temp is None:
            thermal_status = "unknown"
        elif max_temp >= 80.0:
            thermal_status = "hot"
        elif max_temp >= 65.0:
            thermal_status = "warm"
        else:
            thermal_status = "cool"

        return {
            "cpu": {
                "percent": cpu_pct,
                "cores": os.cpu_count() or 1,
                "freq_mhz": self._read_cpu_freq_mhz(),
                "load_1m": round(load_1m, 2),
                "load_5m": round(load_5m, 2),
                "temp_c": cpu_temp,
            },
            "ram": self._read_mem(),
            "gpu": self._read_gpu(),
            "disk": {
                "device": disk_name,
                "percent": disk_pct,
                "used_gb": disk_used_gb,
                "total_gb": disk_total_gb,
                "busy_percent": disk_busy,
                "read_kbps": read_kbps,
                "write_kbps": write_kbps,
            },
            "network": {
                "interface": net_iface,
                "rx_kbps": rx_kbps,
                "tx_kbps": tx_kbps,
            },
            "temperatures": temps,
            "fans": fans,
            "max_temp_c": max_temp,
            "thermal_status": thermal_status,
            "uptime_seconds": uptime_sec,
            "uptime_human": self._format_uptime(uptime_sec),
        }


class IPTVController:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.metrics = SystemMetricsCollector()
        self.channels: List[Dict[str, Any]] = []
        self.m3u_mtime: float = 0.0
        self.favorites: List[str] = []
        self.load_favorites()
        self.reload_channels_if_needed(force=True)

        self.mpv_proc: Optional[subprocess.Popen] = None
        self.current_channel: Optional[Dict[str, Any]] = None
        self.current_event: Optional[Dict[str, Any]] = None
        self.state: str = "idle"  # idle | connecting | playing | paused | error
        self.status_message: str = ""
        self.error_until: float = 0.0
        self.play_started_at: float = 0.0
        self.playback_time: float = 0.0
        self.audio_track_info: str = ""
        self.play_seq: int = 0
        self.ace_cmd_url: str = ""

        self.acestream_ok: bool = False
        self.acestream_version: str = ""
        self.last_ace_check: float = 0.0
        self.refreshing: bool = False
        self.help_active: bool = False
        self.last_help_check: float = 0.0
        self.last_auto_refresh_check: float = 0.0
        self.last_auto_refresh_try: float = 0.0
        self.agenda = AgendaCache()
        self.scores = LiveScoresCache()

        self.auto_suspend_phase: str = "off"  # off | grace | warning
        self.auto_suspend_warn_at: float = 0.0
        self.auto_suspend_deadline: float = 0.0
        self.auto_suspend_reason: str = ""
        self.auto_suspend_test_mode: bool = False
        self.auto_suspend_cancelled_seq: int = -1
        self.auto_suspend_cancelled_uid: str = ""
        self.last_post_match_check: float = 0.0
        self.last_suspend_osd_sec: int = -1
        self._osd_sock: Optional[socket.socket] = None

        self.monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self.monitor_thread.start()

    # ---------- Canales y favoritos ----------
    def load_favorites(self) -> None:
        try:
            if FAVORITES_PATH.exists():
                data = json.loads(FAVORITES_PATH.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    self.favorites = [str(x) for x in data]
        except Exception as exc:
            log.warning("Error leyendo favoritos: %s", exc)

    def save_favorites(self) -> None:
        try:
            FAVORITES_PATH.write_text(
                json.dumps(self.favorites, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            log.warning("Error guardando favoritos: %s", exc)

    def toggle_favorite(self, channel_id: str) -> bool:
        with self.lock:
            if channel_id in self.favorites:
                self.favorites.remove(channel_id)
                is_fav = False
            else:
                self.favorites.append(channel_id)
                is_fav = True
            self.save_favorites()
            return is_fav

    def reload_channels_if_needed(self, force: bool = False) -> None:
        try:
            mtime = M3U_PATH.stat().st_mtime if M3U_PATH.exists() else 0.0
        except OSError:
            mtime = 0.0
        with self.lock:
            if force or mtime != self.m3u_mtime:
                self.channels = parse_m3u(M3U_PATH)
                self.m3u_mtime = mtime
                log.info("Cargados %d canales desde %s", len(self.channels), M3U_PATH)

    def get_groups(self) -> List[str]:
        seen = []
        seen_set = set()
        for ch in self.channels:
            g = ch["group"]
            if g not in seen_set:
                seen_set.add(g)
                seen.append(g)
        return seen

    def find_channel(self, channel_id: Optional[str] = None, index: Optional[int] = None) -> Optional[Dict[str, Any]]:
        self.reload_channels_if_needed()
        with self.lock:
            if channel_id:
                for ch in self.channels:
                    if ch["id"] == channel_id:
                        return ch
            if index is not None and 0 <= index < len(self.channels):
                return self.channels[index]
        return None

    def get_siblings(self, ch: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if not ch:
            return []
        key = ch.get("base_key", "")
        if not key:
            return []
        siblings = [c for c in self.channels if c.get("base_key") == key]
        return siblings if len(siblings) > 1 else []

    # ---------- Control de volumen PipeWire / PulseAudio ----------
    def get_volume(self) -> Dict[str, Any]:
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
        self,
        level: Optional[int] = None,
        delta: Optional[int] = None,
        mute: Optional[bool] = None,
    ) -> Dict[str, Any]:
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
                cur = self.get_volume()["volume"]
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

        info = self.get_volume()
        if self.state in ("playing", "paused"):
            txt = "Silencio" if info["muted"] else f"Volumen: {info['volume']}%"
            self.mpv_command(["show-text", txt, "2000"])
        return info

    # ---------- Control mpv por IPC ----------
    def mpv_command(self, cmd: Any, timeout: float = 0.8) -> Optional[Dict[str, Any]]:
        if not MPV_SOCK.exists():
            return None
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(timeout)
                sock.connect(str(MPV_SOCK))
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

    def _kill_mpv_locked(self) -> None:
        self._close_osd_sock_locked()
        proc = self.mpv_proc
        self.mpv_proc = None
        if proc is not None and proc.poll() is None:
            try:
                self.mpv_command(["quit"], timeout=0.4)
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
        try:
            if MPV_SOCK.exists():
                MPV_SOCK.unlink()
        except OSError:
            pass

    def _stop_ace_session_locked(self) -> None:
        cmd_url = self.ace_cmd_url
        self.ace_cmd_url = ""
        if cmd_url:
            threading.Thread(
                target=lambda u=cmd_url: self._silent_get(f"{u}?method=stop"),
                daemon=True,
            ).start()

    @staticmethod
    def _silent_get(url: str) -> None:
        try:
            urllib.request.urlopen(url, timeout=2).read()
        except Exception:
            pass

    def _spawn_mpv_locked(self, ch: Dict[str, Any], stream_url: str) -> None:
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
            f"--force-media-title={self.current_event['title'] + ' · ' + ch['name'] if self.current_event and self.current_event.get('title') else ch['name']}",
            f"--input-ipc-server={MPV_SOCK}",
            stream_url,
        ]
        self.mpv_proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def _ace_prebuffer_worker(self, seq: int, ch: Dict[str, Any]) -> None:
        ace_json_url = f"http://127.0.0.1:6878/ace/getstream?id={urllib.parse.quote(ch['id'])}&format=json"
        try:
            with urllib.request.urlopen(ace_json_url, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception:
            with self.lock:
                if self.play_seq != seq:
                    return
                self.status_message = "Abriendo stream directo..."
                try:
                    self._spawn_mpv_locked(ch, ch["url"])
                except Exception as exc:
                    self.state = "error"
                    self.status_message = f"No se pudo abrir mpv: {exc}"
                    self.error_until = time.time() + 10
            return

        res = data.get("response") or {}
        playback_url = res.get("playback_url")
        stat_url = res.get("stat_url")
        cmd_url = res.get("command_url", "")
        if not playback_url or not stat_url:
            err = data.get("error") or "Ace Stream no devolvió URL de reproducción"
            with self.lock:
                if self.play_seq == seq:
                    self.state = "error"
                    self.status_message = f"{err}. Prueba otra opción."
                    self.error_until = time.time() + 12
            return

        with self.lock:
            if self.play_seq != seq:
                if cmd_url:
                    self._silent_get(f"{cmd_url}?method=stop")
                return
            self.ace_cmd_url = cmd_url

        stalled_zero_secs = 0
        has_progressed = False
        while True:
            with self.lock:
                if self.play_seq != seq:
                    return
            try:
                with urllib.request.urlopen(stat_url, timeout=4) as sresp:
                    st_data = json.loads(sresp.read().decode("utf-8", errors="replace")).get("response") or {}
            except Exception:
                time.sleep(1)
                continue

            status = str(st_data.get("status", ""))
            progress = int(st_data.get("progress") or 0)
            peers = int(st_data.get("peers") or 0)
            speed_down = int(st_data.get("speed_down") or 0)

            if progress > 0 or speed_down > 0 or peers > 0:
                has_progressed = True

            with self.lock:
                if self.play_seq != seq:
                    return
                if peers == 0 and speed_down == 0 and progress == 0:
                    self.status_message = "Buscando señal... espera unos segundos"
                else:
                    self.status_message = f"Cargando canal: {progress}% ({peers} fuentes · {speed_down} KB/s)"

            if status == "dl" or progress >= 100:
                with self.lock:
                    if self.play_seq != seq:
                        return
                    self.status_message = "¡Señal lista! Abriendo vídeo..."
                    try:
                        self._spawn_mpv_locked(ch, playback_url)
                    except Exception as exc:
                        self.state = "error"
                        self.status_message = f"No se pudo abrir el reproductor: {exc}"
                        self.error_until = time.time() + 10
                return

            # Si el canal ya ha empezado a cargar o tiene fuentes/descarga, esperar sin límite
            # hasta que complete el prebuffer (el usuario siempre puede pulsar Stop o cambiar de opción).
            if not has_progressed and progress == 0 and speed_down == 0 and peers == 0:
                stalled_zero_secs += 1
                if stalled_zero_secs >= 20:
                    with self.lock:
                        if self.play_seq == seq:
                            self._stop_ace_session_locked()
                            self.state = "error"
                            self.status_message = "Este enlace no responde (0%). Prueba otra opción."
                            self.error_until = time.time() + 12
                    return
            else:
                stalled_zero_secs = 0

            time.sleep(1)

    def play(
        self,
        channel_id: Optional[str] = None,
        index: Optional[int] = None,
        event: Optional[Dict[str, Any]] = None,
        preserve_event: bool = False,
    ) -> Dict[str, Any]:
        ch = self.find_channel(channel_id=channel_id, index=index)
        if not ch:
            return {"ok": False, "error": "Canal no encontrado"}

        clean_event: Optional[Dict[str, Any]] = None
        if isinstance(event, dict) and str(event.get("title") or "").strip():
            clean_event = {
                "uid": str(event.get("uid", "")).strip()[:120],
                "title": str(event.get("title", "")).strip()[:140],
                "competition": str(event.get("competition", "")).strip()[:90],
                "sport": str(event.get("sport", "")).strip()[:40],
                "home": str(event.get("home", "")).strip()[:70],
                "away": str(event.get("away", "")).strip()[:70],
                "home_logo": str(event.get("home_logo", "")).strip()[:300],
                "away_logo": str(event.get("away_logo", "")).strip()[:300],
            }

        with self.lock:
            self.play_seq += 1
            seq = self.play_seq
            self._kill_mpv_locked()
            self._stop_ace_session_locked()
            same_group = (
                preserve_event
                and self.current_channel is not None
                and self.current_channel.get("base_key") == ch.get("base_key")
            )
            if clean_event is not None:
                self.current_event = clean_event
            elif not same_group:
                self.current_event = None
            if not same_group:
                self._reset_auto_suspend_locked()
            self.current_channel = ch
            self.state = "connecting"
            if self.current_event:
                self.status_message = f"Cargando {self.current_event['title']}..."
            else:
                self.status_message = "Conectando con Ace Stream..."
            self.error_until = 0.0
            self.play_started_at = time.time()
            self.playback_time = 0.0
            self.audio_track_info = ""

            log.info("Iniciando canal: %s (%s)", ch["name"], ch["id"])
            threading.Thread(target=self._ace_prebuffer_worker, args=(seq, ch), daemon=True).start()

        return {"ok": True, "channel": ch, "event": self.current_event}

    def stop(self) -> Dict[str, Any]:
        with self.lock:
            self.play_seq += 1
            self._kill_mpv_locked()
            self._stop_ace_session_locked()
            self._reset_auto_suspend_locked()
            self.current_channel = None
            self.current_event = None
            self.state = "idle"
            self.status_message = ""
            self.error_until = 0.0
            self.playback_time = 0.0
            self.audio_track_info = ""
        return {"ok": True}

    def toggle_pause(self) -> Dict[str, Any]:
        with self.lock:
            if self.state not in ("playing", "paused"):
                return {"ok": False, "error": "No hay reproducción activa"}
            res = self.mpv_command(["cycle", "pause"])
            if res and res.get("error") == "success":
                paused = self.mpv_command(["get_property", "pause"])
                is_paused = bool(paused and paused.get("data"))
                self.state = "paused" if is_paused else "playing"
                self.mpv_command(["show-text", "Pausado" if is_paused else "En directo", "2000"])
                return {"ok": True, "paused": is_paused}
        return {"ok": False}

    @staticmethod
    def _format_audio_tracks(raw_tracks: Any) -> List[Dict[str, Any]]:
        lang_names = {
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
            lang_label = lang_names.get(lang_code, lang_code.upper() if lang_code else "")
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

    def get_audio_tracks(self) -> Dict[str, Any]:
        with self.lock:
            if self.state not in ("playing", "paused"):
                return {"ok": True, "playing": False, "tracks": [], "current_aid": None}
            res = self.mpv_command(["get_property", "track-list"], timeout=0.8)
            tracks = self._format_audio_tracks(res.get("data") if res and res.get("error") == "success" else [])
            current_aid = next((t["id"] for t in tracks if t["selected"]), None)
            if current_aid is None:
                aid_res = self.mpv_command(["get_property", "aid"], timeout=0.4)
                if aid_res and aid_res.get("error") == "success":
                    current_aid = aid_res.get("data")
                    for t in tracks:
                        t["selected"] = t["id"] == current_aid
            return {"ok": True, "playing": True, "tracks": tracks, "current_aid": current_aid}

    def set_audio_track(self, track_id: Any) -> Dict[str, Any]:
        with self.lock:
            if self.state not in ("playing", "paused"):
                return {"ok": False, "error": "No hay reproducción activa"}
            try:
                tid = int(track_id)
            except (TypeError, ValueError):
                return {"ok": False, "error": "Pista de audio inválida"}

            res = self.mpv_command(["set_property", "aid", tid], timeout=0.8)
            if not res or res.get("error") != "success":
                return {"ok": False, "error": "No se pudo cambiar la pista de audio"}

            tl = self.mpv_command(["get_property", "track-list"], timeout=0.8)
            tracks = self._format_audio_tracks(tl.get("data") if tl and tl.get("error") == "success" else [])
            chosen = next((t for t in tracks if t["id"] == tid), None)
            label = chosen["label"] if chosen else f"Pista {tid}"
            self.audio_track_info = label
            self.mpv_command(["show-text", f"Audio: {label}", "2500"])
            return {"ok": True, "aid": tid, "audio": label, "tracks": tracks}

    def cycle_audio(self) -> Dict[str, Any]:
        with self.lock:
            if self.state not in ("playing", "paused"):
                return {"ok": False}
            self.mpv_command(["cycle", "audio"])
            aid = self.mpv_command(["get_property", "aid"])
            label = f"Pista de audio #{aid.get('data')}" if aid and aid.get("data") else "Audio cambiado"
            self.audio_track_info = label
            self.mpv_command(["show-text", label, "2500"])
            return {"ok": True, "audio": label}

    def zap(self, direction: int) -> Dict[str, Any]:
        self.reload_channels_if_needed()
        with self.lock:
            if not self.channels:
                return {"ok": False, "error": "Sin canales"}
            if self.current_channel is None:
                target_idx = 0
            else:
                target_idx = (self.current_channel["index"] + direction) % len(self.channels)
        return self.play(index=target_idx)

    def refresh_channels_remote(self) -> Dict[str, Any]:
        with self.lock:
            if self.refreshing:
                return {"ok": True, "message": "Actualización ya en curso"}
            self.refreshing = True
        try:
            proc = subprocess.run(
                [sys.executable, str(UPDATER_SCRIPT), "--no-reload"],
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.reload_channels_if_needed(force=True)
            if proc.returncode == 0:
                return {"ok": True, "count": len(self.channels)}
            return {"ok": False, "error": proc.stderr.strip() or "Error actualizando canales"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            with self.lock:
                self.refreshing = False

    def _check_acestream(self) -> None:
        now = time.time()
        if now - self.last_ace_check < 10:
            return
        self.last_ace_check = now
        try:
            with urllib.request.urlopen(ACESTREAM_API, timeout=2) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                res = data.get("result") or {}
                self.acestream_ok = bool(res.get("version"))
                self.acestream_version = str(res.get("version", ""))
        except Exception:
            self.acestream_ok = False
            self.acestream_version = ""

    def get_agenda(self, force: bool = False) -> Dict[str, Any]:
        self.reload_channels_if_needed()
        with self.lock:
            channels_copy = list(self.channels)
        return self.agenda.get(channels_copy, force=force)

    def get_live_scores(self, force: bool = False) -> Dict[str, Any]:
        ag = self.get_agenda(force=False)
        if not ag.get("ok"):
            return {"ok": True, "scores": {}, "updated_at": int(time.time())}
        days = ag.get("days") or []
        first_day_id = days[0]["id"] if days else ""
        today_events = [
            ev for ev in (ag.get("events") or [])
            if (not first_day_id) or ev.get("day_id") == first_day_id
        ]
        matched = self.scores.match_agenda_events(today_events, force=force)
        return {"ok": True, "scores": matched, "updated_at": int(time.time())}

    def _auto_refresh_if_stale(self) -> None:
        """Si canales.m3u supera 2h (ej. tras despertar de suspensión), refresca en segundo plano."""
        now = time.time()
        if now - self.last_auto_refresh_check < 60:
            return
        self.last_auto_refresh_check = now
        if self.refreshing or (now - self.last_auto_refresh_try) < 900:
            return
        try:
            mtime = M3U_PATH.stat().st_mtime if M3U_PATH.exists() else 0.0
        except OSError:
            mtime = 0.0
        if mtime == 0.0 or (now - mtime) >= 7200:
            self.last_auto_refresh_try = now
            log.info("Lista canales.m3u desactualizada (>2h); refrescando automáticamente...")
            threading.Thread(target=self.refresh_channels_remote, daemon=True).start()

    @staticmethod
    def _ass_escape(text: str) -> str:
        return (text or "").replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")

    @staticmethod
    def _ass_rounded_rect(x1: int, y1: int, x2: int, y2: int, r: int) -> str:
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

    def _close_osd_sock_locked(self) -> None:
        sock = self._osd_sock
        self._osd_sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    def _send_osd_overlay_locked(self, payload: Dict[str, Any]) -> bool:
        if not MPV_SOCK.exists():
            self._close_osd_sock_locked()
            return False
        raw = (json.dumps({"command": payload}) + "\n").encode("utf-8")
        for _ in range(2):
            try:
                if self._osd_sock is None:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.settimeout(0.5)
                    s.connect(str(MPV_SOCK))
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
                self._close_osd_sock_locked()
        return False

    def _clear_suspend_osd_locked(self) -> None:
        if self._osd_sock is not None:
            self._send_osd_overlay_locked({"name": "osd-overlay", "id": 1, "format": "none", "data": ""})
        self._close_osd_sock_locked()

    def _show_suspend_osd_locked(self, remaining: int, total: int, reason: str) -> None:
        if self.mpv_proc is None:
            return
        total = max(1, total)
        ratio = max(0.0, min(1.0, remaining / float(total)))
        critical = remaining <= 30

        # Paleta cálida amable estilo Apple TV / Smart TV (colores ASS en BGR: &HBBGGRR&)
        accent_bgr = "&H7171F8&" if critical else "&H8FC6F3&"      # coral suave / dorado cálido #f3c68f
        pill_text_bgr = "&HFFFFFF&" if critical else "&H12181C&"   # blanco / oscuro cálido #1c1812
        border_bgr = "&H808AF4&" if critical else "&HE8F8FF&"      # borde coral / crema cálido
        border_alpha = "&H70&" if critical else "&HBE&"

        mins, secs = divmod(remaining, 60)
        t_str = f"{mins}:{secs:02d}" if mins else f"{secs}s"
        reason_clean = self._ass_escape(reason[:58]) if reason else "El partido ha terminado"
        sub_line = f"{reason_clean} · El deco entrará en reposo pronto"

        # Tarjeta flotante redondeada en la parte inferior-central (1040x194 en 1920x1080)
        card_path = self._ass_rounded_rect(440, 822, 1480, 1016, 28)
        pill_path = self._ass_rounded_rect(1262, 850, 1436, 922, 36)
        bar_x1, bar_x2, bar_y1, bar_y2 = 486, 1436, 946, 954
        bar_track = self._ass_rounded_rect(bar_x1, bar_y1, bar_x2, bar_y2, 4)
        fill_w = max(8, int(round((bar_x2 - bar_x1) * ratio)))
        bar_fill = self._ass_rounded_rect(bar_x1, bar_y1, bar_x1 + fill_w, bar_y2, 4)

        lines = [
            # Tarjeta cálida translúcida con esquinas redondeadas (sin tapar el partido)
            f"{{\\an7\\pos(0,0)\\bord2\\shad0\\1c&H141A1E&\\1a&H16&\\3c{border_bgr}\\3a{border_alpha}\\p1}}{card_path}{{\\p0}}",
            # Cápsula redondeada del temporizador a la derecha
            f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c{accent_bgr}\\1a&H0A&\\p1}}{pill_path}{{\\p0}}",
            # Carril de barra de progreso fina
            f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&HF7FBFC&\\1a&HD8&\\p1}}{bar_track}{{\\p0}}",
            # Barra de progreso decreciente
            f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c{accent_bgr}\\1a&H0C&\\p1}}{bar_fill}{{\\p0}}",
            # Título cercano y amable
            "{\\an4\\pos(486,870)\\fnDejaVu Sans\\fs34\\b1\\bord0\\shad0\\1c&HF7FBFC&}¿Sigues ahí?",
            # Subtítulo suave
            f"{{\\an4\\pos(486,912)\\fnDejaVu Sans\\fs21\\b0\\bord0\\shad0\\1c&HB8C2CC&}}{sub_line}",
            # Tiempo dentro de la cápsula
            f"{{\\an5\\pos(1349,886)\\fnDejaVu Sans\\fs34\\b1\\bord0\\shad0\\1c{pill_text_bgr}}}{t_str}",
            # Pie amable
            "{\\an4\\pos(486,982)\\fnDejaVu Sans\\fs19\\b0\\bord0\\shad0\\1c&H9AB0C4&}Toca en cualquier parte de tu móvil para seguir viendo",
        ]
        self._send_osd_overlay_locked(
            {
                "name": "osd-overlay",
                "id": 1,
                "format": "ass-events",
                "data": "\n".join(lines),
                "res_x": 1920,
                "res_y": 1080,
            }
        )

    def _reset_auto_suspend_locked(self) -> None:
        was_warning = self.auto_suspend_phase == "warning"
        self.auto_suspend_phase = "off"
        self.auto_suspend_warn_at = 0.0
        self.auto_suspend_deadline = 0.0
        self.auto_suspend_reason = ""
        self.auto_suspend_test_mode = False
        self.last_suspend_osd_sec = -1
        if was_warning:
            self._clear_suspend_osd_locked()

    def cancel_auto_suspend(self) -> Dict[str, Any]:
        with self.lock:
            was_active = self.auto_suspend_phase != "off"
            self.auto_suspend_cancelled_seq = self.play_seq
            if self.current_event:
                self.auto_suspend_cancelled_uid = (
                    str(self.current_event.get("uid") or self.current_event.get("title") or "").strip()
                )
            self._reset_auto_suspend_locked()
            if was_active and self.mpv_proc is not None:
                self.mpv_command(["show-text", "Suspensión automática cancelada", "2800"], timeout=0.4)
        if was_active:
            log.info("Auto-suspensión post-partido cancelada desde el mando móvil.")
        return {"ok": True, "cancelled": True, "was_active": was_active}

    def trigger_auto_suspend_test(
        self,
        grace_seconds: Optional[int] = None,
        warning_seconds: Optional[int] = None,
    ) -> Dict[str, Any]:
        grace = AUTO_SUSPEND_GRACE_SECONDS if grace_seconds is None else max(0, min(3600, int(grace_seconds)))
        warn = AUTO_SUSPEND_WARNING_SECONDS if warning_seconds is None else max(5, min(600, int(warning_seconds)))
        now = time.time()
        with self.lock:
            self.auto_suspend_cancelled_seq = -1
            self.auto_suspend_cancelled_uid = ""
            self.auto_suspend_test_mode = True
            self.auto_suspend_warn_at = now + grace
            self.auto_suspend_deadline = self.auto_suspend_warn_at + warn
            self.auto_suspend_phase = "grace" if grace > 0 else "warning"
            if self.current_event and self.current_event.get("title"):
                self.auto_suspend_reason = str(self.current_event["title"])
            elif self.current_channel and self.current_channel.get("name"):
                self.auto_suspend_reason = f"Prueba · {self.current_channel['name']}"
            else:
                self.auto_suspend_reason = "Prueba de auto-suspensión"
            self.last_suspend_osd_sec = -1
            if self.mpv_proc is not None and grace > 0:
                self.mpv_command(
                    ["show-text", f"Prueba: aviso de suspensión en {grace}s", "3000"],
                    timeout=0.4,
                )
        log.info("Prueba de auto-suspensión iniciada (espera=%ds, aviso=%ds).", grace, warn)
        return {
            "ok": True,
            "grace_seconds": grace,
            "warning_seconds": warn,
            "phase": self.auto_suspend_phase,
        }

    def _is_current_match_finished(self, event: Dict[str, Any]) -> Optional[str]:
        """Comprueba si el partido asociado al canal actual figura como finalizado ('post') en ESPN."""
        try:
            scores_res = self.get_live_scores(force=False)
        except Exception:
            return None
        scores_map = scores_res.get("scores") if isinstance(scores_res, dict) else None
        if not isinstance(scores_map, dict) or not scores_map:
            return None

        ev_uid = str(event.get("uid") or "").strip()
        if ev_uid and ev_uid in scores_map:
            sc = scores_map.get(ev_uid) or {}
            if sc.get("state") == "post":
                return str(event.get("title") or "Partido finalizado")
            return None

        # Respaldo por nombres de equipos si el evento no traía uid
        ev_home = str(event.get("home") or "").strip()
        ev_away = str(event.get("away") or "").strip()
        if not ev_home or not ev_away:
            return None

        ag = self.get_agenda(force=False)
        for ag_ev in (ag.get("events") or []):
            ag_uid = ag_ev.get("uid")
            if not ag_uid or ag_uid not in scores_map:
                continue
            ah = str(ag_ev.get("home") or "")
            aa = str(ag_ev.get("away") or "")
            if not ah or not aa:
                continue
            if (_teams_match(ev_home, ah) and _teams_match(ev_away, aa)) or (
                _teams_match(ev_home, aa) and _teams_match(ev_away, ah)
            ):
                sc = scores_map.get(ag_uid) or {}
                if sc.get("state") == "post":
                    return str(event.get("title") or f"{ev_home} vs {ev_away}")
                return None
        return None

    def _tick_auto_suspend(self) -> None:
        now = time.time()
        should_check_event: Optional[Dict[str, Any]] = None
        check_seq = -1
        should_suspend = False

        with self.lock:
            phase = self.auto_suspend_phase
            if phase == "off":
                if (
                    self.state in ("playing", "paused")
                    and self.current_event
                    and self.play_seq != self.auto_suspend_cancelled_seq
                ):
                    ev_key = str(
                        self.current_event.get("uid") or self.current_event.get("title") or ""
                    ).strip()
                    if not (ev_key and ev_key == self.auto_suspend_cancelled_uid):
                        if (now - self.last_post_match_check) >= AUTO_SUSPEND_SCORE_POLL_INTERVAL:
                            self.last_post_match_check = now
                            should_check_event = dict(self.current_event)
                            check_seq = self.play_seq
            elif phase == "grace":
                if not self.auto_suspend_test_mode and self.state not in ("playing", "paused"):
                    self._reset_auto_suspend_locked()
                elif now >= self.auto_suspend_warn_at:
                    self.auto_suspend_phase = "warning"
                    self.last_suspend_osd_sec = -1
                    log.info(
                        "Iniciando cuenta atrás de aviso (%ds) antes de suspender (%s).",
                        AUTO_SUSPEND_WARNING_SECONDS,
                        self.auto_suspend_reason,
                    )
            elif phase == "warning":
                if not self.auto_suspend_test_mode and self.state not in ("playing", "paused"):
                    self._reset_auto_suspend_locked()
                elif now >= self.auto_suspend_deadline:
                    reason = self.auto_suspend_reason
                    self._reset_auto_suspend_locked()
                    should_suspend = True
                    log.info("Auto-suspensión ejecutada tras cuenta atrás (%s).", reason)
                else:
                    remaining = max(1, int(math.ceil(self.auto_suspend_deadline - now)))
                    if remaining != self.last_suspend_osd_sec:
                        self.last_suspend_osd_sec = remaining
                        total_warn = max(
                            1,
                            int(round(self.auto_suspend_deadline - self.auto_suspend_warn_at))
                            or AUTO_SUSPEND_WARNING_SECONDS,
                        )
                        self._show_suspend_osd_locked(remaining, total_warn, self.auto_suspend_reason)

        if should_check_event is not None:
            finished_title = self._is_current_match_finished(should_check_event)
            if finished_title:
                ts = time.time()
                with self.lock:
                    if (
                        self.play_seq == check_seq
                        and self.state in ("playing", "paused")
                        and self.auto_suspend_phase == "off"
                        and self.play_seq != self.auto_suspend_cancelled_seq
                    ):
                        self.auto_suspend_test_mode = False
                        self.auto_suspend_reason = finished_title
                        self.auto_suspend_warn_at = ts + AUTO_SUSPEND_GRACE_SECONDS
                        self.auto_suspend_deadline = (
                            self.auto_suspend_warn_at + AUTO_SUSPEND_WARNING_SECONDS
                        )
                        self.auto_suspend_phase = (
                            "grace" if AUTO_SUSPEND_GRACE_SECONDS > 0 else "warning"
                        )
                        self.last_suspend_osd_sec = -1
                        log.info(
                            "Partido finalizado detectado (%s). Auto-suspensión en %ds + %ds de aviso.",
                            finished_title,
                            AUTO_SUSPEND_GRACE_SECONDS,
                            AUTO_SUSPEND_WARNING_SECONDS,
                        )

        if should_suspend:
            self.suspend_system()

    def _monitor_loop(self) -> None:
        while True:
            time.sleep(0.8)
            self._check_acestream()
            self._auto_refresh_if_stale()
            self._tick_auto_suspend()
            with self.lock:
                if self.state == "error" and self.error_until and time.time() > self.error_until:
                    self.state = "idle"
                    self.current_channel = None
                    self.current_event = None
                    self.status_message = ""
                    self.error_until = 0.0
                    continue

                proc = self.mpv_proc
                if proc is None:
                    continue

                rc = proc.poll()
                if rc is not None:
                    # mpv terminó inesperadamente o por error de señal
                    self.mpv_proc = None
                    try:
                        if MPV_SOCK.exists():
                            MPV_SOCK.unlink()
                    except OSError:
                        pass
                    if self.state in ("connecting", "playing", "paused"):
                        ch_name = self.current_channel["name"] if self.current_channel else "el canal"
                        if self.state == "connecting":
                            self.state = "error"
                            self.status_message = (
                                f"No se pudo conectar con {ch_name}. Prueba otra opción desde tu móvil."
                            )
                            self.error_until = time.time() + 12
                        else:
                            # Si el usuario cerró mpv con Esc/q o el stream se cortó
                            self.state = "idle"
                            self.current_channel = None
                            self.current_event = None
                            self.status_message = ""
                            if not self.auto_suspend_test_mode:
                                self._reset_auto_suspend_locked()
                    continue

                # Consultar estado por IPC de mpv
                pt = self.mpv_command(["get_property", "playback-time"], timeout=0.4)
                paused = self.mpv_command(["get_property", "pause"], timeout=0.4)
                idle = self.mpv_command(["get_property", "core-idle"], timeout=0.4)
                if pt and pt.get("error") == "success" and pt.get("data") is not None:
                    self.playback_time = float(pt["data"])
                    is_paused = bool(paused and paused.get("data"))
                    if is_paused:
                        self.state = "paused"
                        self.status_message = "En pausa"
                    else:
                        if self.state == "connecting" and self.current_channel:
                            self.mpv_command(
                                ["show-text", self.current_channel["name"], "3500"], timeout=0.4
                            )
                        self.state = "playing"
                        self.status_message = "En directo"
                elif self.state == "connecting":
                    elapsed = int(time.time() - self.play_started_at)
                    if idle and idle.get("data") is False:
                        self.state = "playing"
                        self.status_message = "En directo"
                    elif elapsed >= 4:
                        self.status_message = f"Buscando pares en Ace Stream ({elapsed}s)..."

    def _check_help_daemon(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self.last_help_check < 15:
            return
        self.last_help_check = now
        try:
            res = subprocess.run(
                ["systemctl", "--user", "is-active", "antigravity-cli-daemon.service"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            self.help_active = res.returncode == 0 and res.stdout.strip() == "active"
        except Exception:
            self.help_active = False

    def start_remote_help(self) -> Dict[str, Any]:
        if not AGY_BIN.exists():
            return {"ok": False, "error": "No se encontró Antigravity CLI (agy)"}
        try:
            proc = subprocess.run(
                [str(AGY_BIN), "remote-control", "start", "--name", "deco-tv", "--session"],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self._check_help_daemon(force=True)
            if proc.returncode == 0 or self.help_active:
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

    def stop_remote_help(self) -> Dict[str, Any]:
        if not AGY_BIN.exists():
            return {"ok": False, "error": "No se encontró Antigravity CLI (agy)"}
        try:
            proc = subprocess.run(
                [str(AGY_BIN), "remote-control", "stop"],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self._check_help_daemon(force=True)
            if proc.returncode == 0 or not self.help_active:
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

    def toggle_remote_help(self, action: Optional[str] = None) -> Dict[str, Any]:
        self._check_help_daemon(force=True)
        if action == "start":
            return self.start_remote_help()
        if action == "stop":
            return self.stop_remote_help()
        return self.stop_remote_help() if self.help_active else self.start_remote_help()

    def poweroff_system(self) -> Dict[str, Any]:
        self.stop()
        log.info("Apagado del sistema solicitado desde el mando móvil.")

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
        return {"ok": True, "message": "Apagando el Deco TV..."}

    def suspend_system(self) -> Dict[str, Any]:
        self.stop()
        log.info("Suspensión del sistema solicitada desde el mando móvil.")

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
        return {"ok": True, "message": "Suspendiendo el Deco TV..."}

    def get_status(self) -> Dict[str, Any]:
        self.reload_channels_if_needed()
        self._check_acestream()
        self._check_help_daemon()
        vol = self.get_volume()
        with self.lock:
            siblings = self.get_siblings(self.current_channel)
            now = time.time()
            auto_suspend_info: Dict[str, Any] = {
                "phase": self.auto_suspend_phase,
                "reason": self.auto_suspend_reason,
                "grace_seconds": AUTO_SUSPEND_GRACE_SECONDS,
                "warning_seconds": AUTO_SUSPEND_WARNING_SECONDS,
                "seconds_to_warning": (
                    max(0, int(math.ceil(self.auto_suspend_warn_at - now)))
                    if self.auto_suspend_phase == "grace"
                    else 0
                ),
                "remaining_seconds": (
                    max(0, int(math.ceil(self.auto_suspend_deadline - now)))
                    if self.auto_suspend_phase in ("grace", "warning")
                    else 0
                ),
                "test_mode": self.auto_suspend_test_mode,
            }
            return {
                "state": self.state,
                "message": self.status_message,
                "channel": self.current_channel,
                "event": self.current_event,
                "siblings": [
                    {"id": s["id"], "name": s["name"], "index": s["index"]}
                    for s in siblings
                ],
                "volume": vol["volume"],
                "muted": vol["muted"],
                "acestream_ok": self.acestream_ok,
                "acestream_version": self.acestream_version,
                "channel_count": len(self.channels),
                "favorites": list(self.favorites),
                "playback_time": int(self.playback_time),
                "refreshing": self.refreshing,
                "help_active": self.help_active,
                "auto_suspend": auto_suspend_info,
                "local_ip": get_local_ip(),
                "port": PORT,
            }


controller = IPTVController()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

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
            self._send_bytes(b"Not found", "text/plain", status=404)
            return
        self._send_bytes(path.read_bytes(), content_type)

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

        if path in ("/", "/index.html", "/remote"):
            self._send_file(STATIC_DIR / "remote.html", "text/html; charset=utf-8")
        elif path in ("/tv", "/tv.html"):
            self._send_file(STATIC_DIR / "tv.html", "text/html; charset=utf-8")
        elif path == "/api/wallpapers":
            wp_dir = STATIC_DIR / "wallpapers"
            exts = {".jpg", ".jpeg", ".png", ".webp"}
            files = []
            if wp_dir.is_dir():
                for p in sorted(wp_dir.iterdir()):
                    if p.is_file() and p.suffix.lower() in exts:
                        files.append(f"/wallpapers/{urllib.parse.quote(p.name)}")
            self._send_json({"wallpapers": files})
        elif path.startswith("/wallpapers/"):
            name = Path(urllib.parse.unquote(path[len("/wallpapers/"):])).name
            wp_file = (STATIC_DIR / "wallpapers" / name).resolve()
            wp_root = (STATIC_DIR / "wallpapers").resolve()
            ext_map = {
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".png": "image/png",
                ".webp": "image/webp",
            }
            ctype = ext_map.get(wp_file.suffix.lower())
            if ctype and wp_file.is_file() and wp_file.parent == wp_root:
                self._send_file(wp_file, ctype)
            else:
                self._send_bytes(b"Not Found", "text/plain", status=HTTPStatus.NOT_FOUND)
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
            svg = (
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">'
                '<rect width="128" height="128" rx="28" fill="#09090b"/>'
                '<rect x="18" y="28" width="92" height="62" rx="12" fill="none" stroke="#3b82f6" stroke-width="8"/>'
                '<polygon points="55,46 55,72 79,59" fill="#f4f4f5"/>'
                '<line x1="42" y1="104" x2="86" y2="104" stroke="#3b82f6" stroke-width="8" stroke-linecap="round"/>'
                "</svg>"
            ).encode("utf-8")
            self._send_bytes(svg, "image/svg+xml")
        elif path == "/api/qr.svg":
            remote_url = f"http://{get_local_ip()}:{PORT}"
            qr = qrcode.QRCode(border=2, box_size=10)
            qr.add_data(remote_url)
            qr.make(fit=True)
            img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
            svg_bytes = img.to_string(encoding="utf-8")
            self._send_bytes(svg_bytes, "image/svg+xml")
        elif path == "/api/status":
            self._send_json(controller.get_status())
        elif path == "/api/audio":
            self._send_json(controller.get_audio_tracks())
        elif path == "/api/metrics":
            self._send_json(controller.metrics.collect())
        elif path == "/api/agenda":
            qs = urllib.parse.parse_qs(parsed.query)
            force = (qs.get("force", ["0"])[0] or "0").lower() in ("1", "true", "yes")
            self._send_json(controller.get_agenda(force=force))
        elif path == "/api/scores":
            qs = urllib.parse.parse_qs(parsed.query)
            force = (qs.get("force", ["0"])[0] or "0").lower() in ("1", "true", "yes")
            self._send_json(controller.get_live_scores(force=force))
        elif path == "/api/channels":
            controller.reload_channels_if_needed()
            with controller.lock:
                self._send_json(
                    {
                        "channels": controller.channels,
                        "groups": controller.get_groups(),
                        "favorites": list(controller.favorites),
                        "updated_at": int(controller.m3u_mtime),
                    }
                )
        else:
            self._send_bytes(b"Not Found", "text/plain", status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self._read_json()

        if path == "/api/play":
            res = controller.play(
                channel_id=body.get("id"),
                index=body.get("index"),
                event=body.get("event"),
                preserve_event=bool(body.get("preserve_event")),
            )
            self._send_json(res, status=200 if res.get("ok") else 400)
        elif path == "/api/stop":
            self._send_json(controller.stop())
        elif path == "/api/pause":
            self._send_json(controller.toggle_pause())
        elif path == "/api/audio":
            tid = body.get("id") if body.get("id") is not None else body.get("aid")
            if tid is not None:
                res = controller.set_audio_track(tid)
                self._send_json(res, status=200 if res.get("ok") else 400)
            else:
                self._send_json(controller.cycle_audio())
        elif path == "/api/zap":
            direction = int(body.get("dir", 1))
            self._send_json(controller.zap(1 if direction >= 0 else -1))
        elif path == "/api/volume":
            res = controller.set_volume(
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
            is_fav = controller.toggle_favorite(cid)
            self._send_json({"ok": True, "favorite": is_fav, "favorites": list(controller.favorites)})
        elif path == "/api/refresh":
            self._send_json(controller.refresh_channels_remote())
        elif path == "/api/help":
            res = controller.toggle_remote_help(action=body.get("action"))
            self._send_json(res, status=200 if res.get("ok") else 500)
        elif path == "/api/suspend":
            self._send_json(controller.suspend_system())
        elif path == "/api/poweroff":
            self._send_json(controller.poweroff_system())
        elif path == "/api/auto-suspend/cancel":
            self._send_json(controller.cancel_auto_suspend())
        elif path == "/api/auto-suspend/test":
            self._send_json(
                controller.trigger_auto_suspend_test(
                    grace_seconds=body.get("grace_seconds"),
                    warning_seconds=body.get("warning_seconds"),
                )
            )
        else:
            self._send_json({"ok": False, "error": "Endpoint no encontrado"}, status=404)


def main() -> None:
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log.info("Servidor IPTV Deco escuchando en http://0.0.0.0:%d (LAN: http://%s:%d)", PORT, get_local_ip(), PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        controller.stop()
        server.server_close()


if __name__ == "__main__":
    main()
