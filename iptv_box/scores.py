#!/usr/bin/env python3
"""Caché ligera en RAM de marcadores en directo (ESPN JSON) para la agenda deportiva."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

log = logging.getLogger("iptv_box.scores")

SCORES_TTL_SECONDS = 45  # Caché en RAM (0 escrituras en disco)
ESPN_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/soccer/{league}/scoreboard"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# Mapa de palabras clave de competición (futbolenlatv.es) -> slug de liga en ESPN
COMPETITION_TO_ESPN: List[Tuple[Tuple[str, ...], str]] = [
    (("copa del rey",), "esp.copa_del_rey"),
    (("laliga ea sports", "primera division", "la liga", "laliga"), "esp.1"),
    (("hypermotion", "segunda division"), "esp.2"),
    (("champions league", "liga de campeones"), "uefa.champions"),
    (("europa league",), "uefa.europa"),
    (("conference league",), "uefa.europa.conf"),
    (("premier league",), "eng.1"),
    (("fa cup",), "eng.fa"),
    (("efl cup", "carabao"), "eng.league_cup"),
    (("serie a",), "ita.1"),
    (("coppa italia", "copa de italia"), "ita.coppa_italia"),
    (("bundesliga",), "ger.1"),
    (("dfb-pokal", "dfb pokal", "copa de alemania"), "ger.dfb_pokal"),
    (("ligue 1",), "fra.1"),
    (("coupe de france", "copa de francia"), "fra.coupe_de_france"),
    (("primeira liga", "liga portugal"), "por.1"),
    (("eredivisie",), "ned.1"),
    (("supercopa de espana",), "esp.super_cup"),
]

# Palabras genéricas a ignorar al comparar nombres de equipos
TEAM_STOPWORDS: Set[str] = {
    "fc", "cf", "ud", "cd", "rc", "rcd", "sd", "ad", "ca", "ce", "ue", "cp", "sc", "ac", "as", "ss", "us",
    "de", "del", "la", "el", "los", "las", "club", "deportivo", "real", "atletico", "atl", "sporting",
    "balompie", "futbol", "football", "calcio", "sv", "bv", "vfb", "vfl", "tsg", "rb", "fsv", "bsc",
    "reddis", "sad", "sa", "united", "city", "town", "rovers", "wanderers", "albion", "hotspur",
}

TEAM_ALIASES: Dict[str, str] = {
    "internazionale": "inter",
    "inter milan": "inter",
    "inter de milan": "inter",
    "ac milan": "milan",
    "fc bayern": "bayern",
    "bayern munich": "bayern",
    "bayern munchen": "bayern",
    "paris saint germain": "psg",
    "paris sg": "psg",
    "atletico de madrid": "atletico madrid",
    "athletic club": "athletic bilbao",
    "athletic": "athletic bilbao",
    "real betis": "betis",
    "deportivo alaves": "alaves",
    "ud las palmas": "las palmas",
    "racing de santander": "racing santander",
    "rc celta": "celta",
    "celta vigo": "celta",
    "celta de vigo": "celta",
    "real sociedad": "real sociedad",
    "rayo vallecano": "rayo vallecano",
    "manchester united": "man utd",
    "manchester city": "man city",
    "tottenham hotspur": "tottenham",
    "borussia m gladbach": "monchengladbach",
    "borussia monchengladbach": "monchengladbach",
    "fc koln": "koln",
    "1 fc koln": "koln",
    "fc cologne": "koln",
}

NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _norm_team(name: str) -> str:
    s = _strip_accents(name).lower()
    s = NON_ALNUM_RE.sub(" ", s).strip()
    if s in TEAM_ALIASES:
        return TEAM_ALIASES[s]
    return s


def _team_tokens(name: str) -> Set[str]:
    norm = _norm_team(name)
    tokens = [t for t in norm.split() if len(t) >= 3 and t not in TEAM_STOPWORDS]
    if not tokens:
        tokens = [t for t in norm.split() if len(t) >= 2]
    return set(tokens)


def _teams_match(a: str, b: str) -> bool:
    na = _norm_team(a)
    nb = _norm_team(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if len(na) >= 4 and len(nb) >= 4 and (na in nb or nb in na):
        return True
    ta = _team_tokens(a)
    tb = _team_tokens(b)
    if not ta or not tb:
        return False
    common = ta & tb
    if not common:
        return False
    # Evitar falsos positivos por coincidencia única de palabras cortas/ambiguas
    if any(len(w) >= 5 for w in common):
        return True
    return common == ta or common == tb


def _infer_espn_leagues(events: List[Dict[str, Any]]) -> List[str]:
    """Detecta solo las ligas de ESPN necesarias para los partidos de fútbol de hoy."""
    leagues: List[str] = []
    seen: Set[str] = set()
    for ev in events:
        if ev.get("sport") != "Fútbol" or ev.get("type") != "match":
            continue
        comp = _strip_accents(ev.get("competition", "")).lower()
        for keywords, slug in COMPETITION_TO_ESPN:
            if any(k in comp for k in keywords):
                if slug not in seen:
                    seen.add(slug)
                    leagues.append(slug)
                break
    return leagues


def _format_status_badge(state: str, short_detail: str, clock: str) -> str:
    sd = (short_detail or "").strip()
    sd_up = sd.upper()
    if state == "in":
        if sd_up in ("HT", "HALF TIME", "HALFTIME"):
            return "DESC"
        if sd_up in ("AET", "ET"):
            return "PRÓR"
        if "PEN" in sd_up:
            return "PEN"
        if sd and ("'" in sd or sd_up.endswith("+")):
            return sd
        if clock:
            return clock if "'" in clock else f"{clock}'"
        return "VIVO"
    if state == "post":
        if "PEN" in sd_up:
            return "PEN"
        if "AET" in sd_up or "ET" in sd_up:
            return "PRÓR"
        return "FIN"
    return ""


def _fetch_league_matches(league_slug: str) -> List[Dict[str, Any]]:
    url = ESPN_SCOREBOARD_URL.format(league=league_slug)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))

    now_ts = time.time()
    out: List[Dict[str, Any]] = []
    for item in data.get("events", []):
        # Filtrar eventos antiguos (p.ej. jornadas de la semana pasada)
        ev_date_str = item.get("date", "")
        if ev_date_str:
            try:
                ev_dt = datetime.fromisoformat(ev_date_str.replace("Z", "+00:00"))
                if abs(now_ts - ev_dt.timestamp()) > 20 * 3600:
                    continue
            except Exception:
                pass

        comps = item.get("competitions") or []
        if not comps:
            continue
        comp = comps[0]
        status_obj = comp.get("status") or {}
        st_type = status_obj.get("type") or {}
        state = str(st_type.get("state") or "")
        # Solo nos interesan partidos en juego o ya finalizados hoy
        if state not in ("in", "post"):
            continue

        competitors = comp.get("competitors") or []
        if len(competitors) < 2:
            continue
        home_c = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
        away_c = next((c for c in competitors if c.get("homeAway") == "away"), competitors[-1])
        home_name = str((home_c.get("team") or {}).get("displayName") or "")
        away_name = str((away_c.get("team") or {}).get("displayName") or "")
        home_score = str(home_c.get("score") if home_c.get("score") is not None else "0")
        away_score = str(away_c.get("score") if away_c.get("score") is not None else "0")

        short_detail = str(st_type.get("shortDetail") or "")
        clock = str(status_obj.get("displayClock") or "")
        badge = _format_status_badge(state, short_detail, clock)

        try:
            diff = abs(int(home_score) - int(away_score))
        except ValueError:
            diff = 0

        out.append(
            {
                "league": league_slug,
                "home": home_name,
                "away": away_name,
                "home_score": home_score,
                "away_score": away_score,
                "state": state,  # "in" | "post"
                "badge": badge,
                "close": state == "in" and diff <= 1,
                "diff": diff,
            }
        )
    return out


class LiveScoresCache:
    """Caché en RAM para marcadores en directo, consultados solo bajo demanda."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._league_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}

    def _get_matches_for_leagues(self, leagues: List[str], force: bool = False) -> List[Dict[str, Any]]:
        if not leagues:
            return []
        now = time.time()
        to_fetch: List[str] = []
        results: List[Dict[str, Any]] = []

        with self._lock:
            for lg in leagues:
                entry = self._league_cache.get(lg)
                if not force and entry and (now - entry[0]) < SCORES_TTL_SECONDS:
                    results.extend(entry[1])
                else:
                    to_fetch.append(lg)

        if to_fetch:
            fetched_map: Dict[str, List[Dict[str, Any]]] = {}
            with ThreadPoolExecutor(max_workers=min(4, len(to_fetch))) as pool:
                futs = {pool.submit(_fetch_league_matches, lg): lg for lg in to_fetch}
                for fut in as_completed(futs):
                    lg = futs[fut]
                    try:
                        fetched_map[lg] = fut.result()
                    except Exception as exc:
                        log.debug("No se pudo obtener marcador ESPN (%s): %s", lg, exc)
                        # Mantener último valor conocido si existe
                        with self._lock:
                            prev = self._league_cache.get(lg)
                            fetched_map[lg] = prev[1] if prev else []

            ts = time.time()
            with self._lock:
                for lg, items in fetched_map.items():
                    self._league_cache[lg] = (ts, items)
                    results.extend(items)

        return results

    def match_agenda_events(self, events: List[Dict[str, Any]], force: bool = False) -> Dict[str, Dict[str, Any]]:
        """Devuelve { event_uid: score_info } solo para partidos de hoy en juego o finalizados."""
        leagues = _infer_espn_leagues(events)
        if not leagues:
            return {}

        espn_matches = self._get_matches_for_leagues(leagues, force=force)
        if not espn_matches:
            return {}

        matched: Dict[str, Dict[str, Any]] = {}
        for ev in events:
            if ev.get("sport") != "Fútbol" or ev.get("type") != "match":
                continue
            eh = ev.get("home", "")
            ea = ev.get("away", "")
            if not eh or not ea:
                continue

            for m in espn_matches:
                normal_order = _teams_match(eh, m["home"]) and _teams_match(ea, m["away"])
                swapped_order = (not normal_order) and _teams_match(eh, m["away"]) and _teams_match(ea, m["home"])
                if normal_order or swapped_order:
                    hs = m["home_score"] if normal_order else m["away_score"]
                    as_ = m["away_score"] if normal_order else m["home_score"]
                    matched[ev["uid"]] = {
                        "home_score": hs,
                        "away_score": as_,
                        "state": m["state"],
                        "badge": m["badge"],
                        "close": m["close"],
                    }
                    break
        return matched
