"""Tests unitarios y de integración HTTP para Deco TV IPTV (solo stdlib, sin red)."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from iptv_box.channels import (
    extract_ace_id,
    load_favorites,
    normalize_base_name,
    parse_m3u,
    save_favorites,
)
from iptv_box.controller import IPTVController
from iptv_box.mpv_client import ass_escape, ass_rounded_rect, format_audio_tracks
from iptv_box.server import Handler

SAMPLE_M3U = """#EXTM3U
#EXTINF:-1 tvg-id="laliga.es" tvg-logo="https://example.com/1.png" group-title="Deportes",M+ LaLiga 1080p Opción 1
http://127.0.0.1:6878/ace/getstream?id=AABB1122
#EXTINF:-1 tvg-id="laliga.es" tvg-logo="https://example.com/1.png" group-title="Deportes",M+ LaLiga FHD Opción 2
http://127.0.0.1:6878/ace/getstream?id=CCDD3344
#EXTINF:-1 tvg-id="la1.es" group-title="TDT",La 1 HD
http://127.0.0.1:6878/ace/getstream?id=EEFF5566
"""


class _FakeSocket:
    """Socket mínimo en memoria para ejercitar Handler sin abrir puertos TCP."""

    def __init__(self, raw_request: bytes) -> None:
        self._in = io.BytesIO(raw_request)
        self._out = io.BytesIO()

    def makefile(self, mode: str, *_args, **_kwargs):
        return self._in if "r" in mode else self._out

    def sendall(self, data: bytes) -> None:
        self._out.write(data)

    @property
    def raw_response(self) -> bytes:
        return self._out.getvalue()


def _dispatch(controller: IPTVController, method: str, path: str, body: dict | None = None) -> tuple[int, dict[str, str], bytes]:
    payload = json.dumps(body).encode("utf-8") if body is not None else b""
    headers = [f"{method} {path} HTTP/1.1", "Host: localhost"]
    if body is not None:
        headers.append("Content-Type: application/json")
        headers.append(f"Content-Length: {len(payload)}")
    raw_req = ("\r\n".join(headers) + "\r\n\r\n").encode("utf-8") + payload
    sock = _FakeSocket(raw_req)
    fake_server = SimpleNamespace(controller=controller)
    Handler(sock, ("127.0.0.1", 0), fake_server)
    head, _, resp_body = sock.raw_response.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1").split("\r\n")
    status_code = int(lines[0].split()[1])
    resp_headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            resp_headers[k.strip().lower()] = v.strip()
    return status_code, resp_headers, resp_body


class TestChannels(unittest.TestCase):
    def test_normalize_base_name(self) -> None:
        self.assertEqual(normalize_base_name("M+ LaLiga 1080p Opción 1"), "m+ laliga")
        self.assertEqual(normalize_base_name("M+ LaLiga FHD (Opción 2)"), "m+ laliga")
        self.assertEqual(normalize_base_name("DAZN 1 HD ***"), "dazn 1")

    def test_extract_ace_id(self) -> None:
        self.assertEqual(
            extract_ace_id("http://127.0.0.1:6878/ace/getstream?id=AbCd1234"),
            "abcd1234",
        )
        self.assertEqual(extract_ace_id("https://stream.example/live.m3u8"), "https://stream.example/live.m3u8")

    def test_parse_m3u_and_favorites(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            m3u = Path(tmp) / "canales.m3u"
            m3u.write_text(SAMPLE_M3U, encoding="utf-8")
            channels = parse_m3u(m3u)
            self.assertEqual(len(channels), 3)
            self.assertEqual(channels[0]["id"], "aabb1122")
            self.assertEqual(channels[0]["base_key"], channels[1]["base_key"])
            self.assertEqual(channels[2]["group"], "TDT")

            fav_path = Path(tmp) / "favorites.json"
            save_favorites(fav_path, ["aabb1122", "eeff5566"])
            self.assertEqual(load_favorites(fav_path), ["aabb1122", "eeff5566"])


class TestMpvHelpers(unittest.TestCase):
    def test_format_audio_tracks(self) -> None:
        raw = [
            {"id": 1, "type": "video", "codec": "h264"},
            {"id": 1, "type": "audio", "lang": "spa", "codec": "aac", "audio-channels": 2, "selected": True},
            {"id": 2, "type": "audio", "lang": "eng", "title": "Original", "codec": "ac3", "demux-channels": "5.1"},
        ]
        tracks = format_audio_tracks(raw)
        self.assertEqual(len(tracks), 2)
        self.assertEqual(tracks[0]["label"], "Pista 1 · Español")
        self.assertEqual(tracks[0]["meta"], "AAC · stereo")
        self.assertTrue(tracks[0]["selected"])
        self.assertEqual(tracks[1]["label"], "Original (Inglés)")
        self.assertEqual(tracks[1]["meta"], "AC3 · 5.1")

    def test_ass_helpers(self) -> None:
        self.assertEqual(ass_escape(r"A\B{C}"), r"A\\B\{C\}")
        path = ass_rounded_rect(0, 0, 100, 50, 10)
        self.assertTrue(path.startswith("m 10 0"))


class TestHTTPHandlerAndController(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.m3u = Path(self.tmp.name) / "canales.m3u"
        self.m3u.write_text(SAMPLE_M3U, encoding="utf-8")
        self.fav = Path(self.tmp.name) / "favorites.json"
        self.controller = IPTVController(
            m3u_path=self.m3u,
            favorites_path=self.fav,
            start_monitor=False,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_pages_and_static_assets(self) -> None:
        status, headers, body = _dispatch(self.controller, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["content-type"])
        text = body.decode("utf-8")
        self.assertIn('/static/css/remote.css', text)
        self.assertIn('/static/js/remote.js', text)

        status, _, body = _dispatch(self.controller, "GET", "/tv")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn('/static/css/tv.css', text)
        self.assertIn('/static/js/tv.js', text)

        for asset, expected_type in (
            ("/static/css/remote.css", "text/css"),
            ("/static/js/remote.js", "application/javascript"),
            ("/static/css/tv.css", "text/css"),
            ("/static/js/tv.js", "application/javascript"),
        ):
            st, hdrs, b = _dispatch(self.controller, "GET", asset)
            self.assertEqual(st, 200, asset)
            self.assertIn(expected_type, hdrs["content-type"], asset)
            self.assertGreater(len(b), 100, asset)

    def test_path_traversal_blocked(self) -> None:
        st1, _, _ = _dispatch(self.controller, "GET", "/static/../server.py")
        self.assertEqual(st1, 404)
        st2, _, _ = _dispatch(self.controller, "GET", "/wallpapers/../../README.md")
        self.assertEqual(st2, 404)

    def test_api_channels_favorites_and_status(self) -> None:
        st, _, body = _dispatch(self.controller, "GET", "/api/channels")
        self.assertEqual(st, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(len(data["channels"]), 3)
        self.assertEqual(data["groups"], ["Deportes", "TDT"])

        st, _, body = _dispatch(self.controller, "POST", "/api/favorite", {"id": "aabb1122"})
        self.assertEqual(st, 200)
        res = json.loads(body.decode("utf-8"))
        self.assertTrue(res["favorite"])
        self.assertIn("aabb1122", res["favorites"])

        st, _, body = _dispatch(self.controller, "GET", "/api/status")
        self.assertEqual(st, 200)
        status_data = json.loads(body.decode("utf-8"))
        self.assertEqual(status_data["state"], "idle")
        self.assertEqual(status_data["channel_count"], 3)
        self.assertIn("aabb1122", status_data["favorites"])

    def test_auto_suspend_test_and_cancel(self) -> None:
        st, _, body = _dispatch(
            self.controller, "POST", "/api/auto-suspend/test", {"grace_seconds": 10, "warning_seconds": 30}
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["phase"], "grace")

        st, _, body = _dispatch(self.controller, "POST", "/api/auto-suspend/cancel", {})
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body.decode("utf-8"))["was_active"])

    def test_metrics_manifest_and_qr(self) -> None:
        st, _, body = _dispatch(self.controller, "GET", "/api/metrics")
        self.assertEqual(st, 200)
        metrics = json.loads(body.decode("utf-8"))
        self.assertIn("cpu", metrics)
        self.assertIn("ram", metrics)

        st, _, body = _dispatch(self.controller, "GET", "/manifest.json")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["short_name"], "Deco TV")

        st, hdrs, body = _dispatch(self.controller, "GET", "/api/qr.svg")
        self.assertEqual(st, 200)
        self.assertIn("image/svg+xml", hdrs["content-type"])
        self.assertIn(b"<svg", body)


if __name__ == "__main__":
    unittest.main()
