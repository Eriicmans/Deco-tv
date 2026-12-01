#!/usr/bin/env python3
"""Scraper y emparejador de la agenda deportiva (futbolenlatv.es/deporte) con canales.m3u."""

from __future__ import annotations

import logging
import re
import threading
import time
import unicodedata
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup

log = logging.getLogger("iptv_box.agenda")

AGENDA_URL = "https://www.futbolenlatv.es/deporte"
AGENDA_TTL_SECONDS = 600  # 10 minutos en RAM (sin escribir en HDD)
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

SPORT_LABELS = {
    "ishockey": "Hockey hielo",
    "fútbol": "Fútbol",
    "futbol": "Fútbol",
    "baloncesto": "Baloncesto",
    "balonmano": "Balonmano",
    "tenis": "Tenis",
    "pádel": "Pádel",
    "padel": "Pádel",
    "golf": "Golf",
    "motor": "Motor",
    "motogp": "Motor",
    "fórmula 1": "Motor",
    "formula 1": "Motor",
    "ciclismo": "Ciclismo",
    "béisbol": "Béisbol",
    "beisbol": "Béisbol",
    "fútbol americano": "Fútbol Americano",
    "natación": "Natación",
    "boxeo": "Boxeo / UFC",
    "ufc": "Boxeo / UFC",
    "mma": "Boxeo / UFC",
}

SPORT_PRIORITY = [
    "Fútbol",
    "Baloncesto",
    "Motor",
    "Tenis",
    "Balonmano",
    "Pádel",
    "Golf",
    "Ciclismo",
    "Boxeo / UFC",
    "Fútbol Americano",
    "Hockey hielo",
    "Béisbol",
]

PAREN_RE = re.compile(r"\([^)]*\)")
QUALITY_RE = re.compile(r"\b(?:1080p|720p|4k|uhd|fhd|hdr|hd|sd)\b", re.IGNORECASE)
OPTION_RE = re.compile(r"\(?\s*opci[oó]n\s*\d+\s*\)?", re.IGNORECASE)
WHITESPACE_RE = re.compile(r"\s+")
DATE_RE = re.compile(r"(\d{2}/\d{2}/\d{4})")


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def canonical_channel_key(name: str) -> str:
    """Normaliza nombres de canales de futbolenlatv.es y canales.m3u a una clave común."""
    s = (name or "").strip()
    if not s:
        return ""

    # Quitar sufijos tipo ": VER PARTIDO"
    if ":" in s:
        s = s.split(":", 1)[0]

    # Quitar paréntesis tipo (M54 O110), (11 y 50), (Cataluña), (Ver en directo), (OPCIÓN 2)
    s = OPTION_RE.sub("", s)
    s = PAREN_RE.sub("", s)
    s = _strip_accents(s).lower()

    # Quitar asteriscos, almohadillas y etiquetas de resolución
    s = s.replace("*", " ").replace("#", " ")
    s = QUALITY_RE.sub(" ", s)

    # Normalizar prefijos y alias conocidos
    s = re.sub(r"\bmovistar\s+plus\s*\+?", "movistar plus+", s)
    s = re.sub(r"\bmovistar\+", "m+ ", s)
    s = re.sub(r"\bmovistar\s+(?!plus\+)", "m+ ", s)
    s = re.sub(r"\bm\+\s*liga\s+de\s+campeones\b", "m+ l de campeones", s)
    s = re.sub(r"\bm\+\s*l\.\s*de\s+campeones\b", "m+ l de campeones", s)
    s = re.sub(r"\bm\+\s*vamos\s+bar\b", "m+ vamos", s)
    s = re.sub(r"\bdazn\s+(\d+)\s+bar\b", r"dazn \1", s)
    s = re.sub(r"\blaliga\s+tv\s+m(\d+)\b", r"laliga tv hypermotion \1", s)
    s = re.sub(r"\blaliga\s+tv\s+hypermotion\s*1\b", "laliga tv hypermotion", s)
    s = re.sub(r"\bla\s+1\s+tve\b", "la 1", s)
    s = re.sub(r"\bla\s+2\s+tve\b", "la 2", s)
    s = re.sub(r"\bteledeporte\s+tve\b", "teledeporte", s)
    s = re.sub(r"\beurosport\s+(\d+)\s+espana\b", r"eurosport \1", s)

    # Limpiar puntuación redundante manteniendo '+'
    s = re.sub(r"[.\-–—/|]+", " ", s)
    s = WHITESPACE_RE.sub(" ", s).strip()
    return s


def _clean_display_channel(raw: str) -> str:
    s = (raw or "").strip()
    if ":" in s:
        s = s.split(":", 1)[0].strip()
    s = re.sub(r"\s*\((?:Ver en directo|Acceder|plan plus)\)\s*", "", s, flags=re.IGNORECASE).strip()
    return s


