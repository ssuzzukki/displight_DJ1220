"""Displight DJ1220 アプリ本体（1 画面 RGB OCT + ネットワーク設定）。"""

from __future__ import annotations

import argparse
import queue
import signal
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    import tkinter as tk

from .artnet import ArtNetReceiver, DmxState
from .config import (
    RGB_OCT_CHANNEL_COUNT,
    AppConfig,
    default_config_path,
    load_config_with_fallback,
    save_config,
    validate_dmx_patch,
    validate_frost_spread,
    validate_frost_strength,
    validate_glow_quality,
    validate_port,
)
from .rgboct import RgbOctRenderer
from .web import WebServer

FRAME_INTERVAL_MS = 16
TASK_TIMEOUT_SECONDS = 5.0
RENDER_ERROR_LOG_INTERVAL_SECONDS = 60.0


def _import_tkinter() -> Any:
    try:
        import tkinter as tk
    except ModuleNotFoundError as error:
        raise RuntimeError(
            "tkinter が見つかりません。Raspberry Pi OS では "
            "'sudo apt install python3-tk' を実行してください。"
        ) from error
    return tk


@dataclass
class _MainThreadTask:
    fn: Callable[[], Any]
    done: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    cancelled: bool = False
    result: Any = None
    error: BaseException | None = None


class MainThreadDispatcher:
    """別スレッドからの処理をメインスレッドへ安全に受け渡すディスパッチャ。"""

    def __init__(self, timeout_seconds: float = TASK_TIMEOUT_SECONDS) -> None:
        self.timeout_seconds = timeout_seconds
        self._tasks: queue.Queue[_MainThreadTask] = queue.Queue()

    def run(self, fn: Callable[[], Any]) -> Any:
        task = _MainThreadTask(fn=fn)
        self._tasks.put(task)
        if not task.done.wait(timeout=self.timeout_seconds):
            with task.lock:
                if not task.done.is_set():
                    task.cancelled = True
                    raise TimeoutError("本体スレッドの応答がタイムアウトしました。")
        if task.error is not None:
            raise task.error
        return task.result

    def drain(self) -> None:
        while True:
            try:
                task = self._tasks.get_nowait()
            except queue.Empty:
                break
            with task.lock:
                if task.cancelled:
                    continue
                try:
                    task.result = task.fn()
                except BaseException as error:
                    task.error = error
                finally:
                    task.done.set()


