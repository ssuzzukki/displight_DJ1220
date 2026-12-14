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
    "low": GlowPreset(max_pixels=4000, min_zoom=4, update_interval=1.0 / 20.0),
    "high": GlowPreset(max_pixels=32000, min_zoom=2, update_interval=1.0 / 30.0),
}


def _build_srgb_to_linear_lut() -> tuple[float, ...]:
    """0～255 の sRGB 値を 0.0～1.0 のリニア輝度へ変換する LUT を作成する。"""
    return tuple((value / 255.0) ** 2.2 for value in range(256))


def _build_linear_to_srgb_lut(
    max_linear: float = 2.0,
    steps: int = 1024,
) -> tuple[float, ...]:
    """リニア輝度をソフトトーンマップ＋sRGB (0.0～255.0) へ変換する LUT を作成する。"""
    lut: list[float] = []
    for index in range(steps):
        linear = (index / (steps - 1)) * max_linear
        mapped = linear / (1.0 + 0.35 * linear)
        srgb = (mapped ** (1.0 / 2.2)) * 255.0
        lut.append(min(255.0, max(0.0, srgb)))
    return tuple(lut)


_SRGB_TO_LINEAR = _build_srgb_to_linear_lut()
_LINEAR_MAX = 2.0
_LINEAR_LUT_STEPS = 1024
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

    NEAR_SIGMA_RATIO = 0.18
    NEAR_STRENGTH = 0.42
    FAR_SIGMA_RATIO = 0.50
    FAR_STRENGTH = 0.12
    GLOW_PADDING_RATIO = 2.30

    COLOR_SMOOTHING_SECONDS = 0.045
    DARK_FACE_THRESHOLD = 4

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
        self._last_glow_time = 0.0
        self._last_glow_key: tuple[tuple[int, int, int], ...] | None = None
        self._geometry_key: tuple[int, int] | None = None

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
        if normalized_quality == "off" or normalized_strength <= 0.0:
            self._photo = None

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

        geometry_key = (width, height)
        if self._geometry_key != geometry_key:
            self._create_or_reposition_faces(canvas, geometry)
            self._geometry_key = geometry_key
            self._last_glow_key = None
            self._last_glow_time = 0.0

        preset = _GLOW_PRESETS[self._glow_quality]
        glow_enabled = preset is not None and self._frost_strength > 0.0
        dark_threshold = (
            round(self.DARK_FACE_THRESHOLD * min(1.0, self._frost_strength))
            if glow_enabled
            else 0
        )

        for face_id, rgb in zip(self._face_ids, colors):
            face_visible = strobe_on and max(rgb) > dark_threshold
            canvas.itemconfigure(
                face_id,
                fill=self.rgb_to_hex(rgb),
                state="normal" if face_visible else "hidden",
            )

        if not glow_enabled:
            if self._glow_id is not None:
                canvas.itemconfigure(self._glow_id, state="hidden")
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
        horizontal_margin = width / 10
        face_size = (width - horizontal_margin * 2) / 4

        max_fixture_height = height * 0.80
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

    def _create_or_reposition_faces(
        self,
        canvas: tk.Canvas,
        geometry: tuple[float, list[float], list[float], list[tuple[float, float, float, float]]],
    ) -> None:
        _, _, _, rectangles = geometry

        if len(self._face_ids) != 8:
            for face_id in self._face_ids:
                canvas.delete(face_id)

            self._face_ids = [
                canvas.create_rectangle(*rectangle, fill="black", outline="")
                for rectangle in rectangles
            ]
        else:
            for face_id, rectangle in zip(self._face_ids, rectangles):
                canvas.coords(face_id, *rectangle)

        for face_id in self._face_ids:
            canvas.tag_raise(face_id)

    @staticmethod
    def _axis_weights(
        coords: list[float],
        edges: list[float],
        count: int,
        sigma: float,
    ) -> list[list[float]]:
        inv_two_sigma2 = -0.5 / (sigma * sigma)
        weights: list[list[float]] = []

        for index in range(count):
            start = edges[index]
            end = edges[index + 1]
            axis_row: list[float] = []
            for pos in coords:
                if pos < start:
                    dist = start - pos
                elif pos > end:
                    dist = pos - end
                else:
                    dist = 0.0
                axis_row.append(
                    1.0 if dist == 0.0 else math.exp(dist * dist * inv_two_sigma2)
                )
            weights.append(axis_row)

        return weights

    @staticmethod
    def _taper_weights(
        coords: list[float],
        weights: list[list[float]],
        inner_min: float,
        inner_max: float,
        padding: float,
    ) -> None:
        fade_start = padding * 0.65
        fade_span = max(1.0, padding - fade_start)

        for pos_index, pos in enumerate(coords):
            dist = max(inner_min - pos, 0.0, pos - inner_max)
            if dist <= fade_start:
                continue
            t = min(1.0, (dist - fade_start) / fade_span)
            taper = 1.0 - t * t * (3.0 - 2.0 * t)
            for row in weights:
                row[pos_index] *= taper

    def _create_glow_photo(
        self,
        canvas: tk.Canvas,
        width: int,
        height: int,
        colors: list[tuple[int, int, int]],
        geometry: tuple[float, list[float], list[float], list[tuple[float, float, float, float]]],
        preset: GlowPreset,
    ) -> tk.PhotoImage:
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

        near_sigma = max(1.0, face_size * self.NEAR_SIGMA_RATIO * self._frost_spread)
        far_sigma = max(1.0, face_size * self.FAR_SIGMA_RATIO * self._frost_spread)

        wx_near = self._axis_weights(xs, col_edges, 4, near_sigma)
        wy_near = self._axis_weights(ys, row_edges, 2, near_sigma)
        wx_far = self._axis_weights(xs, col_edges, 4, far_sigma)
        wy_far = self._axis_weights(ys, row_edges, 2, far_sigma)

        self._taper_weights(xs, wx_near, col_edges[0], col_edges[4], padding)
        self._taper_weights(ys, wy_near, row_edges[0], row_edges[2], padding)
        self._taper_weights(xs, wx_far, col_edges[0], col_edges[4], padding)
        self._taper_weights(ys, wy_far, row_edges[0], row_edges[2], padding)

        wx0_n, wx1_n, wx2_n, wx3_n = wx_near
        wy0_n, wy1_n = wy_near
        wx0_f, wx1_f, wx2_f, wx3_f = wx_far
        wy0_f, wy1_f = wy_far

        srgb_to_lin = _SRGB_TO_LINEAR
        lin = [(srgb_to_lin[r], srgb_to_lin[g], srgb_to_lin[b]) for r, g, b in colors]

        t0r, t0g, t0b = lin[0]
        t1r, t1g, t1b = lin[1]
        t2r, t2g, t2b = lin[2]
        t3r, t3g, t3b = lin[3]
        b0r, b0g, b0b = lin[4]
        b1r, b1g, b1b = lin[5]
        b2r, b2g, b2b = lin[6]
        b3r, b3g, b3b = lin[7]

        near_strength = self.NEAR_STRENGTH * self._frost_strength
        far_strength = self.FAR_STRENGTH * self._frost_strength
        lut = _LINEAR_TO_SRGB
        max_lut_index = _LINEAR_LUT_STEPS - 1
        scale_lut = _LINEAR_TO_LUT_INDEX
        bayer = _BAYER_4X4

        pixels = bytearray(render_width * render_height * 3)
        offset = 0

        for py in range(render_height):
            ny0 = wy0_n[py] * near_strength
            ny1 = wy1_n[py] * near_strength
            fy0 = wy0_f[py] * far_strength
            fy1 = wy1_f[py] * far_strength

            cn0r = ny0 * t0r + ny1 * b0r
            cn0g = ny0 * t0g + ny1 * b0g
            cn0b = ny0 * t0b + ny1 * b0b
            cn1r = ny0 * t1r + ny1 * b1r
            cn1g = ny0 * t1g + ny1 * b1g
            cn1b = ny0 * t1b + ny1 * b1b
            cn2r = ny0 * t2r + ny1 * b2r
            cn2g = ny0 * t2g + ny1 * b2g
            cn2b = ny0 * t2b + ny1 * b2b
            cn3r = ny0 * t3r + ny1 * b3r
            cn3g = ny0 * t3g + ny1 * b3g
            cn3b = ny0 * t3b + ny1 * b3b

            cf0r = fy0 * t0r + fy1 * b0r
            cf0g = fy0 * t0g + fy1 * b0g
            cf0b = fy0 * t0b + fy1 * b0b
            cf1r = fy0 * t1r + fy1 * b1r
            cf1g = fy0 * t1g + fy1 * b1g
            cf1b = fy0 * t1b + fy1 * b1b
            cf2r = fy0 * t2r + fy1 * b2r
            cf2g = fy0 * t2g + fy1 * b2g
            cf2b = fy0 * t2b + fy1 * b2b
            cf3r = fy0 * t3r + fy1 * b3r
            cf3g = fy0 * t3g + fy1 * b3g
            cf3b = fy0 * t3b + fy1 * b3b

            bayer_row = bayer[py & 3]

            for px in range(render_width):
                nx0, nx1, nx2, nx3 = wx0_n[px], wx1_n[px], wx2_n[px], wx3_n[px]
                fx0, fx1, fx2, fx3 = wx0_f[px], wx1_f[px], wx2_f[px], wx3_f[px]

                lin_r = (
                    nx0 * cn0r + nx1 * cn1r + nx2 * cn2r + nx3 * cn3r
                    + fx0 * cf0r + fx1 * cf1r + fx2 * cf2r + fx3 * cf3r
                )
                lin_g = (
                    nx0 * cn0g + nx1 * cn1g + nx2 * cn2g + nx3 * cn3g
                    + fx0 * cf0g + fx1 * cf1g + fx2 * cf2g + fx3 * cf3g
                )
                lin_b = (
                    nx0 * cn0b + nx1 * cn1b + nx2 * cn2b + nx3 * cn3b
                    + fx0 * cf0b + fx1 * cf1b + fx2 * cf2b + fx3 * cf3b
                )

                dither = bayer_row[px & 3]

                idx_r = min(max_lut_index, int(lin_r * scale_lut))
                idx_g = min(max_lut_index, int(lin_g * scale_lut))
                idx_b = min(max_lut_index, int(lin_b * scale_lut))

                out_r = int(lut[idx_r] + dither + 0.5)
                out_g = int(lut[idx_g] + dither + 0.5)
                out_b = int(lut[idx_b] + dither + 0.5)

                pixels[offset] = 0 if out_r < 0 else (255 if out_r > 255 else out_r)
                pixels[offset + 1] = 0 if out_g < 0 else (255 if out_g > 255 else out_g)
                pixels[offset + 2] = 0 if out_b < 0 else (255 if out_b > 255 else out_b)
                offset += 3

        import tkinter as tk

        header = f"P6\n{render_width} {render_height}\n255\n".encode("ascii")
        small_photo = tk.PhotoImage(
            master=canvas,
            data=header + bytes(pixels),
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
        self._last_glow_time = 0.0
        self._last_glow_key = None
        self._geometry_key = None
