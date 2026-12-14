"""RGB OCT (26ch) 仮想照明の描画ロジック。"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import tkinter as tk

from .config import (
    DEFAULT_FROST_SPREAD,
    DEFAULT_FROST_STRENGTH,
    DEFAULT_GLOW_QUALITY,
    RGB_OCT_CHANNEL_COUNT,
    validate_frost_spread,
    validate_frost_strength,
    validate_glow_quality,
)


@dataclass(frozen=True)
class GlowPreset:
    """グロー描画の負荷プリセット。"""

    max_pixels: int
    min_zoom: int
    update_interval: float


_GLOW_PRESETS: dict[str, GlowPreset | None] = {
    "off": None,
    "low": GlowPreset(max_pixels=6000, min_zoom=3, update_interval=1.0 / 20.0),
    "high": GlowPreset(max_pixels=16000, min_zoom=2, update_interval=1.0 / 30.0),
}


def _build_srgb_to_linear_lut() -> tuple[float, ...]:
    """0～255 の sRGB 値を 0.0～1.0 のリニア輝度へ変換する LUT を作成する。"""
    return tuple((value / 255.0) ** 2.2 for value in range(256))


def _build_linear_to_srgb_lut(
    max_linear: float = 1.0,
    steps: int = 2048,
) -> tuple[float, ...]:
    """リニア輝度を sRGB (0.0～255.0) へ変換する LUT を作成する。"""
    lut: list[float] = []
    for index in range(steps):
        linear = (index / (steps - 1)) * max_linear
        mapped = 1.0 if linear >= 1.0 else linear
        srgb = (mapped ** (1.0 / 2.2)) * 255.0
        lut.append(min(255.0, max(0.0, srgb)))
    return tuple(lut)


_SRGB_TO_LINEAR = _build_srgb_to_linear_lut()
_LINEAR_MAX = 1.0
_LINEAR_LUT_STEPS = 2048
_LINEAR_TO_SRGB = _build_linear_to_srgb_lut(
    max_linear=_LINEAR_MAX,
    steps=_LINEAR_LUT_STEPS,
)
_LINEAR_TO_LUT_INDEX = (_LINEAR_LUT_STEPS - 1) / _LINEAR_MAX

# 4x4 Bayer ディザ行列（暗部グラデーションのバンディング防止用）
_BAYER_4X4: tuple[tuple[float, ...], ...] = (
    (-0.46875, 0.03125, -0.34375, 0.15625),
    (0.28125, -0.21875, 0.40625, -0.09375),
    (-0.28125, 0.21875, -0.40625, 0.09375),
    (0.46875, -0.03125, 0.34375, -0.15625),
)


def _build_bayer_u8_luts(
    linear_lut: tuple[float, ...],
    bayer: tuple[tuple[float, ...], ...],
) -> tuple[tuple[bytes, ...], ...]:
    """4x4 Bayer ディザと 0～255 クランプを焼き込んだ LUT を作成する。"""
    pad = bytes((255, 255, 255, 255))
    rows: list[tuple[bytes, ...]] = []
    for bayer_row in bayer:
        cols: list[bytes] = []
        for dither in bayer_row:
            table = bytearray(len(linear_lut))
            for idx, val in enumerate(linear_lut):
                out = int(val + dither + 0.5)
                table[idx] = 0 if out < 0 else (255 if out > 255 else out)
            cols.append(bytes(table) + pad)
        rows.append(tuple(cols))
    return tuple(rows)


_BAYER_LINEAR_U8 = _build_bayer_u8_luts(_LINEAR_TO_SRGB, _BAYER_4X4)


class RgbOctRenderer:
    """
    周囲への自然な散乱光（フロスト）表現を備えた 8 分割 RGB 仮想照明描画クラス。

    CH1～24: 8 セグメントの RGB（左上から右下順）
    CH25: Master Dimmer
    CH26: Strobe (0=常時点灯, 1～255=1～20Hz)
    """

    CHANNEL_COUNT = RGB_OCT_CHANNEL_COUNT
    MIN_STROBE_HZ = 1.0
    MAX_STROBE_HZ = 20.0
    STROBE_DUTY = 0.5

    NEAR_SIGMA_RATIO = 0.28
    NEAR_STRENGTH = 0.42
    FAR_SIGMA_RATIO = 0.62
    FAR_STRENGTH = 0.14
    GLOW_PADDING_RATIO = 2.30

    SQUARE_HALF_RATIO = 0.48
    WASHER_CORE_HALF_RATIO = 0.30
    CORNER_RADIUS_RATIO = 0.36
    WASHER_CORE_SIGMA_RATIO = 0.24
    WASHER_BLOOM_SIGMA_RATIO = 0.40
    BLUR_MIN_PX = 1.0

    COLOR_SMOOTHING_SECONDS = 0.045

    def __init__(
        self,
        glow_quality: str = DEFAULT_GLOW_QUALITY,
        frost_strength: float = DEFAULT_FROST_STRENGTH,
        frost_spread: float = DEFAULT_FROST_SPREAD,
    ) -> None:
        self._glow_quality = validate_glow_quality(glow_quality)
        self._frost_strength = validate_frost_strength(frost_strength)
        self._frost_spread = validate_frost_spread(frost_spread)
        self._strobe_started_at: float | None = None
        self._previous_strobe = 0
        self._current_colors: list[list[float]] | None = None
        self._last_frame_time: float | None = None

        self._photo: tk.PhotoImage | None = None
        self._glow_id: int | None = None
        self._face_ids: list[int] = []
        self._solid_face_cache: list[tuple[str, str]] = []
        self._last_glow_time = 0.0
        self._last_glow_key: tuple[tuple[int, int, int], ...] | None = None
        self._geometry_key: tuple[int, int, float] | None = None
        self._base_weight_key: tuple[int, int, int, int, float, float] | None = None
        self._base_weight_data: tuple[
            int,
            int,
            int,
            tuple[tuple[float, ...], ...],
            tuple[float, ...],
            tuple[int, ...],
        ] | None = None

    @property
    def glow_quality(self) -> str:
        return self._glow_quality

    @property
    def frost_strength(self) -> float:
        return self._frost_strength

    @property
    def frost_spread(self) -> float:
        return self._frost_spread

    def set_glow_settings(
        self,
        glow_quality: str,
        frost_strength: float,
        frost_spread: float,
    ) -> None:
        """グロー描画品質とフロスト強さ・広がりを切り替える。"""
        normalized_quality = validate_glow_quality(glow_quality)
        normalized_strength = validate_frost_strength(frost_strength)
        normalized_spread = validate_frost_spread(frost_spread)
        if (
            normalized_quality == self._glow_quality
            and normalized_strength == self._frost_strength
            and normalized_spread == self._frost_spread
        ):
            return
        self._glow_quality = normalized_quality
        self._frost_strength = normalized_strength
        self._frost_spread = normalized_spread
        self._last_glow_key = None
        self._last_glow_time = 0.0
        self._base_weight_key = None
        self._base_weight_data = None

    def set_glow_quality(self, glow_quality: str) -> None:
        """グロー描画品質を切り替える。"""
        self.set_glow_settings(glow_quality, self._frost_strength, self._frost_spread)

    def on_create(self, canvas: tk.Canvas) -> None:
        """描画キャンバスを初期化する。"""
        canvas.configure(background="#000000")

    def render(self, data: list[int], canvas: tk.Canvas) -> None:
        """26ch の DMX データを基に 8 セグメントと周囲の散乱光を描画する。"""
        if len(data) < self.CHANNEL_COUNT:
            return

        now = time.monotonic()
        master = data[24]
        strobe = data[25]

        target_colors = [
            [
                data[3 * index] * master / 255.0,
                data[3 * index + 1] * master / 255.0,
                data[3 * index + 2] * master / 255.0,
            ]
            for index in range(8)
        ]

        colors = self._smooth_colors(target_colors, now)
        strobe_on = self.is_strobe_on(strobe, now)

        width = max(1, canvas.winfo_width())
        height = max(1, canvas.winfo_height())
        geometry = self._fixture_geometry(width, height)

        preset = _GLOW_PRESETS[self._glow_quality]
        glow_enabled = preset is not None and self._frost_strength > 0.0
        half_extent = self._face_half_extent(geometry[0], glow_enabled)

        geometry_key = (width, height, round(half_extent, 2))
        if self._geometry_key != geometry_key:
            self._create_or_reposition_faces(canvas, geometry, half_extent)
            self._geometry_key = geometry_key
            self._last_glow_key = None
            self._last_glow_time = 0.0

        self._render_solid_faces(canvas, colors, strobe_on)

        if not glow_enabled:
            if self._glow_id is not None:
                canvas.itemconfigure(self._glow_id, image="", state="hidden")
            self._photo = None
            return

        has_light = any(channel > 0 for rgb in colors for channel in rgb)
        glow_visible = strobe_on and has_light

        if glow_visible:
            glow_due = now - self._last_glow_time >= preset.update_interval
            if glow_due and self._last_glow_key != tuple(colors):
                photo = self._create_glow_photo(
                    canvas=canvas,
                    width=width,
                    height=height,
                    colors=colors,
                    geometry=geometry,
                    preset=preset,
                )
                if self._glow_id is None:
                    self._glow_id = canvas.create_image(
                        width / 2,
                        height / 2,
                        image=photo,
                    )
                else:
                    canvas.coords(self._glow_id, width / 2, height / 2)
                    canvas.itemconfigure(self._glow_id, image=photo)

                canvas.tag_lower(self._glow_id)
                self._photo = photo
                self._last_glow_key = tuple(colors)
                self._last_glow_time = now

        if self._glow_id is not None:
            canvas.itemconfigure(
                self._glow_id,
                state="normal" if glow_visible else "hidden",
            )

    def _smooth_colors(
        self,
        target_colors: list[list[float]],
        now: float,
    ) -> list[tuple[int, int, int]]:
        if self._current_colors is None:
            self._current_colors = [color.copy() for color in target_colors]
            self._last_frame_time = now
        else:
            dt = max(0.0, now - (self._last_frame_time or now))
            self._last_frame_time = now

            if self.COLOR_SMOOTHING_SECONDS <= 0.0:
                alpha = 1.0
            else:
                alpha = 1.0 - math.exp(-dt / self.COLOR_SMOOTHING_SECONDS)

            for current, target in zip(self._current_colors, target_colors):
                for channel in range(3):
                    current[channel] += (target[channel] - current[channel]) * alpha

        return [
            (
                max(0, min(255, round(color[0]))),
                max(0, min(255, round(color[1]))),
                max(0, min(255, round(color[2]))),
            )
            for color in self._current_colors
        ]

    @staticmethod
    def _fixture_geometry(
        width: int,
        height: int,
    ) -> tuple[float, list[float], list[float], list[tuple[float, float, float, float]]]:
        horizontal_margin = width / 24
        face_size = (width - horizontal_margin * 2) / 4

        max_fixture_height = height * 0.92
        if face_size * 2 > max_fixture_height:
            face_size = max_fixture_height / 2

        fixture_width = face_size * 4
        fixture_height = face_size * 2
        start_x = (width - fixture_width) / 2
        start_y = (height - fixture_height) / 2

        col_edges = [start_x + col * face_size for col in range(5)]
        row_edges = [start_y + row * face_size for row in range(3)]

        rectangles: list[tuple[float, float, float, float]] = []
        for row in range(2):
            for col in range(4):
                rectangles.append(
                    (
                        col_edges[col],
                        row_edges[row],
                        col_edges[col + 1],
                        row_edges[row + 1],
                    )
                )

        return face_size, col_edges, row_edges, rectangles

    def _face_half_extent(self, face_size: float, glow_enabled: bool) -> float:
        if not glow_enabled:
            return face_size * self.SQUARE_HALF_RATIO
        frost_t = min(1.0, self._frost_strength)
        ratio = self.SQUARE_HALF_RATIO - (
            self.SQUARE_HALF_RATIO - self.WASHER_CORE_HALF_RATIO
        ) * frost_t
        return face_size * ratio

    def _rounded_square_points(
        self,
        rectangles: list[tuple[float, float, float, float]],
        half_extent: float,
    ) -> list[list[float]]:
        radius = half_extent * self.CORNER_RADIUS_RATIO
        arc_steps = 8
        half_pi = math.pi * 0.5
        polygons: list[list[float]] = []

        for x0, y0, x1, y1 in rectangles:
            cx = 0.5 * (x0 + x1)
            cy = 0.5 * (y0 + y1)
            sx0 = cx - half_extent
            sy0 = cy - half_extent
            sx1 = cx + half_extent
            sy1 = cy + half_extent
            pts: list[float] = []

            for step in range(arc_steps + 1):
                angle = (half_pi * step) / arc_steps
                pts.extend((sx0 + radius - radius * math.cos(angle), sy0 + radius - radius * math.sin(angle)))
            for step in range(arc_steps + 1):
                angle = (half_pi * step) / arc_steps
                pts.extend((sx1 - radius + radius * math.sin(angle), sy0 + radius - radius * math.cos(angle)))
            for step in range(arc_steps + 1):
                angle = (half_pi * step) / arc_steps
                pts.extend((sx1 - radius + radius * math.cos(angle), sy1 - radius + radius * math.sin(angle)))
            for step in range(arc_steps + 1):
                angle = (half_pi * step) / arc_steps
                pts.extend((sx0 + radius - radius * math.sin(angle), sy1 - radius + radius * math.cos(angle)))

            polygons.append(pts)

        return polygons

    def _create_or_reposition_faces(
        self,
        canvas: tk.Canvas,
        geometry: tuple[float, list[float], list[float], list[tuple[float, float, float, float]]],
        half_extent: float,
    ) -> None:
        _, _, _, rectangles = geometry
        polygons = self._rounded_square_points(rectangles, half_extent)

        if len(self._face_ids) != 8:
            for face_id in self._face_ids:
                canvas.delete(face_id)

            self._face_ids = [
                canvas.create_polygon(*pts, fill="black", outline="")
                for pts in polygons
            ]
            self._solid_face_cache = [("normal", "#000000") for _ in self._face_ids]
        else:
            for face_id, pts in zip(self._face_ids, polygons):
                canvas.coords(face_id, *pts)

        for face_id in self._face_ids:
            canvas.tag_raise(face_id)

    def _render_solid_faces(
        self,
        canvas: tk.Canvas,
        colors: list[tuple[int, int, int]],
        strobe_on: bool,
    ) -> None:
        if len(self._solid_face_cache) != len(self._face_ids):
            self._solid_face_cache = [("", "") for _ in self._face_ids]

        for index, (face_id, rgb) in enumerate(zip(self._face_ids, colors)):
            state = "normal" if (strobe_on and max(rgb) > 0) else "hidden"
            fill = self.rgb_to_hex(rgb)
            cached = (state, fill)
            if self._solid_face_cache[index] != cached:
                canvas.itemconfigure(face_id, fill=fill, state=state)
                self._solid_face_cache[index] = cached

    @staticmethod
    def _taper_factors(
        coords: list[float],
        inner_min: float,
        inner_max: float,
        padding: float,
    ) -> list[float]:
        fade_start = padding * 0.65
        fade_span = max(1.0, padding - fade_start)
        factors: list[float] = []

        for pos in coords:
            dist = max(inner_min - pos, 0.0, pos - inner_max)
            if dist <= fade_start:
                factors.append(1.0)
            else:
                t = min(1.0, (dist - fade_start) / fade_span)
                factors.append(1.0 - t * t * (3.0 - 2.0 * t))

        return factors

    def _get_base_weight_data(
        self,
        width: int,
        height: int,
        geometry: tuple[float, list[float], list[float], list[tuple[float, float, float, float]]],
        preset: GlowPreset,
    ) -> tuple[
        int,
        int,
        int,
        tuple[tuple[float, ...], ...],
        tuple[float, ...],
        tuple[int, ...],
    ]:
        """画面サイズ・プリセット・フロスト設定ごとの各セル重みとスケール済みテーパーをキャッシュ生成する。"""
        key = (
            width,
            height,
            preset.max_pixels,
            preset.min_zoom,
            self._frost_strength,
            self._frost_spread,
        )
        if self._base_weight_key == key and self._base_weight_data is not None:
            return self._base_weight_data

        face_size, col_edges, row_edges, _ = geometry

        padding = face_size * self.GLOW_PADDING_RATIO * self._frost_spread
        box_w = min(float(width), (col_edges[4] - col_edges[0]) + padding * 2.0)
        box_h = min(float(height), (row_edges[2] - row_edges[0]) + padding * 2.0)

        zoom = preset.min_zoom
        while math.ceil(box_w / zoom) * math.ceil(box_h / zoom) > preset.max_pixels:
            zoom += 1

        render_width = max(1, math.ceil(box_w / zoom))
        render_height = max(1, math.ceil(box_h / zoom))

        origin_x = (width - render_width * zoom) * 0.5
        origin_y = (height - render_height * zoom) * 0.5

        xs = [origin_x + (px + 0.5) * zoom for px in range(render_width)]
        ys = [origin_y + (py + 0.5) * zoom for py in range(render_height)]

        frost_t = min(1.0, self._frost_strength)
        spread = min(1.5, self._frost_spread)
        half_extent = self._face_half_extent(face_size, glow_enabled=True)
        radius = half_extent * self.CORNER_RADIUS_RATIO
        inner_half = half_extent - radius

        core_sigma = max(
            self.BLUR_MIN_PX,
            face_size * self.WASHER_CORE_SIGMA_RATIO * spread * frost_t,
        )
        bloom_sigma = max(
            self.BLUR_MIN_PX,
            face_size * self.WASHER_BLOOM_SIGMA_RATIO * spread * frost_t,
        )
        near_sigma = max(1.0, face_size * self.NEAR_SIGMA_RATIO * self._frost_spread)
        far_sigma = max(1.0, face_size * self.FAR_SIGMA_RATIO * self._frost_spread)
        near_strength = self.NEAR_STRENGTH * self._frost_strength
        far_strength = self.FAR_STRENGTH * self._frost_strength

        max_glow_dist = radius + max(bloom_sigma, near_sigma, far_sigma) * 4.0
        max_dist2 = max_glow_dist * max_glow_dist
        lut_steps = 2048
        max_lut_idx = lut_steps - 1
        dist2_to_idx = max_lut_idx / max_dist2
        inv_two_core2 = -0.5 / (core_sigma * core_sigma)
        inv_two_bloom2 = -0.5 / (bloom_sigma * bloom_sigma)
        inv_two_near2 = -0.5 / (near_sigma * near_sigma)
        inv_two_far2 = -0.5 / (far_sigma * far_sigma)

        glow_lut: list[float] = []
        for index in range(lut_steps):
            dist = math.sqrt((index / max_lut_idx) * max_dist2)
            edge_dist = dist - radius
            if edge_dist <= 0.0:
                glow_lut.append(1.0)
            else:
                edge_d2 = edge_dist * edge_dist
                washer_w = (
                    0.62 * math.exp(edge_d2 * inv_two_core2)
                    + 0.38 * math.exp(edge_d2 * inv_two_bloom2)
                )
                scatter_w = (
                    near_strength * math.exp(edge_d2 * inv_two_near2)
                    + far_strength * math.exp(edge_d2 * inv_two_far2)
                )
                if scatter_w > 1.0:
                    scatter_w = 1.0
                glow_lut.append(washer_w + (1.0 - washer_w) * scatter_w)
        glow_lut_tuple = tuple(glow_lut)

        taper_x = self._taper_factors(xs, col_edges[0], col_edges[4], padding)
        taper_y = self._taper_factors(ys, row_edges[0], row_edges[2], padding)

        cxs = [0.5 * (col_edges[col] + col_edges[col + 1]) for col in range(4)]
        cys = [0.5 * (row_edges[row] + row_edges[row + 1]) for row in range(2)]
        col_dx_idx = [
            tuple(
                min(
                    lut_steps,
                    int((dx * dx) * dist2_to_idx) if (dx := abs(x_pos - cx) - inner_half) > 0.0 else 0,
                )
                for x_pos in xs
            )
            for cx in cxs
        ]

        total_pixels = render_width * render_height
        cell_bufs = [[0.0] * total_pixels for _ in range(8)]
        taper_scaled_buf = [0.0] * total_pixels
        row_masks = [0] * render_height
        scale_lut = _LINEAR_TO_LUT_INDEX

        pos = 0
        for py, y_pos in enumerate(ys):
            ty = taper_y[py]
            row_dx_dy: list[tuple[int, tuple[int, ...], int]] = []
            row_mask = 0
            if ty > 0.0:
                for cell_idx in range(8):
                    cy = cys[cell_idx // 4]
                    dy_abs = abs(y_pos - cy) - inner_half
                    dy_idx = int((dy_abs * dy_abs) * dist2_to_idx) if dy_abs > 0.0 else 0
                    if dy_idx < lut_steps:
                        row_dx_dy.append((cell_idx, col_dx_idx[cell_idx % 4], dy_idx))
                        row_mask |= 1 << cell_idx
            row_masks[py] = row_mask

            for px in range(render_width):
                tx_val = taper_x[px]
                taper = tx_val * ty if tx_val > 0.0 and ty > 0.0 else 0.0
                taper_scaled_buf[pos] = taper * scale_lut
                if taper > 0.0:
                    for cell_idx, dx_row, dy_idx in row_dx_dy:
                        idx = dx_row[px] + dy_idx
                        if idx < lut_steps:
                            cell_bufs[cell_idx][pos] = glow_lut_tuple[idx]
                pos += 1

        data = (
            render_width,
            render_height,
            zoom,
            tuple(tuple(buf) for buf in cell_bufs),
            tuple(taper_scaled_buf),
            tuple(row_masks),
        )
        self._base_weight_key = key
        self._base_weight_data = data
        return data

    def _build_glow_ppm_data(
        self,
        width: int,
        height: int,
        colors: list[tuple[int, int, int]],
        geometry: tuple[float, list[float], list[float], list[tuple[float, float, float, float]]],
        preset: GlowPreset,
    ) -> tuple[bytes, int, int, int]:
        """角丸正方形ウォッシャーのぼかしと背面散乱光を 1 枚の RGB ピクセル列へ統合生成する。"""
        render_width, render_height, zoom, cell_weights, taper_scaled, row_masks = (
            self._get_base_weight_data(width, height, geometry, preset)
        )

        srgb_to_lin = _SRGB_TO_LINEAR
        active_raw: list[tuple[int, float, float, float, float]] = []
        max_cell_lum = 0.0
        for idx, (r, g, b) in enumerate(colors):
            if r <= 0 and g <= 0 and b <= 0:
                continue
            lr = srgb_to_lin[r]
            lg = srgb_to_lin[g]
            lb = srgb_to_lin[b]
            lum = lr if lr >= lg else lg
            if lb > lum:
                lum = lb
            if lum > max_cell_lum:
                max_cell_lum = lum
            active_raw.append((idx, lr, lg, lb, lum))

        if not active_raw:
            return bytes(render_width * render_height * 3), render_width, render_height, zoom

        bayer_u8 = _BAYER_LINEAR_U8
        pixels = bytearray(render_width * render_height * 3)
        pos = 0
        offset = 0

        first_rgb = (active_raw[0][1], active_raw[0][2], active_raw[0][3])
        if all((lr, lg, lb) == first_rgb for _, lr, lg, lb, _ in active_raw):
            lr, lg, lb = first_rgb
            active_cells = [(idx, cell_weights[idx]) for idx, _, _, _, _ in active_raw]
            if len(active_cells) == 1:
                cell_bit = 1 << active_cells[0][0]
                cw0 = active_cells[0][1]
                for py in range(render_height):
                    if not (row_masks[py] & cell_bit):
                        pos += render_width
                        offset += render_width * 3
                        continue
                    bayer_row = bayer_u8[py & 3]
                    for px in range(render_width):
                        taper_s = taper_scaled[pos]
                        if taper_s > 0.0:
                            w = cw0[pos]
                            if w > 0.0:
                                scaled_w = taper_s if w >= 1.0 else w * taper_s
                                lut_b = bayer_row[px & 3]
                                pixels[offset] = lut_b[int(scaled_w * lr + 0.5)]
                                pixels[offset + 1] = lut_b[int(scaled_w * lg + 0.5)]
                                pixels[offset + 2] = lut_b[int(scaled_w * lb + 0.5)]
                        pos += 1
                        offset += 3
            else:
                for py in range(render_height):
                    row_mask = row_masks[py]
                    row_weights = [
                        cw for cell_idx, cw in active_cells if row_mask & (1 << cell_idx)
                    ]
                    if not row_weights:
                        pos += render_width
                        offset += render_width * 3
                        continue
                    bayer_row = bayer_u8[py & 3]
                    for px in range(render_width):
                        taper_s = taper_scaled[pos]
                        if taper_s > 0.0:
                            total_w = 0.0
                            for cw in row_weights:
                                total_w += cw[pos]
                            if total_w > 0.0:
                                scaled_w = taper_s if total_w >= 1.0 else total_w * taper_s
                                lut_b = bayer_row[px & 3]
                                pixels[offset] = lut_b[int(scaled_w * lr + 0.5)]
                                pixels[offset + 1] = lut_b[int(scaled_w * lg + 0.5)]
                                pixels[offset + 2] = lut_b[int(scaled_w * lb + 0.5)]
                        pos += 1
                        offset += 3
        else:
            inv_max_lum = 1.0 / max_cell_lum
            active_info = [
                (idx, cell_weights[idx], lr, lg, lb, lum * inv_max_lum)
                for idx, lr, lg, lb, lum in active_raw
            ]
            for py in range(render_height):
                row_mask = row_masks[py]
                row_active = [
                    (cw, lr, lg, lb, rel)
                    for idx, cw, lr, lg, lb, rel in active_info
                    if row_mask & (1 << idx)
                ]
                if not row_active:
                    pos += render_width
                    offset += render_width * 3
                    continue
                bayer_row = bayer_u8[py & 3]
                for px in range(render_width):
                    taper_s = taper_scaled[pos]
                    if taper_s > 0.0:
                        norm_w = 0.0
                        r_acc = 0.0
                        g_acc = 0.0
                        b_acc = 0.0
                        for cw, lr, lg, lb, rel in row_active:
                            w = cw[pos]
                            if w > 0.0:
                                norm_w += w * rel
                                r_acc += w * lr
                                g_acc += w * lg
                                b_acc += w * lb
                        if norm_w > 0.0:
                            scale = (taper_s / norm_w) if norm_w > 1.0 else taper_s
                            lut_b = bayer_row[px & 3]
                            pixels[offset] = lut_b[int(r_acc * scale + 0.5)]
                            pixels[offset + 1] = lut_b[int(g_acc * scale + 0.5)]
                            pixels[offset + 2] = lut_b[int(b_acc * scale + 0.5)]
                    pos += 1
                    offset += 3

        return bytes(pixels), render_width, render_height, zoom

    def _create_glow_photo(
        self,
        canvas: tk.Canvas,
        width: int,
        height: int,
        colors: list[tuple[int, int, int]],
        geometry: tuple[float, list[float], list[float], list[tuple[float, float, float, float]]],
        preset: GlowPreset,
    ) -> tk.PhotoImage:
        pixels, render_width, render_height, zoom = self._build_glow_ppm_data(
            width=width,
            height=height,
            colors=colors,
            geometry=geometry,
            preset=preset,
        )
        import tkinter as tk

        header = f"P6\n{render_width} {render_height}\n255\n".encode("ascii")
        small_photo = tk.PhotoImage(
            master=canvas,
            data=header + pixels,
            format="PPM",
        )
        return small_photo.zoom(zoom, zoom)

    @staticmethod
    def rgb_to_hex(rgb: tuple[int, int, int]) -> str:
        red, green, blue = rgb
        return f"#{red:02x}{green:02x}{blue:02x}"

    def is_strobe_on(self, strobe: int, current_time: float | None = None) -> bool:
        """現在のストロボ状態（True=点灯, False=消灯）を返す。"""
        if strobe == 0:
            self._strobe_started_at = None
            self._previous_strobe = 0
            return True

        now = time.monotonic() if current_time is None else current_time
        if self._strobe_started_at is None or self._previous_strobe == 0:
            self._strobe_started_at = now

        self._previous_strobe = strobe

        frequency = (
            self.MIN_STROBE_HZ
            + (strobe - 1) * (self.MAX_STROBE_HZ - self.MIN_STROBE_HZ) / 254.0
        )
        period = 1.0 / frequency
        elapsed = max(0.0, now - self._strobe_started_at)
        position = (elapsed % period) / period
        return position < self.STROBE_DUTY

    def reset(self) -> None:
        """内部状態をリセットする。"""
        self._strobe_started_at = None
        self._previous_strobe = 0
        self._current_colors = None
        self._last_frame_time = None
        self._photo = None
        self._glow_id = None
        self._face_ids.clear()
        self._solid_face_cache.clear()
        self._last_glow_time = 0.0
        self._last_glow_key = None
        self._geometry_key = None
        self._base_weight_key = None
        self._base_weight_data = None
