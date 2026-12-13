"""displight_DJ1220 のコア機能テスト。"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from displight_dj1220.app import MainThreadDispatcher
from displight_dj1220.artnet import DmxState, parse_artdmx_packet
from displight_dj1220.config import (
    MAX_START_ADDRESS,
    MAX_UNIVERSE,
    AppConfig,
    load_config_with_fallback,
    load_or_create_config,
    save_config,
    validate_dmx_patch,
    validate_glow_quality,
)
from displight_dj1220.rgboct import RgbOctRenderer
from displight_dj1220.web import WebServer


def _build_artdmx_packet(universe: int, dmx_data: bytes) -> bytes:
    sub_uni = universe & 0xFF
    net = (universe >> 8) & 0x7F
    length = len(dmx_data)
    header = (
        b"Art-Net\x00"
        + bytes([0x00, 0x50])  # OpCode 0x5000 (little-endian)
        + bytes([0x00, 14])    # ProtVer 14
        + bytes([0x01, 0x00])  # Sequence, Physical
        + bytes([sub_uni, net])
        + bytes([(length >> 8) & 0xFF, length & 0xFF])
    )
    return header + dmx_data


class _StubHost:
    def __init__(
        self,
        config_path: Path,
        cfg: AppConfig,
        warning: str | None = None,
        web_write_locked: bool = False,
    ) -> None:
        self._config_path = config_path
        self._cfg = cfg
        self._warning = warning
        self._web_write_locked = web_write_locked
        self._dmx = DmxState()

    def get_config(self) -> AppConfig:
        return self._cfg

    def config_path(self) -> Path:
        return self._config_path

    def get_config_warning(self) -> str | None:
        return self._warning

    def is_web_write_locked(self) -> bool:
        return self._web_write_locked

    def update_runtime_settings(
        self,
        universe: int,
        start_address: int,
        glow_quality: str,
    ) -> AppConfig:
        u, addr = validate_dmx_patch(universe, start_address)
        glow = validate_glow_quality(glow_quality)
        self._cfg = self._cfg.with_runtime_settings(u, addr, glow)
        save_config(self._config_path, self._cfg)
        self._warning = None
        return self._cfg

    def get_dmx_state(self) -> DmxState:
        return self._dmx

    def get_receiver_status(self) -> dict[str, Any]:
        return {"running": True, "port": 6454, "bind_ip": "0.0.0.0", "error": None}


class ConfigTests(unittest.TestCase):
    def test_load_or_create_and_save_atomic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = load_or_create_config(cfg_path)
            self.assertTrue(cfg_path.exists())
            self.assertEqual(cfg.universe, 0)
            self.assertEqual(cfg.start_address, 1)
            self.assertEqual(cfg.glow_quality, "low")

            updated = cfg.with_runtime_settings(3, 100, "off")
            save_config(cfg_path, updated)
            self.assertFalse(cfg_path.with_name("config.json.tmp").exists())

            reloaded = load_or_create_config(cfg_path)
            self.assertEqual(reloaded.universe, 3)
            self.assertEqual(reloaded.start_address, 100)
            self.assertEqual(reloaded.glow_quality, "off")

    def test_load_config_with_fallback_on_broken_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text("{broken json", encoding="utf-8")

            result = load_config_with_fallback(cfg_path)
            self.assertIsNotNone(result.warning)
            self.assertTrue(result.web_write_locked)
            self.assertEqual(result.config, AppConfig())
            self.assertFalse(cfg_path.exists())
            bad_path = Path(tmp) / "config.json.bad"
            self.assertTrue(bad_path.exists())
            self.assertEqual(bad_path.read_text(encoding="utf-8"), "{broken json")

            # 再起動後も既定値上書きせず警告とロックが維持されること
            second = load_config_with_fallback(cfg_path)
            self.assertIsNotNone(second.warning)
            self.assertTrue(second.web_write_locked)
            self.assertFalse(cfg_path.exists())

    def test_load_config_with_fallback_preserves_password(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps({"web_password": "secret", "http_port": "8080"}),
                encoding="utf-8",
            )

            result = load_config_with_fallback(cfg_path)
            self.assertIsNotNone(result.warning)
            self.assertFalse(result.web_write_locked)
            self.assertEqual(result.config.web_password, "secret")
            self.assertFalse(cfg_path.exists())
            self.assertTrue((Path(tmp) / "config.json.bad").exists())

            # 再起動後も .bad からパスワードを引き継ぎ警告が消えないこと
            second = load_config_with_fallback(cfg_path)
            self.assertIsNotNone(second.warning)
            self.assertFalse(second.web_write_locked)
            self.assertEqual(second.config.web_password, "secret")

    def test_consecutive_broken_configs_keep_previous_bad_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text("{first broken", encoding="utf-8")
            load_config_with_fallback(cfg_path)

            cfg_path.write_text("{second broken", encoding="utf-8")
            load_config_with_fallback(cfg_path)

            bad_files = sorted(p.name for p in Path(tmp).glob("config.json.bad*"))
            self.assertEqual(len(bad_files), 2)
            self.assertEqual((Path(tmp) / "config.json.bad").read_text(encoding="utf-8"), "{second broken")
            archived_name = [name for name in bad_files if name != "config.json.bad"][0]
            self.assertEqual((Path(tmp) / archived_name).read_text(encoding="utf-8"), "{first broken")

    def test_validate_dmx_patch_and_glow_boundaries(self) -> None:
        self.assertEqual(validate_dmx_patch(0, 1), (0, 1))
        self.assertEqual(validate_dmx_patch(MAX_UNIVERSE, MAX_START_ADDRESS), (32767, 487))
        self.assertEqual(validate_glow_quality("HIGH"), "high")

        for bad_u, bad_addr in [
            (-1, 1),
            (MAX_UNIVERSE + 1, 1),
            (0, 0),
            (0, MAX_START_ADDRESS + 1),
            (True, 1),
            (0, False),
            ("0", 1),
        ]:
            with self.assertRaises(ValueError):
                validate_dmx_patch(bad_u, bad_addr)

        with self.assertRaises(ValueError):
            validate_glow_quality("ultra")


class ArtNetTests(unittest.TestCase):
    def test_parse_artdmx_packet(self) -> None:
        pkt = _build_artdmx_packet(0x0123, bytes([10, 20, 30, 40]))
        parsed = parse_artdmx_packet(pkt)
        self.assertEqual(parsed, (0x0123, bytes([10, 20, 30, 40])))

        self.assertIsNone(parse_artdmx_packet(b"short"))
        self.assertIsNone(parse_artdmx_packet(b"NotArt!\x00" + pkt[8:]))

        wrong_op = bytearray(pkt)
        wrong_op[8] = 0x00
        wrong_op[9] = 0x20  # ArtPoll
        self.assertIsNone(parse_artdmx_packet(bytes(wrong_op)))

    def test_dmx_state_channels_and_target_universe_stats(self) -> None:
        state = DmxState()
        initial_stats = state.get_stats(target_universe=0)
        self.assertEqual(initial_stats["since_last_ms"], -1)
        self.assertFalse(initial_stats["active"])
        self.assertFalse(initial_stats["target_universe_active"])

        # U1 だけ受信している状態で、パッチ対象 U0 を問い合わせる
        state.update_universe(1, bytes([11, 22, 33, 44]), source_ip="192.168.1.20")
        self.assertEqual(state.get_channels(1, 2, 3), [22, 33, 44])

        mismatch_stats = state.get_stats(target_universe=0)
        self.assertTrue(mismatch_stats["active"])
        self.assertFalse(mismatch_stats["target_universe_active"])
        self.assertEqual(mismatch_stats["target_universe_since_ms"], -1)
        self.assertEqual(mismatch_stats["last_universe"], 1)

        match_stats = state.get_stats(target_universe=1)
        self.assertTrue(match_stats["target_universe_active"])
        self.assertGreaterEqual(match_stats["target_universe_since_ms"], 0)


class RgbOctTests(unittest.TestCase):
    def test_strobe_glow_quality_and_geometry(self) -> None:
        renderer = RgbOctRenderer(glow_quality="low")
        self.assertEqual(renderer.glow_quality, "low")
        renderer.set_glow_quality("off")
        self.assertEqual(renderer.glow_quality, "off")
        with self.assertRaises(ValueError):
            renderer.set_glow_quality("invalid")

        self.assertTrue(renderer.is_strobe_on(0, current_time=10.0))
        self.assertTrue(renderer.is_strobe_on(1, current_time=10.0))
        self.assertFalse(renderer.is_strobe_on(1, current_time=10.6))
        self.assertEqual(renderer.rgb_to_hex((255, 16, 0)), "#ff1000")

        face_size, col_edges, row_edges, rects = renderer._fixture_geometry(1920, 1080)
        self.assertGreater(face_size, 0)
        self.assertEqual(len(col_edges), 5)
        self.assertEqual(len(row_edges), 3)
        self.assertEqual(len(rects), 8)

    def test_glow_off_renders_dim_faces(self) -> None:
        class _FakeCanvas:
            def __init__(self) -> None:
                self._next_id = 1
                self.configs: dict[int, dict[str, Any]] = {}

            def winfo_width(self) -> int:
                return 800

            def winfo_height(self) -> int:
                return 600

            def create_rectangle(self, *_args: Any, **kwargs: Any) -> int:
                item_id = self._next_id
                self._next_id += 1
                self.configs[item_id] = dict(kwargs)
                return item_id

            def coords(self, _item_id: int, *_args: Any) -> None:
                pass

            def delete(self, item_id: int) -> None:
                self.configs.pop(item_id, None)

            def tag_raise(self, _item_id: int) -> None:
                pass

            def itemconfigure(self, item_id: int, **kwargs: Any) -> None:
                self.configs.setdefault(item_id, {}).update(kwargs)

        canvas = _FakeCanvas()
        renderer = RgbOctRenderer(glow_quality="off")
        dmx = [2, 0, 0] + [0] * 21 + [255, 0]
        renderer.render(dmx, canvas)  # type: ignore[arg-type]
        self.assertEqual(canvas.configs[1]["state"], "normal")


class DispatcherTests(unittest.TestCase):
    def test_timeout_cancels_pending_task(self) -> None:
        dispatcher = MainThreadDispatcher(timeout_seconds=0.02)
        executed = False

        def slow_or_late() -> str:
            nonlocal executed
            executed = True
            return "done"

        with self.assertRaises(TimeoutError):
            dispatcher.run(slow_or_late)

        # タイムアウト後にメインループ側が drain() しても実行されないこと
        dispatcher.drain()
        self.assertFalse(executed)

    def test_normal_execution(self) -> None:
        dispatcher = MainThreadDispatcher(timeout_seconds=1.0)
        import threading

        result_holder: list[int] = []

        def worker() -> None:
            result_holder.append(dispatcher.run(lambda: 42))

        t = threading.Thread(target=worker)
        t.start()
        while t.is_alive():
            dispatcher.drain()
        t.join()
        self.assertEqual(result_holder, [42])


class WebServerTests(unittest.TestCase):
    def test_http_endpoints_and_content_type_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = AppConfig(universe=0, start_address=1, glow_quality="low", http_host="127.0.0.1", http_port=8080)
            save_config(cfg_path, cfg)

            host = _StubHost(cfg_path, cfg, warning="テスト警告")
            host.get_dmx_state().update_universe(2, bytes([123, 234]), source_ip="10.0.0.5")

            server = WebServer(host, "127.0.0.1", 0)
            server.start()
            base_url = f"http://127.0.0.1:{server.server_port}"
            try:
                with urlopen(f"{base_url}/") as resp:
                    self.assertEqual(resp.status, 200)
                    html = resp.read().decode("utf-8")
                    self.assertIn("Displight DJ1220", html)

                with urlopen(f"{base_url}/api/config") as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(body["universe"], 0)
                    self.assertEqual(body["start_address"], 1)
                    self.assertEqual(body["glow_quality"], "low")
                    self.assertEqual(body["config_warning"], "テスト警告")
                    self.assertEqual(body["channel_count"], 26)
                    self.assertEqual(body["fixed"]["http_port"], server.server_port)

                # text/plain は 415 で拒否されること
                plain_req = Request(
                    f"{base_url}/api/config",
                    data=json.dumps({"universe": 2, "start_address": 400}).encode("utf-8"),
                    headers={"Content-Type": "text/plain"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(plain_req)
                self.assertEqual(ctx.exception.code, 415)

                req = Request(
                    f"{base_url}/api/config",
                    data=json.dumps(
                        {"universe": 2, "start_address": 400, "glow_quality": "off"}
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req) as resp:
                    self.assertEqual(resp.status, 200)
                    updated = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(updated["universe"], 2)
                    self.assertEqual(updated["start_address"], 400)
                    self.assertEqual(updated["glow_quality"], "off")

                saved = load_or_create_config(cfg_path)
                self.assertEqual((saved.universe, saved.start_address, saved.glow_quality), (2, 400, "off"))
                self.assertEqual(saved.http_port, 8080)

                bad_req = Request(
                    f"{base_url}/api/config",
                    data=json.dumps({"universe": 2, "start_address": 488}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(bad_req)
                self.assertEqual(ctx.exception.code, 400)

                with urlopen(f"{base_url}/api/state?universe=2") as resp:
                    self.assertEqual(resp.status, 200)
                    state = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(state["config"]["universe"], 2)
                    self.assertEqual(state["monitor"]["universe"], 2)
                    self.assertEqual(state["monitor"]["channels"][:2], [123, 234])
                    self.assertTrue(state["artnet"]["target_universe_active"])
                    self.assertEqual(state["artnet"]["last_source_ip"], "10.0.0.5")
            finally:
                server.stop()

    def test_basic_auth_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = AppConfig(http_host="127.0.0.1", http_port=8080, web_password="secret")
            save_config(cfg_path, cfg)

            host = _StubHost(cfg_path, cfg)
            server = WebServer(host, "127.0.0.1", 0, password="secret")
            server.start()
            base_url = f"http://127.0.0.1:{server.server_port}"
            try:
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(f"{base_url}/api/config")
                self.assertEqual(ctx.exception.code, 401)

                token = base64.b64encode(b"user:secret").decode("ascii")
                authed_req = Request(
                    f"{base_url}/api/config",
                    headers={"Authorization": f"Basic {token}"},
                )
                with urlopen(authed_req) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["fixed"]["password_enabled"])
            finally:
                server.stop()

    def test_web_write_locked_rejects_post(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = AppConfig(http_host="127.0.0.1", http_port=8080)
            host = _StubHost(cfg_path, cfg, warning="破損警告", web_write_locked=True)
            server = WebServer(host, "127.0.0.1", 0)
            server.start()
            base_url = f"http://127.0.0.1:{server.server_port}"
            try:
                with urlopen(f"{base_url}/api/config") as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["web_write_locked"])

                req = Request(
                    f"{base_url}/api/config",
                    data=json.dumps({"universe": 1, "start_address": 1}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(req)
                self.assertEqual(ctx.exception.code, 403)
            finally:
                server.stop()


class CliModuleTests(unittest.TestCase):
    def test_python_m_help_works(self) -> None:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SRC_DIR)
        proc = subprocess.run(
            [sys.executable, "-m", "displight_dj1220", "--help"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("displight-dj1220", proc.stdout)
        self.assertIn("--windowed", proc.stdout)

    def test_invalid_port_exits_cleanly(self) -> None:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SRC_DIR)
        proc = subprocess.run(
            [sys.executable, "-m", "displight_dj1220", "--port", "99999"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("Traceback", proc.stderr)


if __name__ == "__main__":
    unittest.main()