def _normalize_sport(raw: str, competition: str = "") -> str:
    key = (raw or "").strip().lower()
    if key in SPORT_LABELS:
        return SPORT_LABELS[key]
    comp_l = (competition or "").lower()
    if any(k in comp_l for k in ("motogp", "moto2", "moto3", "fórmula 1", "formula 1", "f1", "rally", "wrc")):
        return "Motor"
    if any(k in comp_l for k in ("open", "atp", "wta", "davis", "roland garros", "wimbledon")):
        if "golf" in comp_l or "pga" in comp_l or "nedbank" in comp_l or "dp world" in comp_l:
            return "Golf"
        if "fip" in comp_l or "premier padel" in comp_l or "pádel" in comp_l or "padel" in comp_l:
            return "Pádel"
        return "Tenis"
    if "golf" in comp_l:
        return "Golf"
    if "ufc" in comp_l or "boxeo" in comp_l:
        return "Boxeo / UFC"
    if raw:
        return raw.strip().capitalize()
    return "Otros"


def _format_day_label(raw_header: str, index: int) -> Tuple[str, str]:
    header = WHITESPACE_RE.sub(" ", (raw_header or "").strip())
    m = DATE_RE.search(header)
    date_str = m.group(1) if m else ""
    short_date = date_str[:5] if date_str else ""

    low = header.lower()
    if "hoy" in low or index == 0:
        return (f"Hoy {short_date}".strip(), date_str)
    if "mañana" in low or index == 1:
        return (f"Mañana {short_date}".strip(), date_str)

    # Extraer nombre del día (ej. "Jueves, 03/12/2026" -> "Jueves 03/12")
    day_word = header.split(",", 1)[0].strip()
    if day_word and short_date:
        return (f"{day_word} {short_date}", date_str)
    return (header or f"Día {index + 1}", date_str)


def _extract_details(det_td: Any) -> Tuple[str, str, str]:
    sport_raw = ""
    img = det_td.find("img")
    if img:
        sport_raw = (img.get("alt") or img.get("title") or "").strip()

    parts = [p.strip() for p in det_td.stripped_strings if p.strip()]
    competition = parts[0] if parts else ""
    round_info = " · ".join(parts[1:]) if len(parts) > 1 else ""
    sport = _normalize_sport(sport_raw, competition)
    return sport, competition, round_info


def _extract_raw_channels(can_td: Any) -> List[str]:
    items: List[str] = []
    lis = can_td.find_all("li")
    if lis:
        for li in lis:
            txt = WHITESPACE_RE.sub(" ", " ".join(li.stripped_strings)).strip()
            if txt and "sin tv" not in txt.lower():
                items.append(txt)
    else:
        for s in can_td.stripped_strings:
            txt = WHITESPACE_RE.sub(" ", s).strip()
            if txt and "sin tv" not in txt.lower():
                items.append(txt)
    return items


def fetch_and_parse_agenda() -> Dict[str, Any]:
    req = urllib.request.Request(
        AGENDA_URL,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": "es-ES,es;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=14) as resp:
        html = resp.read().decode("utf-8", errors="replace")

    soup = BeautifulSoup(html, "html.parser")
    tables = soup.find_all("table", class_="tablaPrincipal")[:1]

    days: List[Dict[str, Any]] = []
    events: List[Dict[str, Any]] = []
    ev_counter = 0

    for day_idx, table in enumerate(tables):
        header_tr = table.find("tr", class_="cabeceraTabla")
        raw_header = " ".join(header_tr.stripped_strings) if header_tr else f"Día {day_idx + 1}"
        day_label, date_str = _format_day_label(raw_header, day_idx)
        day_id = date_str or f"day-{day_idx}"
        day_count = 0

        for tr in table.find_all("tr"):
            classes = tr.get("class") or []
            if "cabeceraTabla" in classes:
                continue
            tds = tr.find_all("td")
            if len(tds) < 4:
                continue

            time_str = WHITESPACE_RE.sub(" ", " ".join(tds[0].stripped_strings)).strip()
            sport, competition, round_info = _extract_details(tds[1])

            if len(tds) >= 5:
                home = WHITESPACE_RE.sub(" ", " ".join(tds[2].stripped_strings)).strip()
                away = WHITESPACE_RE.sub(" ", " ".join(tds[3].stripped_strings)).strip()
                home_img = tds[2].find("img")
                away_img = tds[3].find("img")
                home_logo = (home_img.get("src") or "").strip() if home_img else ""
                away_logo = (away_img.get("src") or "").strip() if away_img else ""
                raw_channels = _extract_raw_channels(tds[4])
                ev_type = "match"
                title = f"{home} - {away}" if away else home
            else:
                ev_text = WHITESPACE_RE.sub(" ", " · ".join(tds[2].stripped_strings)).strip()
                home = ev_text
                away = ""
                home_logo = ""
                away_logo = ""
                raw_channels = _extract_raw_channels(tds[3])
                ev_type = "event"
                title = ev_text or competition

            if not title:
                continue

            ev_counter += 1
            day_count += 1
            events.append(
                {
                    "uid": f"ev-{ev_counter}",
                    "day_id": day_id,
                    "day_label": day_label,
                    "date": date_str,
                    "time": time_str,
                    "sport": sport,
                    "competition": competition,
                    "round": round_info,
                    "type": ev_type,
                    "home": home,
                    "away": away,
                    "home_logo": home_logo,
                    "away_logo": away_logo,
                    "title": title,
                    "raw_channels": raw_channels,
                }
            )

        if day_count > 0:
            days.append(
                {
                    "id": day_id,
                    "label": day_label,
                    "date": date_str,
                    "full_title": raw_header,
                    "count": day_count,
                }
            )

    return {
        "days": days,
        "events": events,
        "fetched_at": int(time.time()),
        "source": AGENDA_URL,
    }