class DisplightDJ1220App:
    """ランチャーなし 1 ウィンドウ専用 RGB OCT アプリケーション。"""

    def __init__(
        self,
        config_path: Path,
        config: AppConfig,
        fullscreen: bool,
        config_warning: str | None = None,
        web_write_locked: bool = False,
        http_port_override: int | None = None,
        frost_strength_override: float | None = None,
        frost_spread_override: float | None = None,
    ) -> None:
        self._config_path = config_path
        self._config_lock = threading.RLock()
        self._config = config
        self._config_warning = config_warning
        self._web_write_locked = web_write_locked
        self._frost_strength_override = frost_strength_override
        self._frost_spread_override = frost_spread_override
        self._fullscreen = fullscreen
        self._running = True
        self._stop_requested = False
        self._dispatcher = MainThreadDispatcher()
        self._last_render_error_key: tuple[str, str] | None = None
        self._last_render_error_at = 0.0
        self._suppressed_render_errors = 0

        effective_strength = (
            config.frost_strength if frost_strength_override is None else frost_strength_override
        )
        effective_spread = (
            config.frost_spread if frost_spread_override is None else frost_spread_override
        )
        self.dmx_state = DmxState()
        self.renderer = RgbOctRenderer(
            glow_quality=config.glow_quality,
            frost_strength=effective_strength,
            frost_spread=effective_spread,
        )

        self._tk = _import_tkinter()
        try:
            self.root = self._tk.Tk()
        except self._tk.TclError as error:
            raise RuntimeError(
                "ディスプレイを開けませんでした"
                f"（GUI セッションの準備完了後に起動してください）: {error}"
            ) from error
        self.root.title("Displight DJ1220 - RGB OCT")
        self.root.configure(background="#000000")
        self.root.protocol("WM_DELETE_WINDOW", self.close)

        self.canvas = self._tk.Canvas(
            self.root,
            background="#000000",
            highlightthickness=0,
            borderwidth=0,
        )
        self.canvas.pack(fill="both", expand=True)
        self.renderer.on_create(self.canvas)

        if self._fullscreen:
            self.root.update_idletasks()
            self._apply_fullscreen(True)
            self.root.after_idle(self._ensure_fullscreen)
        else:
            self.root.geometry("800x600")
            self.root.minsize(320, 240)
            self.root.bind("<F11>", lambda _e: self._apply_fullscreen(not self._fullscreen))
            self.root.bind("<Escape>", lambda _e: self._apply_fullscreen(False))

        self.root.bind("<Control-q>", lambda _e: self.close())

        self.artnet_receiver = ArtNetReceiver(
            self.dmx_state,
            port=config.artnet_port,
        )
        self.artnet_receiver.start()

        effective_http_port = (
            config.http_port if http_port_override is None else http_port_override
        )
        self.web_server: WebServer | None = WebServer(
            host=self,
            listen_host=config.http_host,
            port=effective_http_port,
            password=config.web_password,
        )
        urls: list[str] = []
        try:
            urls = self.web_server.start()
        except OSError as error:
            self.web_server = None
            print(
                f"[Displight DJ1220] 警告: Web 設定画面を開始できませんでした "
                f"({config.http_host}:{effective_http_port}): {error}（照明表示のみ継続します）",
                file=sys.stderr,
                flush=True,
            )

        if self._config_warning:
            print(f"[Displight DJ1220] 警告: {self._config_warning}", file=sys.stderr, flush=True)

        print(
            f"[Displight DJ1220] RGB OCT (26ch) 起動: "
            f"Universe={config.universe}, StartAddress={config.start_address}, "
            f"Glow={config.glow_quality}, Frost={effective_strength:.2f}/{effective_spread:.2f}, "
            f"Art-Net UDP={config.artnet_port}",
            flush=True,
        )
        for url in urls:
            print(f"[Displight DJ1220] Web設定画面: {url}", flush=True)

        self._schedule_next_tick()

    def _apply_fullscreen(self, enabled: bool) -> None:
        self._fullscreen = enabled
        cursor = "none" if enabled else ""
        self.root.configure(cursor=cursor)
        self.canvas.configure(cursor=cursor)
        self.root.attributes("-fullscreen", enabled)
        if enabled:
            self.root.lift()

    def _ensure_fullscreen(self) -> None:
        if self._running and self._fullscreen:
            self._apply_fullscreen(True)

    def request_stop(self) -> None:
        """シグナルハンドラ等から安全に終了を要求する。"""
        self._stop_requested = True

    # ------------------------------------------------------------
    # DisplightHost 実装（Web サーバーのスレッドから呼ばれる）
    # ------------------------------------------------------------

    def get_config(self) -> AppConfig:
        with self._config_lock:
            return self._config

    def config_path(self) -> Path:
        return self._config_path

    def get_config_warning(self) -> str | None:
        with self._config_lock:
            return self._config_warning

    def is_web_write_locked(self) -> bool:
        with self._config_lock:
            return self._web_write_locked

    def get_frost_overrides(self) -> dict[str, float | None]:
        return {
            "frost_strength": self._frost_strength_override,
            "frost_spread": self._frost_spread_override,
        }

    def get_dmx_state(self) -> DmxState:
        return self.dmx_state

    def get_receiver_status(self) -> dict[str, Any]:
        return self.artnet_receiver.status()

    def update_runtime_settings(
        self,
        universe: int,
        start_address: int,
        glow_quality: str,
        frost_strength: float,
        frost_spread: float,
    ) -> AppConfig:
        """Web API からの変更依頼をメインスレッドで検証・保存・反映する。"""
        u, addr = validate_dmx_patch(universe, start_address)
        glow = validate_glow_quality(glow_quality)
        strength = validate_frost_strength(frost_strength)
        spread = validate_frost_spread(frost_spread)

        def _apply() -> AppConfig:
            with self._config_lock:
                if self._web_write_locked:
                    raise PermissionError("設定変更はロックされています。")
                saved_strength = (
                    strength
                    if self._frost_strength_override is None
                    else self._config.frost_strength
                )
                saved_spread = (
                    spread
                    if self._frost_spread_override is None
                    else self._config.frost_spread
                )
                updated = self._config.with_runtime_settings(
                    u, addr, glow, saved_strength, saved_spread
                )
                save_config(self._config_path, updated)
                self._config = updated
                self._config_warning = None
            effective_strength = (
                saved_strength
                if self._frost_strength_override is None
                else self._frost_strength_override
            )
            effective_spread = (
                saved_spread
                if self._frost_spread_override is None
                else self._frost_spread_override
            )
            self.renderer.set_glow_settings(glow, effective_strength, effective_spread)
            print(
                f"[Displight DJ1220] 設定更新: Universe={u}, StartAddress={addr}, "
                f"Glow={glow}, Frost={effective_strength:.2f}/{effective_spread:.2f}",
                flush=True,
            )
            return updated

        return self._dispatcher.run(_apply)

    def _schedule_next_tick(self) -> None:
        if not self._running:
            return
        try:
            self.root.after(FRAME_INTERVAL_MS, self._tick)
        except self._tk.TclError:
            pass

    def _tick(self) -> None:
        if not self._running:
            return
        if self._stop_requested:
            self.close()
            return

        self._dispatcher.drain()

        try:
            if not self.root.winfo_exists():
                return
        except self._tk.TclError:
            return

        try:
            cfg = self.get_config()
            dmx_data = self.dmx_state.get_channels(
                cfg.universe,
                cfg.start_address,
                RGB_OCT_CHANNEL_COUNT,
            )
            self.renderer.render(dmx_data, self.canvas)
            self._last_render_error_key = None
            self._suppressed_render_errors = 0
        except self._tk.TclError:
            try:
                if not self.root.winfo_exists():
                    return
            except self._tk.TclError:
                return
        except Exception as error:
            error_key = (type(error).__name__, str(error))
            now = time.monotonic()
            if (
                self._last_render_error_key != error_key
                or now - self._last_render_error_at >= RENDER_ERROR_LOG_INTERVAL_SECONDS
            ):
                suppressed_note = (
                    f"（直前まで {self._suppressed_render_errors} 回省略）"
                    if self._suppressed_render_errors > 0
                    else ""
                )
                print(
                    f"[Displight DJ1220] 描画エラー: {error}{suppressed_note}\n"
                    f"{traceback.format_exc().rstrip()}",
                    file=sys.stderr,
                    flush=True,
                )
                self._last_render_error_key = error_key
                self._last_render_error_at = now
                self._suppressed_render_errors = 0
            else:
                self._suppressed_render_errors += 1

        self._schedule_next_tick()

    def close(self) -> None:
        if not self._running:
            return
        self._running = False
        if self.web_server is not None:
            self.web_server.stop()
        self.artnet_receiver.stop()
        self.renderer.reset()
        try:
            self.root.destroy()
        except self._tk.TclError:
            pass

    def run(self) -> None:
        self.root.mainloop()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="displight-dj1220",
        description="Displight DJ1220 (Raspberry Pi 単一画面 RGB OCT 仮想照明)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=default_config_path(),
        help="設定ファイル (config.json) のパス（既定: カレントディレクトリの config.json）",
    )
    parser.add_argument(
        "--windowed",
        action="store_true",
        help="フルスクリーンにせずウィンドウモード (800x600) で起動する",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Web 設定画面の待ち受けポートを一時的に上書きする",
    )
    parser.add_argument(
        "--frost-strength",
        type=float,
        default=None,
        help="フロスト強さ倍率 (0.0～2.0) を起動中のみ一時的に上書きする",
    )
    parser.add_argument(
        "--frost-spread",
        type=float,
        default=None,
        help="フロスト広がり倍率 (0.25～2.0) を起動中のみ一時的に上書きする",
    )
    args = parser.parse_args(argv)
    if args.port is not None:
        try:
            validate_port(args.port, "--port")
        except ValueError as error:
            parser.error(str(error))
    if args.frost_strength is not None:
        try:
            args.frost_strength = validate_frost_strength(args.frost_strength)
        except ValueError as error:
            parser.error(str(error))
    if args.frost_spread is not None:
        try:
            args.frost_spread = validate_frost_spread(args.frost_spread)
        except ValueError as error:
            parser.error(str(error))
    return args


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    try:
        _import_tkinter()
        config_path = args.config.resolve()
        load_result = load_config_with_fallback(config_path)
        cfg = load_result.config
        fullscreen = False if args.windowed else cfg.fullscreen
        application = DisplightDJ1220App(
            config_path=config_path,
            config=cfg,
            fullscreen=fullscreen,
            config_warning=load_result.warning,
            web_write_locked=load_result.web_write_locked,
            http_port_override=args.port,
            frost_strength_override=args.frost_strength,
            frost_spread_override=args.frost_spread,
        )
    except RuntimeError as error:
        print(f"[Displight DJ1220] エラー: {error}", file=sys.stderr, flush=True)
        sys.exit(1)

    def _handle_signal(_signum: int, _frame: Any) -> None:
        application.request_stop()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    application.run()
