"""Orquestador principal del decodificador IPTV (canales, Ace Stream, mpv y auto-suspensión)."""

from __future__ import annotations

import json
import math
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from agenda import AgendaCache
    from channels import load_favorites, parse_m3u, save_favorites
    from config import (
        ACESTREAM_API,
        AUTO_SUSPEND_GRACE_SECONDS,
        AUTO_SUSPEND_SCORE_POLL_INTERVAL,
        AUTO_SUSPEND_WARNING_SECONDS,
        FAVORITES_PATH,
        M3U_PATH,
        PORT,
        UPDATER_SCRIPT,
        get_local_ip,
        log,
    )
    from metrics import SystemMetricsCollector
    from mpv_client import MpvClient, format_audio_tracks
    from scores import LiveScoresCache, _teams_match
    import system_control as sysctl
except ImportError:
    from .agenda import AgendaCache
    from .channels import load_favorites, parse_m3u, save_favorites
    from .config import (
        ACESTREAM_API,
        AUTO_SUSPEND_GRACE_SECONDS,
        AUTO_SUSPEND_SCORE_POLL_INTERVAL,
        AUTO_SUSPEND_WARNING_SECONDS,
        FAVORITES_PATH,
        M3U_PATH,
        PORT,
        UPDATER_SCRIPT,
        get_local_ip,
        log,
    )
    from .metrics import SystemMetricsCollector
    from .mpv_client import MpvClient, format_audio_tracks
    from .scores import LiveScoresCache, _teams_match
    from . import system_control as sysctl


