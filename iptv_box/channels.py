"""Lectura y normalización de listas M3U y persistencia de favoritos."""

from __future__ import annotations

import json
import re
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List

try:
    from config import log
except ImportError:
    from .config import log

EXTINF_ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
BASE_NAME_STRIP_RE = re.compile(
    r"\s*(?:\(?\s*opci[oó]n\s*\d+\s*\)?|\b(?:1080p|720p|4k|uhd|fhd|hd|sd)\b|\*+|\s*-\s*\d+)\s*$",
    re.IGNORECASE,
)


def normalize_base_name(name: str) -> str:
    """Normaliza el nombre de un canal eliminando sufijos de calidad/opción para agrupar duplicados."""
    prev = name.strip()
    for _ in range(4):
        cleaned = BASE_NAME_STRIP_RE.sub("", prev).strip(" -–|")
        if cleaned == prev or not cleaned:
            break
        prev = cleaned
    return prev.lower()


def extract_ace_id(url: str) -> str:
    """Extrae el identificador Ace Stream (?id=...) o devuelve la URL tal cual."""
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)
    if "id" in qs and qs["id"]:
        return qs["id"][0].strip().lower()
    return url.strip()


def parse_m3u(path: Path) -> List[Dict[str, Any]]:
    """Parsea un fichero .m3u y devuelve la lista estructurada de canales."""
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
        final_name = name or f"Canal {idx + 1}"
        channels.append(
            {
                "index": idx,
                "id": ace_id,
                "name": final_name,
                "base_key": normalize_base_name(final_name),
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


def load_favorites(path: Path) -> List[str]:
    """Carga la lista de IDs de canales favoritos desde disco."""
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [str(x) for x in data]
    except Exception as exc:
        log.warning("Error leyendo favoritos: %s", exc)
    return []


def save_favorites(path: Path, favorites: List[str]) -> None:
    """Guarda la lista de IDs de canales favoritos en JSON."""
    try:
        path.write_text(
            json.dumps(favorites, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as exc:
        log.warning("Error guardando favoritos: %s", exc)
