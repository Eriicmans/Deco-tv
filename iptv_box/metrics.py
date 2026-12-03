"""Recolector ligero de métricas de hardware leyendo solo /proc y /sys (sin escribir en HDD)."""

from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


class SystemMetricsCollector:
    """Lee CPU, RAM, iGPU, disco, red, temperaturas y ventiladores en Linux."""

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
                    mx_raw = (
                        max_p.read_text().strip()
                        if max_p.exists()
                        else (rp0_p.read_text().strip() if rp0_p.exists() else "0")
                    )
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
    def _read_temperatures_and_fans(
        cls,
    ) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], Optional[float]]:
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
                    is_cpu = (
                        any(k in driver.lower() for k in ("coretemp", "k10temp", "zenpower"))
                        or "cpu" in friendly.lower()
                    )
                    temps.append({"label": friendly, "temp_c": val, "driver": driver, "is_cpu": is_cpu})
                    if is_cpu and (cpu_temp is None or "package" in friendly.lower()):
                        cpu_temp = val

                for idx, finp in enumerate(sorted(hw.glob("fan*_input")), start=1):
                    raw = cls._read_text(finp)
                    if raw.isdigit():
                        rpm = int(raw)
                        prefix = finp.name.replace("_input", "")
                        flabel = cls._read_text(hw / f"{prefix}_label") or (
                            f"Ventilador {idx}" if idx > 1 else "Ventilador"
                        )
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
                disk_busy = round(
                    max(0.0, min(100.0, ((cur_disk[2] - self._prev_disk[2]) / (dt * 1000.0)) * 100.0)), 1
                )
            self._prev_disk = cur_disk
            self._prev_ts = now

        # Disk space (VFS cached)
        try:
            st = os.statvfs("/")
            disk_total_gb = round((st.f_blocks * st.f_frsize) / (1024 ** 3), 1)
            disk_avail_gb = round((st.f_bavail * st.f_frsize) / (1024 ** 3), 1)
            disk_used_gb = round(max(0.0, disk_total_gb - disk_avail_gb), 1)
            disk_pct = round((disk_used_gb / disk_total_gb) * 100.0, 1) if disk_total_gb > 0 else 0.0
        except (OSError, AttributeError):
            disk_total_gb = disk_used_gb = disk_pct = 0.0

        try:
            load_1m, load_5m, _ = os.getloadavg()
        except (OSError, AttributeError):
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