def _build_m3u_index(channels: List[Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, int]]:
    """Construye índice clave_canónica -> primer canal M3U y conteo de opciones."""
    index: Dict[str, Dict[str, Any]] = {}
    counts: Dict[str, int] = {}
    for ch in channels:
        key = canonical_channel_key(ch.get("name", ""))
        if not key:
            continue
        counts[key] = counts.get(key, 0) + 1
        if key not in index:
            index[key] = ch
    return index, counts


def enrich_agenda_with_channels(
    raw_agenda: Dict[str, Any], m3u_channels: List[Dict[str, Any]]
) -> Dict[str, Any]:
    index, counts = _build_m3u_index(m3u_channels)
    enriched_events: List[Dict[str, Any]] = []
    sports_set = set()
    playable_count = 0

    for ev in raw_agenda.get("events", []):
        playable: List[Dict[str, Any]] = []
        seen_keys = set()
        other: List[str] = []
        seen_other = set()

        for raw_ch in ev.get("raw_channels", []):
            key = canonical_channel_key(raw_ch)
            matched = index.get(key) if key else None
            # Fallback controlado para LaLiga TV Bar -> M+ LALIGA si no existe canal Bar
            if not matched and key == "laliga tv bar":
                matched = index.get("m+ laliga")
                key = "m+ laliga" if matched else key

            if matched:
                if key not in seen_keys:
                    seen_keys.add(key)
                    playable.append(
                        {
                            "id": matched["id"],
                            "name": matched["name"],
                            "logo": matched.get("logo", ""),
                            "group": matched.get("group", ""),
                            "options_count": counts.get(key, 1),
                        }
                    )
            else:
                clean = _clean_display_channel(raw_ch)
                if clean and clean.lower() not in seen_other:
                    seen_other.add(clean.lower())
                    other.append(clean)

        has_playable = len(playable) > 0
        if has_playable:
            playable_count += 1
        sports_set.add(ev["sport"])

        enriched_events.append(
            {
                **{k: v for k, v in ev.items() if k != "raw_channels"},
                "playable_channels": playable,
                "other_channels": other,
                "has_playable": has_playable,
            }
        )

    def _sport_sort_key(sp: str) -> Tuple[int, str]:
        try:
            return (SPORT_PRIORITY.index(sp), sp)
        except ValueError:
            return (len(SPORT_PRIORITY), sp)

    sports = sorted(sports_set, key=_sport_sort_key)

    return {
        "ok": True,
        "days": raw_agenda.get("days", []),
        "sports": sports,
        "events": enriched_events,
        "total_events": len(enriched_events),
        "playable_events": playable_count,
        "fetched_at": raw_agenda.get("fetched_at", 0),
        "source": raw_agenda.get("source", AGENDA_URL),
    }


class AgendaCache:
    """Caché en memoria RAM para la agenda deportiva."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._raw: Optional[Dict[str, Any]] = None
        self._fetched_at: float = 0.0
        self._last_error: str = ""

    def get(self, m3u_channels: List[Dict[str, Any]], force: bool = False) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            stale = self._raw is None or (now - self._fetched_at) >= AGENDA_TTL_SECONDS
            cached = self._raw

        if force or stale:
            try:
                fresh = fetch_and_parse_agenda()
                with self._lock:
                    self._raw = fresh
                    self._fetched_at = time.time()
                    self._last_error = ""
                    cached = fresh
                log.info(
                    "Agenda deportiva actualizada: %d eventos en %d días",
                    len(fresh.get("events", [])),
                    len(fresh.get("days", [])),
                )
            except Exception as exc:
                log.warning("Error descargando agenda deportiva: %s", exc)
                with self._lock:
                    self._last_error = str(exc)
                    cached = self._raw

        if cached is None:
            return {
                "ok": False,
                "error": self._last_error or "No se pudo cargar la agenda deportiva",
                "days": [],
                "sports": [],
                "events": [],
                "total_events": 0,
                "playable_events": 0,
                "fetched_at": 0,
            }

        res = enrich_agenda_with_channels(cached, m3u_channels)
        if self._last_error:
            res["warning"] = self._last_error
        return res