class IPTVController:
    """Coordina lista de canales, prebuffer Ace Stream, mpv, agenda/marcadores y energía."""

    def __init__(
        self,
        *,
        m3u_path: Path = M3U_PATH,
        favorites_path: Path = FAVORITES_PATH,
        start_monitor: bool = True,
    ) -> None:
        self.lock = threading.RLock()
        self.m3u_path = m3u_path
        self.favorites_path = favorites_path

        self.metrics = SystemMetricsCollector()
        self.mpv = MpvClient()
        self.agenda = AgendaCache()
        self.scores = LiveScoresCache()

        self.channels: List[Dict[str, Any]] = []
        self.m3u_mtime: float = 0.0
        self.favorites: List[str] = load_favorites(self.favorites_path)
        self.reload_channels_if_needed(force=True)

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

        self.auto_suspend_phase: str = "off"  # off | grace | warning
        self.auto_suspend_warn_at: float = 0.0
        self.auto_suspend_deadline: float = 0.0
        self.auto_suspend_reason: str = ""
        self.auto_suspend_test_mode: bool = False
        self.auto_suspend_cancelled_seq: int = -1
        self.auto_suspend_cancelled_uid: str = ""
        self.last_post_match_check: float = 0.0
        self.last_suspend_osd_sec: int = -1

        self.monitor_thread: Optional[threading.Thread] = None
        if start_monitor:
            self.monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
            self.monitor_thread.start()

    # ---------- Canales y favoritos ----------
    def toggle_favorite(self, channel_id: str) -> bool:
        with self.lock:
            if channel_id in self.favorites:
                self.favorites.remove(channel_id)
                is_fav = False
            else:
                self.favorites.append(channel_id)
                is_fav = True
            save_favorites(self.favorites_path, self.favorites)
            return is_fav

    def reload_channels_if_needed(self, force: bool = False) -> None:
        try:
            mtime = self.m3u_path.stat().st_mtime if self.m3u_path.exists() else 0.0
        except OSError:
            mtime = 0.0
        with self.lock:
            if force or mtime != self.m3u_mtime:
                self.channels = parse_m3u(self.m3u_path)
                self.m3u_mtime = mtime
                log.info("Cargados %d canales desde %s", len(self.channels), self.m3u_path)

    def get_groups(self) -> List[str]:
        seen: List[str] = []
        seen_set = set()
        for ch in self.channels:
            g = ch["group"]
            if g not in seen_set:
                seen_set.add(g)
                seen.append(g)
        return seen

    def find_channel(
        self, channel_id: Optional[str] = None, index: Optional[int] = None
    ) -> Optional[Dict[str, Any]]:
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

    # ---------- Volumen ----------
    def get_volume(self) -> Dict[str, Any]:
        return sysctl.get_volume()

    def set_volume(
        self,
        level: Optional[int] = None,
        delta: Optional[int] = None,
        mute: Optional[bool] = None,
    ) -> Dict[str, Any]:
        info = sysctl.set_volume(level=level, delta=delta, mute=mute)
        if self.state in ("playing", "paused"):
            txt = "Silencio" if info["muted"] else f"Volumen: {info['volume']}%"
            self.mpv.command(["show-text", txt, "2000"])
        return info

    # ---------- Ace Stream y reproducción ----------
    @staticmethod
    def _silent_get(url: str) -> None:
        try:
            urllib.request.urlopen(url, timeout=2).read()
        except Exception:
            pass

    def _stop_ace_session_locked(self) -> None:
        cmd_url = self.ace_cmd_url
        self.ace_cmd_url = ""
        if cmd_url:
            threading.Thread(
                target=lambda u=cmd_url: self._silent_get(f"{u}?method=stop"),
                daemon=True,
            ).start()

    def _spawn_mpv_locked(self, ch: Dict[str, Any], stream_url: str) -> None:
        if self.current_event and self.current_event.get("title"):
            title = f"{self.current_event['title']} · {ch['name']}"
        else:
            title = ch["name"]
        self.mpv.spawn(title, stream_url)

    def _ace_prebuffer_worker(self, seq: int, ch: Dict[str, Any]) -> None:
        ace_json_url = (
            f"http://127.0.0.1:6878/ace/getstream?id={urllib.parse.quote(ch['id'])}&format=json"
        )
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
                    st_data = (
                        json.loads(sresp.read().decode("utf-8", errors="replace")).get("response") or {}
                    )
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
                    self.status_message = (
                        f"Cargando canal: {progress}% ({peers} fuentes · {speed_down} KB/s)"
                    )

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
            self.mpv.kill()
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
            self.mpv.kill()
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
            res = self.mpv.command(["cycle", "pause"])
            if res and res.get("error") == "success":
                paused = self.mpv.command(["get_property", "pause"])
                is_paused = bool(paused and paused.get("data"))
                self.state = "paused" if is_paused else "playing"
                self.mpv.command(["show-text", "Pausado" if is_paused else "En directo", "2000"])
                return {"ok": True, "paused": is_paused}
        return {"ok": False}

    def get_audio_tracks(self) -> Dict[str, Any]:
        with self.lock:
            if self.state not in ("playing", "paused"):
                return {"ok": True, "playing": False, "tracks": [], "current_aid": None}
            res = self.mpv.command(["get_property", "track-list"], timeout=0.8)
            tracks = format_audio_tracks(
                res.get("data") if res and res.get("error") == "success" else []
            )
            current_aid = next((t["id"] for t in tracks if t["selected"]), None)
            if current_aid is None:
                aid_res = self.mpv.command(["get_property", "aid"], timeout=0.4)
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

            res = self.mpv.command(["set_property", "aid", tid], timeout=0.8)
            if not res or res.get("error") != "success":
                return {"ok": False, "error": "No se pudo cambiar la pista de audio"}

            tl = self.mpv.command(["get_property", "track-list"], timeout=0.8)
            tracks = format_audio_tracks(
                tl.get("data") if tl and tl.get("error") == "success" else []
            )
            chosen = next((t for t in tracks if t["id"] == tid), None)
            label = chosen["label"] if chosen else f"Pista {tid}"
            self.audio_track_info = label
            self.mpv.command(["show-text", f"Audio: {label}", "2500"])
            return {"ok": True, "aid": tid, "audio": label, "tracks": tracks}

    def cycle_audio(self) -> Dict[str, Any]:
        with self.lock:
            if self.state not in ("playing", "paused"):
                return {"ok": False}
            self.mpv.command(["cycle", "audio"])
            aid = self.mpv.command(["get_property", "aid"])
            label = (
                f"Pista de audio #{aid.get('data')}" if aid and aid.get("data") else "Audio cambiado"
            )
            self.audio_track_info = label
            self.mpv.command(["show-text", label, "2500"])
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

    # ---------- Actualización de canales, agenda y marcadores ----------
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
            ev
            for ev in (ag.get("events") or [])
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
            mtime = self.m3u_path.stat().st_mtime if self.m3u_path.exists() else 0.0
        except OSError:
            mtime = 0.0
        if mtime == 0.0 or (now - mtime) >= 7200:
            self.last_auto_refresh_try = now
            log.info("Lista canales.m3u desactualizada (>2h); refrescando automáticamente...")
            threading.Thread(target=self.refresh_channels_remote, daemon=True).start()

    # ---------- Auto-suspensión post-partido ----------
    def _reset_auto_suspend_locked(self) -> None:
        was_warning = self.auto_suspend_phase == "warning"
        self.auto_suspend_phase = "off"
        self.auto_suspend_warn_at = 0.0
        self.auto_suspend_deadline = 0.0
        self.auto_suspend_reason = ""
        self.auto_suspend_test_mode = False
        self.last_suspend_osd_sec = -1
        if was_warning:
            self.mpv.clear_suspend_osd()

    def cancel_auto_suspend(self) -> Dict[str, Any]:
        with self.lock:
            was_active = self.auto_suspend_phase != "off"
            self.auto_suspend_cancelled_seq = self.play_seq
            if self.current_event:
                self.auto_suspend_cancelled_uid = str(
                    self.current_event.get("uid") or self.current_event.get("title") or ""
                ).strip()
            self._reset_auto_suspend_locked()
            if was_active and self.mpv.proc is not None:
                self.mpv.command(["show-text", "Suspensión automática cancelada", "2800"], timeout=0.4)
        if was_active:
            log.info("Auto-suspensión post-partido cancelada desde el mando móvil.")
        return {"ok": True, "cancelled": True, "was_active": was_active}

    def trigger_auto_suspend_test(
        self,
        grace_seconds: Optional[int] = None,
        warning_seconds: Optional[int] = None,
    ) -> Dict[str, Any]:
        grace = (
            AUTO_SUSPEND_GRACE_SECONDS
            if grace_seconds is None
            else max(0, min(3600, int(grace_seconds)))
        )
        warn = (
            AUTO_SUSPEND_WARNING_SECONDS
            if warning_seconds is None
            else max(5, min(600, int(warning_seconds)))
        )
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
            if self.mpv.proc is not None and grace > 0:
                self.mpv.command(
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

        ev_home = str(event.get("home") or "").strip()
        ev_away = str(event.get("away") or "").strip()
        if not ev_home or not ev_away:
            return None

        ag = self.get_agenda(force=False)
        for ag_ev in ag.get("events") or []:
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
                        self.mpv.show_suspend_osd(remaining, total_warn, self.auto_suspend_reason)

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

    # ---------- Bucle de vigilancia ----------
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

                proc = self.mpv.proc
                if proc is None:
                    continue

                rc = proc.poll()
                if rc is not None:
                    self.mpv.proc = None
                    self.mpv.cleanup_socket()
                    if self.state in ("connecting", "playing", "paused"):
                        ch_name = self.current_channel["name"] if self.current_channel else "el canal"
                        if self.state == "connecting":
                            self.state = "error"
                            self.status_message = (
                                f"No se pudo conectar con {ch_name}. Prueba otra opción desde tu móvil."
                            )
                            self.error_until = time.time() + 12
                        else:
                            self.state = "idle"
                            self.current_channel = None
                            self.current_event = None
                            self.status_message = ""
                            if not self.auto_suspend_test_mode:
                                self._reset_auto_suspend_locked()
                    continue

                pt = self.mpv.command(["get_property", "playback-time"], timeout=0.4)
                paused = self.mpv.command(["get_property", "pause"], timeout=0.4)
                idle = self.mpv.command(["get_property", "core-idle"], timeout=0.4)
                if pt and pt.get("error") == "success" and pt.get("data") is not None:
                    self.playback_time = float(pt["data"])
                    is_paused = bool(paused and paused.get("data"))
                    if is_paused:
                        self.state = "paused"
                        self.status_message = "En pausa"
                    else:
                        if self.state == "connecting" and self.current_channel:
                            self.mpv.command(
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

    # ---------- Asistencia remota y energía ----------
    def _check_help_daemon(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self.last_help_check < 15:
            return
        self.last_help_check = now
        self.help_active = sysctl.is_help_daemon_active()

    def toggle_remote_help(self, action: Optional[str] = None) -> Dict[str, Any]:
        self._check_help_daemon(force=True)
        if action == "start" or (action is None and not self.help_active):
            res = sysctl.start_remote_help()
        else:
            res = sysctl.stop_remote_help()
        self._check_help_daemon(force=True)
        return res

    def poweroff_system(self) -> Dict[str, Any]:
        self.stop()
        log.info("Apagado del sistema solicitado desde el mando móvil.")
        sysctl.schedule_poweroff()
        return {"ok": True, "message": "Apagando el Deco TV..."}

    def suspend_system(self) -> Dict[str, Any]:
        self.stop()
        log.info("Suspensión del sistema solicitada desde el mando móvil.")
        sysctl.schedule_suspend()
        return {"ok": True, "message": "Suspendiendo el Deco TV..."}

    # ---------- Estado general ----------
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
                    {"id": s["id"], "name": s["name"], "index": s["index"]} for s in siblings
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
