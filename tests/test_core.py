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
    validate_frost_spread,
    validate_frost_strength,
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

    def get_frost_overrides(self) -> dict[str, float | None]:
        return {"frost_strength": None, "frost_spread": None}

    def update_runtime_settings(
        self,
        universe: int,
        start_address: int,
        glow_quality: str,
        frost_strength: float,
        frost_spread: float,
    ) -> AppConfig:
        u, addr = validate_dmx_patch(universe, start_address)
        glow = validate_glow_quality(glow_quality)
        strength = validate_frost_strength(frost_strength)
        spread = validate_frost_spread(frost_spread)
        self._cfg = self._cfg.with_runtime_settings(u, addr, glow, strength, spread)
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
            self.assertEqual(cfg.glow_quality, "high")
            self.assertEqual(cfg.frost_strength, 0.45)
            self.assertEqual(cfg.frost_spread, 0.45)

            updated = cfg.with_runtime_settings(3, 100, "off", 0.5, 1.5)
            save_config(cfg_path, updated)
            self.assertFalse(cfg_path.with_name("config.json.tmp").exists())

            reloaded = load_or_create_config(cfg_path)
            self.assertEqual(reloaded.universe, 3)
            self.assertEqual(reloaded.start_address, 100)
            self.assertEqual(reloaded.glow_quality, "off")
            self.assertEqual(reloaded.frost_strength, 0.5)
            self.assertEqual(reloaded.frost_spread, 1.5)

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

        self.assertEqual(validate_frost_strength(0), 0.0)
        self.assertEqual(validate_frost_strength(2.0), 2.0)
        self.assertEqual(validate_frost_spread(0.25), 0.25)
        self.assertEqual(validate_frost_spread(2), 2.0)

        for bad_strength in (-0.1, 2.1, True, "1.0", float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                validate_frost_strength(bad_strength)

        for bad_spread in (0.2, 2.1, False, "1.0", float("nan"), float("-inf")):
            with self.assertRaises(ValueError):
                validate_frost_spread(bad_spread)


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
                self.rects: dict[int, tuple[float, ...]] = {}

            def winfo_width(self) -> int:
                return 800

            def winfo_height(self) -> int:
                return 600

            def create_rectangle(self, *args: Any, **kwargs: Any) -> int:
                item_id = self._next_id
                self._next_id += 1
                self.configs[item_id] = dict(kwargs)
                self.rects[item_id] = tuple(float(v) for v in args[:4])
                return item_id

            def create_oval(self, *args: Any, **kwargs: Any) -> int:
                item_id = self._next_id
                self._next_id += 1
                self.configs[item_id] = {**kwargs, "_kind": "oval"}
                self.rects[item_id] = tuple(float(v) for v in args[:4])
                return item_id

            def create_polygon(self, *args: Any, **kwargs: Any) -> int:
                item_id = self._next_id
                self._next_id += 1
                self.configs[item_id] = {**kwargs, "_kind": "polygon"}
                self.rects[item_id] = tuple(float(v) for v in args)
                return item_id

            def coords(self, item_id: int, *args: Any) -> None:
                if args:
                    self.rects[item_id] = tuple(float(v) for v in args)

            def delete(self, item_id: int) -> None:
                self.configs.pop(item_id, None)
                self.rects.pop(item_id, None)

            def tag_raise(self, _item_id: int) -> None:
                pass

            def create_image(self, *_args: Any, **_kwargs: Any) -> int:
                item_id = self._next_id
                self._next_id += 1
                self.configs[item_id] = dict(_kwargs)
                return item_id

            def tag_lower(self, _item_id: int) -> None:
                pass

            def itemconfigure(self, item_id: int, **kwargs: Any) -> None:
                self.configs.setdefault(item_id, {}).update(kwargs)

        canvas = _FakeCanvas()
        renderer = RgbOctRenderer(glow_quality="off")
        dmx = [2, 0, 0] + [0] * 21 + [255, 0]
        renderer.render(dmx, canvas)  # type: ignore[arg-type]
        self.assertEqual(canvas.configs[1]["state"], "normal")
        self.assertEqual(canvas.configs[1]["_kind"], "polygon")
        self.assertEqual(len(canvas.rects[1]), 72)

        # frost_strength == 0.0 でもグロー生成をスキップし、低輝度面が維持されること
        canvas2 = _FakeCanvas()
        renderer2 = RgbOctRenderer(glow_quality="high", frost_strength=0.0, frost_spread=1.5)
        self.assertEqual((renderer2.frost_strength, renderer2.frost_spread), (0.0, 1.5))
        renderer2.render(dmx, canvas2)  # type: ignore[arg-type]
        self.assertEqual(canvas2.configs[1]["state"], "normal")

        # 極小の frost_strength でも低輝度面とグローが有効になり、面ポリゴンは表示維持されること
        from unittest.mock import patch

        canvas3 = _FakeCanvas()
        renderer3 = RgbOctRenderer(glow_quality="low", frost_strength=0.1)
        with patch.object(renderer3, "_create_glow_photo", return_value="fake-photo"):
            renderer3.render(dmx, canvas3)  # type: ignore[arg-type]
        self.assertEqual(canvas3.configs[renderer3._face_ids[0]]["state"], "normal")
        self.assertEqual(canvas3.configs[renderer3._face_ids[0]]["fill"], "#020000")
        self.assertEqual(canvas3.configs[renderer3._glow_id]["state"], "normal")

        # グロー生成がフレーム間引き中でも、面の色替えは即座に追従すること
        canvas_fast = _FakeCanvas()
        renderer_fast = RgbOctRenderer(glow_quality="low", frost_strength=1.0)
        renderer_fast.COLOR_SMOOTHING_SECONDS = 0.0
        with patch.object(
            renderer_fast,
            "_create_glow_photo",
            return_value="fake-photo",
        ) as mock_glow:
            renderer_fast.render([255, 0, 0] + [0] * 21 + [255, 0], canvas_fast)  # type: ignore[arg-type]
            self.assertEqual(
                canvas_fast.configs[renderer_fast._face_ids[0]]["fill"],
                "#ff0000",
            )
            renderer_fast.render([0, 0, 255] + [0] * 21 + [255, 0], canvas_fast)  # type: ignore[arg-type]
        self.assertEqual(mock_glow.call_count, 1)
        self.assertEqual(
            canvas_fast.configs[renderer_fast._face_ids[0]]["fill"],
            "#0000ff",
        )

        # 統合 PPM グローの中心輝度一致・外周減衰・角丸・隣接赤セルの連続性を検証
        from displight_dj1220.rgboct import _GLOW_PRESETS

        renderer4 = RgbOctRenderer(glow_quality="low", frost_strength=1.0, frost_spread=1.0)
        geom4 = renderer4._fixture_geometry(800, 600)
        red_only_colors = [(255, 0, 0)] + [(0, 0, 0)] * 7
        preset = _GLOW_PRESETS["low"]
        assert preset is not None
        ppm_bytes, ppm_w, ppm_h, zoom = renderer4._build_glow_ppm_data(
            800,
            600,
            red_only_colors,
            geom4,
            preset,
        )
        self.assertEqual(len(ppm_bytes), ppm_w * ppm_h * 3)

        def pixel_at(px: int, py: int) -> tuple[int, int, int]:
            pos = (py * ppm_w + px) * 3
            return (ppm_bytes[pos], ppm_bytes[pos + 1], ppm_bytes[pos + 2])

        origin_x = (800 - ppm_w * zoom) * 0.5
        origin_y = (600 - ppm_h * zoom) * 0.5
        _, col_edges, row_edges, _ = geom4
        cell0_cx = int(((0.5 * (col_edges[0] + col_edges[1])) - origin_x) / zoom)
        cell0_cy = int(((0.5 * (row_edges[0] + row_edges[1])) - origin_y) / zoom)
        self.assertEqual(pixel_at(cell0_cx, cell0_cy), (255, 0, 0))

        # 中間輝度 (128, 0, 0) でも中心は面の色とほぼ一致（±1以内）すること
        dim_ppm, dim_w, _, dim_zoom = renderer4._build_glow_ppm_data(
            800,
            600,
            [(128, 0, 0)] + [(0, 0, 0)] * 7,
            geom4,
            preset,
        )
        dim_cx = int(((0.5 * (col_edges[0] + col_edges[1])) - (800 - dim_w * dim_zoom) * 0.5) / dim_zoom)
        dim_cy = int(((0.5 * (row_edges[0] + row_edges[1])) - (600 - (len(dim_ppm) // (dim_w * 3)) * dim_zoom) * 0.5) / dim_zoom)
        dim_pos = (dim_cy * dim_w + dim_cx) * 3
        self.assertLessEqual(abs(dim_ppm[dim_pos] - 128), 1)
        self.assertEqual((dim_ppm[dim_pos + 1], dim_ppm[dim_pos + 2]), (0, 0))

        # 左外縁を跨ぐ赤輝度は外側から中心に向けて単調増加し（±1ディザ許容）、255 に至ること
        left_reds = [pixel_at(px, cell0_cy)[0] for px in range(0, cell0_cx + 1)]
        self.assertLess(left_reds[0], 255)
        self.assertTrue(any(0 < r < 255 for r in left_reds))
        self.assertTrue(
            all(left_reds[i] <= left_reds[i + 1] + 1 for i in range(len(left_reds) - 1))
        )
        self.assertEqual(left_reds[-1], 255)

        geom_hd = renderer4._fixture_geometry(1920, 1080)
        renderer_tight = RgbOctRenderer(glow_quality="low", frost_strength=1.0, frost_spread=0.25)
        tight_ppm, tight_w, tight_h, tight_zoom = renderer_tight._build_glow_ppm_data(
            1920,
            1080,
            red_only_colors,
            geom_hd,
            preset,
        )
        tight_cy = int(((0.5 * (geom_hd[2][0] + geom_hd[2][1])) - (1080 - tight_h * tight_zoom) * 0.5) / tight_zoom)
        self.assertLess(tight_ppm[(tight_cy * tight_w) * 3], 60)

        # スロット隅（角丸の外側）が上端中央より暗い（角丸である）こと
        corner_px = int((col_edges[0] - origin_x) / zoom)
        corner_py = int((row_edges[0] - origin_y) / zoom)
        top_edge_py = int(((row_edges[0] + geom4[0] * 0.05) - origin_y) / zoom)
        self.assertLess(pixel_at(corner_px, corner_py)[0], pixel_at(cell0_cx, top_edge_py)[0])

        # 隣接する同色赤セル間でも色相が純赤のまま自然につながること
        red_pair_colors = [(255, 0, 0), (255, 0, 0)] + [(0, 0, 0)] * 6
        pair_ppm, pair_w, pair_h, pair_zoom = renderer4._build_glow_ppm_data(
            800,
            600,
            red_pair_colors,
            geom4,
            preset,
        )
        pair_ox = (800 - pair_w * pair_zoom) * 0.5
        pair_oy = (600 - pair_h * pair_zoom) * 0.5
        seam_px = int((col_edges[1] - pair_ox) / pair_zoom)
        seam_py = int(((0.5 * (row_edges[0] + row_edges[1])) - pair_oy) / pair_zoom)
        seam_pos = (seam_py * pair_w + seam_px) * 3
        self.assertGreater(pair_ppm[seam_pos], 0)
        self.assertEqual((pair_ppm[seam_pos + 1], pair_ppm[seam_pos + 2]), (0, 0))
        cell1_cx = int(((0.5 * (col_edges[1] + col_edges[2])) - pair_ox) / pair_zoom)
        cell1_pos = (seam_py * pair_w + cell1_cx) * 3
        self.assertEqual(
            (pair_ppm[cell1_pos], pair_ppm[cell1_pos + 1], pair_ppm[cell1_pos + 2]),
            (255, 0, 0),
        )

        # 全8面グレー(128,128,128)でも面と面の間が 128 を超えて過輝度にならないこと
        gray_ppm, _, _, _ = renderer4._build_glow_ppm_data(
            800,
            600,
            [(128, 128, 128)] * 8,
            geom4,
            preset,
        )
        self.assertLessEqual(max(gray_ppm), 129)

        # 全8面オレンジ(255,128,0)でも境目で黄色寄りへ色ずれしないこと
        orange_ppm, orange_w, orange_h, orange_zoom = renderer4._build_glow_ppm_data(
            800,
            600,
            [(255, 128, 0)] * 8,
            geom4,
            preset,
        )
        orange_ox = (800 - orange_w * orange_zoom) * 0.5
        orange_oy = (600 - orange_h * orange_zoom) * 0.5
        orange_px = int((col_edges[1] - orange_ox) / orange_zoom)
        orange_py = int(((0.5 * (row_edges[0] + row_edges[1])) - orange_oy) / orange_zoom)
        orange_pos = (orange_py * orange_w + orange_px) * 3
        self.assertEqual(orange_ppm[orange_pos], 255)
        self.assertLessEqual(abs(orange_ppm[orange_pos + 1] - 128), 1)
        self.assertEqual(orange_ppm[orange_pos + 2], 0)

        # 高解像度化 (low: 6000px) と 2色／8色分岐・ベース重みキャッシュ再利用を検証
        self.assertGreater(ppm_w * ppm_h, 4000)
        self.assertIsNotNone(renderer4._base_weight_key)
        base_ref = renderer4._base_weight_data
        self.assertIsNotNone(base_ref)

        two_color_colors = [(255, 0, 0)] * 4 + [(0, 0, 255)] * 4
        two_ppm, two_w, two_h, two_zoom = renderer4._build_glow_ppm_data(
            800,
            600,
            two_color_colors,
            geom4,
            preset,
        )
        self.assertEqual(len(two_ppm), two_w * two_h * 3)
        two_ox = (800 - two_w * two_zoom) * 0.5
        two_oy = (600 - two_h * two_zoom) * 0.5
        c0_x = int(((0.5 * (col_edges[0] + col_edges[1])) - two_ox) / two_zoom)
        c0_y = int(((0.5 * (row_edges[0] + row_edges[1])) - two_oy) / two_zoom)
        c4_y = int(((0.5 * (row_edges[1] + row_edges[2])) - two_oy) / two_zoom)
        c0_rgb = (
            two_ppm[(c0_y * two_w + c0_x) * 3],
            two_ppm[(c0_y * two_w + c0_x) * 3 + 1],
            two_ppm[(c0_y * two_w + c0_x) * 3 + 2],
        )
        c4_rgb = (
            two_ppm[(c4_y * two_w + c0_x) * 3],
            two_ppm[(c4_y * two_w + c0_x) * 3 + 1],
            two_ppm[(c4_y * two_w + c0_x) * 3 + 2],
        )
        self.assertGreater(c0_rgb[0], 200)
        self.assertEqual(c0_rgb[1], 0)
        self.assertGreater(c0_rgb[0], c0_rgb[2])
        self.assertGreater(c4_rgb[2], 200)
        self.assertEqual(c4_rgb[1], 0)
        self.assertGreater(c4_rgb[2], c4_rgb[0])

        eight_colors = [
            (255, 0, 0),
            (0, 255, 0),
            (0, 0, 255),
            (255, 255, 0),
            (0, 255, 255),
            (255, 0, 255),
            (255, 128, 0),
            (128, 255, 0),
        ]
        eight_ppm, eight_w, eight_h, _ = renderer4._build_glow_ppm_data(
            800,
            600,
            eight_colors,
            geom4,
            preset,
        )
        self.assertEqual(len(eight_ppm), eight_w * eight_h * 3)
        e0_rgb = (
            eight_ppm[(c0_y * eight_w + c0_x) * 3],
            eight_ppm[(c0_y * eight_w + c0_x) * 3 + 1],
            eight_ppm[(c0_y * eight_w + c0_x) * 3 + 2],
        )
        e4_rgb = (
            eight_ppm[(c4_y * eight_w + c0_x) * 3],
            eight_ppm[(c4_y * eight_w + c0_x) * 3 + 1],
            eight_ppm[(c4_y * eight_w + c0_x) * 3 + 2],
        )
        self.assertGreater(e0_rgb[0], e0_rgb[1])
        self.assertGreater(e0_rgb[0], e0_rgb[2])
        self.assertGreater(e4_rgb[1], e4_rgb[0])
        self.assertGreater(e4_rgb[2], e4_rgb[0])
        self.assertIs(renderer4._base_weight_data, base_ref)

        # 隣接セルが 1 -> 0 へ消える瞬間に隣のグローが急に明るくなる段差が出ないこと
        fade_dim_ppm, fade_w, _, _ = renderer4._build_glow_ppm_data(
            800,
            600,
            [(255, 0, 0), (1, 0, 0)] + [(0, 0, 0)] * 6,
            geom4,
            preset,
        )
        fade_zero_ppm, _, _, _ = renderer4._build_glow_ppm_data(
            800,
            600,
            [(255, 0, 0), (0, 0, 0)] + [(0, 0, 0)] * 6,
            geom4,
            preset,
        )
        fade_seam_pos = (c0_y * fade_w + int((col_edges[1] - origin_x) / zoom)) * 3
        self.assertLessEqual(abs(fade_dim_ppm[fade_seam_pos] - fade_zero_ppm[fade_seam_pos]), 2)

        # glow_quality="off" に切り替えるとグローが隠れ、面サイズが通常サイズへ戻ること
        canvas4 = _FakeCanvas()
        with patch.object(renderer4, "_create_glow_photo", return_value="fake-photo"):
            renderer4.render([255, 0, 0] + [0] * 21 + [255, 0], canvas4)  # type: ignore[arg-type]
        glow_face_xs = canvas4.rects[renderer4._face_ids[0]][0::2]
        glow_face_w = max(glow_face_xs) - min(glow_face_xs)

        renderer4.set_glow_settings("off", 1.0, 1.0)
        renderer4.render([255, 0, 0] + [0] * 21 + [255, 0], canvas4)  # type: ignore[arg-type]
        off_face_xs = canvas4.rects[renderer4._face_ids[0]][0::2]
        off_face_w = max(off_face_xs) - min(off_face_xs)

        self.assertEqual(canvas4.configs[renderer4._face_ids[0]]["state"], "normal")
        self.assertEqual(canvas4.configs[renderer4._glow_id]["state"], "hidden")
        self.assertGreater(off_face_w, glow_face_w)
        self.assertIsNone(renderer4._base_weight_key)
        self.assertIsNone(renderer4._base_weight_data)

        # tkinter が利用可能な環境では実 PhotoImage(PPM) の生成と zoom が通ること
        try:
            import tkinter as tk
        except ImportError:
            return
        try:
            root = tk.Tk()
        except tk.TclError:
            return
        try:
            root.withdraw()
            tk_canvas = tk.Canvas(root, width=800, height=600)
            renderer_tk = RgbOctRenderer(glow_quality="low", frost_strength=1.0, frost_spread=1.0)
            photo = renderer_tk._create_glow_photo(
                tk_canvas,
                800,
                600,
                red_only_colors,
                geom4,
                preset,
            )
            self.assertGreater(photo.width(), 0)
            self.assertGreater(photo.height(), 0)
        finally:
            root.destroy()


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
                    self.assertIn("input-frost-strength-num", html)
                    self.assertIn("input-frost-spread-num", html)

                with urlopen(f"{base_url}/api/config") as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(body["universe"], 0)
                    self.assertEqual(body["start_address"], 1)
                    self.assertEqual(body["glow_quality"], "low")
                    self.assertEqual(body["frost_strength"], 0.45)
                    self.assertEqual(body["frost_spread"], 0.45)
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
                        {
                            "universe": 2,
                            "start_address": 400,
                            "glow_quality": "off",
                            "frost_strength": 0.75,
                            "frost_spread": 1.25,
                        }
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
                    self.assertEqual(updated["frost_strength"], 0.75)
                    self.assertEqual(updated["frost_spread"], 1.25)

                saved = load_or_create_config(cfg_path)
                self.assertEqual(
                    (
                        saved.universe,
                        saved.start_address,
                        saved.glow_quality,
                        saved.frost_strength,
                        saved.frost_spread,
                    ),
                    (2, 400, "off", 0.75, 1.25),
                )
                self.assertEqual(saved.http_port, 8080)

                # frost_strength / frost_spread を省略した POST では現在値が維持されること
                omit_frost_req = Request(
                    f"{base_url}/api/config",
                    data=json.dumps(
                        {"universe": 2, "start_address": 120, "glow_quality": "low"}
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(omit_frost_req) as resp:
                    self.assertEqual(resp.status, 200)
                    omitted_res = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(omitted_res["universe"], 2)
                    self.assertEqual(omitted_res["start_address"], 120)
                    self.assertEqual(omitted_res["glow_quality"], "low")
                    self.assertEqual(omitted_res["frost_strength"], 0.75)
                    self.assertEqual(omitted_res["frost_spread"], 1.25)

                saved_after_omit = load_or_create_config(cfg_path)
                self.assertEqual(
                    (saved_after_omit.frost_strength, saved_after_omit.frost_spread),
                    (0.75, 1.25),
                )

                bad_frost_req = Request(
                    f"{base_url}/api/config",
                    data=json.dumps(
                        {"universe": 2, "start_address": 400, "frost_strength": 3.0}
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(bad_frost_req)
                self.assertEqual(ctx.exception.code, 400)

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
                    self.assertEqual(state["config"]["frost_strength"], 0.75)
                    self.assertEqual(state["config"]["frost_spread"], 1.25)
                    self.assertEqual(state["cli_overrides"], {"frost_strength": None, "frost_spread": None})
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
        self.assertIn("--frost-strength", proc.stdout)
        self.assertIn("--frost-spread", proc.stdout)

    def test_invalid_port_exits_cleanly(self) -> None:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SRC_DIR)
        for bad_args in (
            ["--port", "99999"],
            ["--frost-strength", "-0.1"],
            ["--frost-spread", "0.1"],
        ):
            proc = subprocess.run(
                [sys.executable, "-m", "displight_dj1220", *bad_args],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertNotIn("Traceback", proc.stderr)

    def test_build_pyz_and_packaging_files(self) -> None:
        import importlib.util

        repo_root = Path(__file__).resolve().parents[1]
        build_pyz_script = repo_root / "scripts" / "build_pyz.py"
        spec_file = repo_root / "displight-dj1220.spec"
        build_pi_script = repo_root / "scripts" / "build_pi.sh"

        self.assertTrue(build_pyz_script.is_file())
        self.assertTrue(spec_file.is_file())
        self.assertTrue(build_pi_script.is_file())
        self.assertNotIn(b"\r", build_pi_script.read_bytes())

        spec = importlib.util.spec_from_file_location("build_pyz", build_pyz_script)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        with tempfile.TemporaryDirectory() as tmp:
            pyz_path = Path(tmp) / "displight-dj1220.pyz"
            built = module.build_pyz(pyz_path)
            self.assertEqual(built, pyz_path)
            self.assertTrue(pyz_path.is_file())

            clean_env = os.environ.copy()
            clean_env.pop("PYTHONPATH", None)

            help_proc = subprocess.run(
                [sys.executable, str(pyz_path), "--help"],
                capture_output=True,
                text=True,
                env=clean_env,
                check=False,
            )
            self.assertEqual(help_proc.returncode, 0, msg=help_proc.stderr)
            self.assertIn("displight-dj1220", help_proc.stdout)

            html_env = clean_env.copy()
            html_env["PYTHONPATH"] = str(pyz_path)
            html_proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import displight_dj1220.web as w; "
                        "assert b'Displight DJ1220' in w.INDEX_HTML_BYTES"
                    ),
                ],
                capture_output=True,
                text=True,
                env=html_env,
                check=False,
            )
            self.assertEqual(html_proc.returncode, 0, msg=html_proc.stderr)


class AppOverrideTests(unittest.TestCase):
    class _DummyArtNetReceiver:
        def __init__(
            self,
            _dmx_state: Any,
            port: int = 6454,
            bind_ip: str = "0.0.0.0",
        ) -> None:
            self.port = port
            self.bind_ip = bind_ip

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def status(self) -> dict[str, Any]:
            return {
                "running": False,
                "port": self.port,
                "bind_ip": self.bind_ip,
                "error": None,
            }

    def test_cli_frost_override_not_saved_to_config_json(self) -> None:
        import threading
        from unittest.mock import patch

        from displight_dj1220.app import DisplightDJ1220App

        class _DummyWidget:
            def __getattr__(self, _name: str) -> Any:
                return lambda *_args, **_kwargs: None

        class _DummyTkModule:
            class TclError(Exception):
                pass

            @staticmethod
            def Tk() -> _DummyWidget:
                return _DummyWidget()

            @staticmethod
            def Canvas(*_args: Any, **_kwargs: Any) -> _DummyWidget:
                return _DummyWidget()

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = AppConfig(
                universe=0,
                start_address=1,
                glow_quality="low",
                frost_strength=1.0,
                frost_spread=1.0,
                http_host="127.0.0.1",
                http_port=8080,
            )
            save_config(cfg_path, cfg)

            with (
                patch("displight_dj1220.app._import_tkinter", return_value=_DummyTkModule),
                patch("displight_dj1220.app.ArtNetReceiver", self._DummyArtNetReceiver),
            ):
                app = DisplightDJ1220App(
                    config_path=cfg_path,
                    config=cfg,
                    fullscreen=False,
                    http_port_override=0,
                    frost_strength_override=0.4,
                    frost_spread_override=None,
                )
                try:
                    self.assertEqual(app.renderer.frost_strength, 0.4)
                    self.assertEqual(
                        app.get_frost_overrides(),
                        {"frost_strength": 0.4, "frost_spread": None},
                    )

                    updated_holder: list[AppConfig] = []

                    def worker() -> None:
                        updated_holder.append(
                            app.update_runtime_settings(3, 50, "high", 0.4, 1.3)
                        )

                    t = threading.Thread(target=worker)
                    t.start()
                    while t.is_alive():
                        app._dispatcher.drain()
                    t.join()

                    saved = load_or_create_config(cfg_path)
                    self.assertEqual(saved.universe, 3)
                    self.assertEqual(saved.start_address, 50)
                    self.assertEqual(saved.glow_quality, "high")
                    # CLI 上書き中の frost_strength は config.json に保存されないこと
                    self.assertEqual(saved.frost_strength, 1.0)
                    # 上書きされていない frost_spread は保存されること
                    self.assertEqual(saved.frost_spread, 1.3)
                    # 描画側の実効値は引き続き CLI 上書き値が使われること
                    self.assertEqual(app.renderer.frost_strength, 0.4)
                    self.assertEqual(app.renderer.frost_spread, 1.3)
                finally:
                    app.close()

    def test_frost_off_unchanged_save_and_tick_resilience(self) -> None:
        import threading
        from unittest.mock import patch

        from displight_dj1220.app import DisplightDJ1220App

        class _DummyWidget:
            def __init__(self) -> None:
                self.after_calls = 0

            def winfo_exists(self) -> bool:
                return True

            def winfo_width(self) -> int:
                return 800

            def winfo_height(self) -> int:
                return 600

            def after(self, _ms: int, _fn: Any) -> str:
                self.after_calls += 1
                return "after-id"

            def __getattr__(self, _name: str) -> Any:
                return lambda *_args, **_kwargs: None

        class _DummyTkModule:
            class TclError(Exception):
                pass

            @staticmethod
            def Tk() -> _DummyWidget:
                return _DummyWidget()

            @staticmethod
            def Canvas(*_args: Any, **_kwargs: Any) -> _DummyWidget:
                return _DummyWidget()

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = AppConfig(
                universe=0,
                start_address=1,
                glow_quality="low",
                frost_strength=1.0,
                frost_spread=1.0,
                http_host="127.0.0.1",
                http_port=8080,
            )
            save_config(cfg_path, cfg)

            with (
                patch("displight_dj1220.app._import_tkinter", return_value=_DummyTkModule),
                patch("displight_dj1220.app.ArtNetReceiver", self._DummyArtNetReceiver),
            ):
                app = DisplightDJ1220App(
                    config_path=cfg_path,
                    config=cfg,
                    fullscreen=False,
                    http_port_override=0,
                )
                try:
                    # 描画中に同じ例外が連続してもログ出力が 1 回へ間引きされ、traceback 付き・回復でリセットされること
                    import contextlib
                    import io

                    with patch.object(
                        app.renderer, "_create_glow_photo", return_value="fake-photo"
                    ):
                        before_afters = app.root.after_calls
                        err_buf = io.StringIO()
                        with (
                            contextlib.redirect_stderr(err_buf),
                            patch.object(app.renderer, "render", side_effect=RuntimeError("boom")),
                        ):
                            for _ in range(5):
                                app._tick()
                        stderr_text = err_buf.getvalue()
                        self.assertEqual(stderr_text.count("描画エラー: boom"), 1)
                        self.assertIn("Traceback", stderr_text)
                        self.assertEqual(app._suppressed_render_errors, 4)
                        self.assertEqual(app.root.after_calls, before_afters + 5)

                        # 通常描画に戻ったらエラー状態と省略カウントがリセットされること
                        app._tick()
                        self.assertEqual(app._suppressed_render_errors, 0)
                        self.assertIsNone(app._last_render_error_key)

                        def save_via_tick(glow: str) -> AppConfig:
                            result: list[AppConfig] = []

                            def worker() -> None:
                                result.append(app.update_runtime_settings(0, 1, glow, 1.0, 1.0))

                            t = threading.Thread(target=worker)
                            t.start()
                            while t.is_alive():
                                app._tick()
                            t.join()
                            return result[0]

                        # off へ切り替えた後、設定を変更せず再保存してもタイムアウトせず完了すること
                        first = save_via_tick("off")
                        self.assertEqual(first.glow_quality, "off")
                        second = save_via_tick("off")
                        self.assertEqual(second.glow_quality, "off")
                finally:
                    app.close()


if __name__ == "__main__":
    unittest.main()
