#!/usr/bin/env python3
"""Extractor automático de canales Ace Stream desde markellinks.app para Deco TV."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BASE_WEB_URL = "https://www.markellinks.app"
LINKS_JSON_URL = f"{BASE_WEB_URL}/assets/links.json"
PROVIDER_ORDER_URL = f"{BASE_WEB_URL}/assets/provider-order.json"
LISTA_M3U_URL = "https://listam3u.markellinks.app/lista.m3u"

OUTPUT_M3U = Path(os.environ.get("IPTV_M3U_PATH", str(Path.home() / "canales.m3u")))
ACESTREAM_HTTP_BASE = "http://127.0.0.1:6878/ace/getstream?id="

HTTP_TIMEOUT = 20
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) MarkelLinks-DecoTV-Updater/1.0"

ACESTREAM_ID_RE = re.compile(r"^[0-9a-fA-F]{40}$")
EXTINF_ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')

DEFAULT_PROVIDERS = [
    {"name": "Movistar+ LaLiga", "pattern": r"movistar laliga"},
    {"name": "DAZN LaLiga", "pattern": r"dazn laliga"},
    {"name": "Movistar+ Champions", "pattern": r"movistar liga de campeones"},
    {"name": "Canales lineales DAZN", "pattern": r"dazn [0-9]"},
    {"name": "DAZN FÓRMULA 1", "pattern": r"dazn f1"},
    {"name": "DAZN MOTOGP", "pattern": r"dazn motogp"},
    {"name": "DAZN LIGA ENDESA", "pattern": r"dazn.*liga endesa"},
    {"name": "Eurosport", "pattern": r"eurosport"},
    {"name": "LaLiga Hypermotion", "pattern": r"laliga hypermotion"},
    {"name": "Otros deportes", "pattern": r"tennis|rally|nba|ufc|bein|gol"},
    {
        "name": "Movistar+ Cine, Documentales y Series",
        "pattern": r"movistar (cine|acción|clásicos|clasicos|comedia|documentales|drama|estrenos|originales|hits|cine español|español)",
    },
    {"name": "TDT", "pattern": r"la [0-9]|antena 3|telecinco|cuatro|teledeporte"},
]

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("actualizar_canales")


@dataclass
class Channel:
    ace_id: str
    name: str
    group: str = "Otros"
    logo: str = ""
    tvg_id: str = ""


def fetch_text(url: str, timeout: int = HTTP_TIMEOUT) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Cache-Control": "no-cache",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, errors="replace")


def extract_acestream_id(raw_url: str) -> Optional[str]:
    if not raw_url:
        return None
    val = raw_url.strip()
    if val.lower().startswith("acestream://"):
        val = val[len("acestream://") :].strip()
    elif "id=" in val:
        parsed = urllib.parse.urlparse(val)
        qs = urllib.parse.parse_qs(parsed.query)
        val = (qs.get("id") or [""])[0].strip()
    val = val.split("?", 1)[0].split("#", 1)[0].strip()
    if ACESTREAM_ID_RE.match(val):
        return val.lower()
    return None


def normalize_logo_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("/"):
        return urllib.parse.urljoin(BASE_WEB_URL, url)
    return url


def clean_attr(value: str) -> str:
    return (value or "").replace('"', "'").replace("\r", " ").replace("\n", " ").strip()


def clean_title(value: str) -> str:
    return (value or "Canal sin nombre").replace("\r", " ").replace("\n", " ").strip()


def parse_remote_m3u(content: str) -> Tuple[str, List[Channel]]:
    """Parsea la lista oficial M3U de markellinks.app devolviendo (header_extm3u, canales)."""
    header = "#EXTM3U"
    channels: List[Channel] = []
    current_attrs: Dict[str, str] = {}
    current_name: Optional[str] = None

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTM3U"):
            header = line
            continue
        if line.startswith("#EXTINF:"):
            if "," in line:
                meta_part, name_part = line.split(",", 1)
            else:
                meta_part, name_part = line, ""
            current_attrs = {k.lower(): v for k, v in EXTINF_ATTR_RE.findall(meta_part)}
            current_name = clean_title(name_part)
            continue
        if line.startswith("#"):
            continue

        ace_id = extract_acestream_id(line)
        if ace_id:
            channels.append(
                Channel(
                    ace_id=ace_id,
                    name=current_name or f"Canal {ace_id[:8]}",
                    group=clean_attr(current_attrs.get("group-title", "Otros")) or "Otros",
                    logo=normalize_logo_url(current_attrs.get("tvg-logo", "")),
                    tvg_id=clean_attr(current_attrs.get("tvg-id", "")),
                )
            )
        current_attrs = {}
        current_name = None

    return header, channels


def classify_provider(title: str, tags: str, providers: List[Dict[str, str]]) -> str:
    haystack = f"{tags} {title}".lower()
    for provider in providers:
        pattern = provider.get("pattern", "")
        name = provider.get("name", "").strip()
        if not pattern or pattern == "__never_match__" or not name:
            continue
        try:
            if re.search(pattern, haystack, re.IGNORECASE):
                return name
        except re.error:
            continue
    if "movistar" in haystack or "m+" in haystack:
        return "Movistar+ Otros"
    if "dazn" in haystack:
        return "DAZN"
    return "Otros"


def fetch_channels() -> Tuple[str, List[Channel]]:
    """Obtiene y combina canales desde assets/links.json y listam3u.markellinks.app."""
    providers = DEFAULT_PROVIDERS
    try:
        loaded_providers = json.loads(fetch_text(PROVIDER_ORDER_URL))
        if isinstance(loaded_providers, list) and loaded_providers:
            providers = loaded_providers
    except Exception as exc:
        log.warning("No se pudo descargar provider-order.json (%s); usando orden por defecto.", exc)

    m3u_header = "#EXTM3U"
    m3u_channels: List[Channel] = []
    m3u_by_id: Dict[str, Channel] = {}
    try:
        m3u_text = fetch_text(LISTA_M3U_URL)
        m3u_header, m3u_channels = parse_remote_m3u(m3u_text)
        for ch in m3u_channels:
            m3u_by_id.setdefault(ch.ace_id, ch)
        log.info("Lista M3U remota obtenida: %d canales.", len(m3u_channels))
    except Exception as exc:
        log.warning("No se pudo obtener %s: %s", LISTA_M3U_URL, exc)

    web_channels: List[Channel] = []
    try:
        raw_links = json.loads(fetch_text(LINKS_JSON_URL))
        if isinstance(raw_links, list):
            for item in raw_links:
                if not isinstance(item, dict):
                    continue
                ace_id = extract_acestream_id(str(item.get("url", "")))
                if not ace_id:
                    continue
                title = clean_title(str(item.get("title", "")))
                tags = str(item.get("tags", ""))
                group = classify_provider(title, tags, providers)
                logo = normalize_logo_url(str(item.get("img", "")))
                m3u_match = m3u_by_id.get(ace_id)
                tvg_id = m3u_match.tvg_id if m3u_match else ""
                if not logo and m3u_match:
                    logo = m3u_match.logo
                web_channels.append(
                    Channel(
                        ace_id=ace_id,
                        name=title,
                        group=group,
                        logo=logo,
                        tvg_id=tvg_id,
                    )
                )
            log.info("Catálogo web links.json obtenido: %d canales.", len(web_channels))
    except Exception as exc:
        log.warning("No se pudo obtener %s: %s", LINKS_JSON_URL, exc)

    # Combinar priorizando el catálogo principal de markellinks.app y añadiendo
    # los canales adicionales únicos de lista.m3u sin duplicar Ace Stream IDs.
    merged: List[Channel] = []
    seen_ids = set()
    for ch in web_channels + m3u_channels:
        if ch.ace_id in seen_ids:
            continue
        seen_ids.add(ch.ace_id)
        merged.append(ch)

    return m3u_header, merged


def build_m3u(header: str, channels: List[Channel]) -> str:
    lines: List[str] = [header if header.startswith("#EXTM3U") else "#EXTM3U"]
    for ch in channels:
        attrs: List[str] = []
        if ch.tvg_id:
            attrs.append(f'tvg-id="{clean_attr(ch.tvg_id)}"')
        if ch.logo:
            attrs.append(f'tvg-logo="{clean_attr(ch.logo)}"')
        if ch.group:
            attrs.append(f'group-title="{clean_attr(ch.group)}"')
        attr_str = (" " + " ".join(attrs)) if attrs else ""
        lines.append(f"#EXTINF:-1{attr_str},{clean_title(ch.name)}")
        lines.append(f"{ACESTREAM_HTTP_BASE}{ch.ace_id}")
    return "\n".join(lines) + "\n"


def atomic_write(path: Path, content: str) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Descarga canales Ace Stream desde markellinks.app y genera canales.m3u."
    )
    parser.add_argument(
        "-o", "--output", type=Path, default=OUTPUT_M3U, help="Ruta del archivo M3U de salida."
    )
    parser.add_argument(
        "--no-reload", action="store_true", help=argparse.SUPPRESS
    )
    args = parser.parse_args()

    header, channels = fetch_channels()
    if not channels:
        if args.output.exists() and args.output.stat().st_size > 0:
            log.error(
                "No se extrajo ningún canal (0 resultados). Se conserva el archivo anterior %s intacto.",
                args.output,
            )
        else:
            log.error("No se extrajo ningún canal y no existe un archivo previo en %s.", args.output)
        return 1

    m3u_content = build_m3u(header, channels)
    atomic_write(args.output, m3u_content)
    log.info("Guardado %s con %d canales válidos.", args.output, len(channels))
    return 0


if __name__ == "__main__":
    sys.exit(main())
