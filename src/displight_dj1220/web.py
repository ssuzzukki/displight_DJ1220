"""ブラウザ操作・設定用の内蔵 HTTP サーバー。"""

from __future__ import annotations

import base64
import binascii
import hmac
import importlib.resources
import json
import socket
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urlparse

from .artnet import DmxState
from .config import (
    MAX_UNIVERSE,
    RGB_OCT_CHANNEL_COUNT,
    AppConfig,
    validate_dmx_patch,
    validate_frost_spread,
    validate_frost_strength,
    validate_glow_quality,
)

MAX_JSON_BODY_BYTES = 16 * 1024


def _load_index_html_bytes() -> bytes:
    """Web UI の index.html を読み込む（ソース・zipapp・PyInstaller 対応）。"""
    local_path = Path(__file__).with_name("index.html")
    if local_path.is_file():
        return local_path.read_bytes()
    package = __package__ or "displight_dj1220"
    return importlib.resources.files(package).joinpath("index.html").read_bytes()


INDEX_HTML_BYTES = _load_index_html_bytes()


class DisplightHost(Protocol):
    """Web サーバーからアプリ本体へアクセスするためのインターフェース。"""

    def get_config(self) -> AppConfig: ...
    def config_path(self) -> Path: ...
    def get_config_warning(self) -> str | None: ...
    def is_web_write_locked(self) -> bool: ...
    def get_frost_overrides(self) -> dict[str, float | None]: ...
    def update_runtime_settings(
        self,
        universe: int,
        start_address: int,
        glow_quality: str,
        frost_strength: float,
        frost_spread: float,
    ) -> AppConfig: ...
    def get_dmx_state(self) -> DmxState: ...
    def get_receiver_status(self) -> dict[str, Any]: ...


def get_accessible_urls(host: str, port: int) -> list[str]:
    """ブラウザから開ける URL の一覧を返す。"""
    if host not in ("0.0.0.0", "", "::"):
        return [f"http://{host}:{port}/"]

    ips: list[str] = []
    seen: set[str] = set()

    def add_ip(ip: str) -> None:
        if ip and not ip.startswith("127.") and ip not in seen:
            seen.add(ip)
            ips.append(ip)

    # デフォルトルート側 NIC の IP を UDP connect（送信なし）で取得する
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 80))
            add_ip(probe.getsockname()[0])
    except OSError:
        pass

    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            add_ip(info[4][0])
    except OSError:
        hostname = ""

    urls = [f"http://{ip}:{port}/" for ip in ips]
    if hostname:
        urls.append(f"http://{hostname}.local:{port}/")
    urls.append(f"http://127.0.0.1:{port}/")
    return urls


def _verify_basic_auth(auth_header: str | None, expected_password: str) -> bool:
    """HTTP Basic 認証ヘッダーを検証する（ユーザー名は任意）。"""
    if not expected_password:
        return True
    if not auth_header:
        return False
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() != "basic" or not token:
        return False
    try:
        decoded = base64.b64decode(token.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return False
    if ":" not in decoded:
        return False
    _, password = decoded.split(":", 1)
    return hmac.compare_digest(password.encode("utf-8"), expected_password.encode("utf-8"))


class _ThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class WebServer:
    """設定変更・DMX モニターを提供する HTTP サーバー。"""

    def __init__(
        self,
        host: DisplightHost,
        listen_host: str,
        port: int,
        password: str = "",
    ) -> None:
        self.host = host
        self.listen_host = listen_host
        self.listen_port = port
        self.password = password
        self._server: _ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def server_port(self) -> int:
        if self._server is None:
            return self.listen_port
        return int(self._server.server_address[1])

    def start(self) -> list[str]:
        """バックグラウンドスレッドで HTTP 待ち受けを開始し、接続 URL 一覧を返す。"""
        handler_cls = self._build_handler()
        self._server = _ThreadingHTTPServer((self.listen_host, self.listen_port), handler_cls)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="WebConfigServer",
            daemon=True,
        )
        self._thread.start()
        return get_accessible_urls(self.listen_host, self.server_port)

    def stop(self) -> None:
        """HTTP サーバーを停止する。"""
        server = self._server
        self._server = None
        if server is None:
            return
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass

    def _build_handler(self) -> type[BaseHTTPRequestHandler]:
        host = self.host
        expected_password = self.password
        server_ref = self

        class RequestHandler(BaseHTTPRequestHandler):
            timeout = 10

            def log_message(self, format: str, *args: Any) -> None:
                # 定期ポーリングでコンソールが埋まらないようアクセスログは抑制する
                return

            def _send_bytes(
                self,
                status: int,
                content_type: str,
                body: bytes,
                no_store: bool = False,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                if no_store:
                    self.send_header("Cache-Control", "no-store")
                if extra_headers:
                    for key, value in extra_headers.items():
                        self.send_header(key, value)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _send_json(self, status: int, payload: Any) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send_bytes(status, "application/json; charset=utf-8", body, no_store=True)

            def _send_error_json(self, status: int, message: str) -> None:
                self._send_json(status, {"error": message})

            def _require_auth(self) -> bool:
                if _verify_basic_auth(self.headers.get("Authorization"), expected_password):
                    return True
                self._send_bytes(
                    HTTPStatus.UNAUTHORIZED,
                    "text/plain; charset=utf-8",
                    "パスワードが必要です。".encode("utf-8"),
                    no_store=True,
                    extra_headers={
                        "WWW-Authenticate": 'Basic realm="Displight DJ1220", charset="UTF-8"'
                    },
                )
                return False

            def _config_payload(self, cfg: AppConfig) -> dict[str, Any]:
                return {
                    "fixture_name": "RGB OCT",
                    "channel_count": RGB_OCT_CHANNEL_COUNT,
                    "universe": cfg.universe,
                    "start_address": cfg.start_address,
                    "end_address": cfg.start_address + RGB_OCT_CHANNEL_COUNT - 1,
                    "glow_quality": cfg.glow_quality,
                    "frost_strength": cfg.frost_strength,
                    "frost_spread": cfg.frost_spread,
                    "config_warning": host.get_config_warning(),
                    "web_write_locked": host.is_web_write_locked(),
                    "cli_overrides": host.get_frost_overrides(),
                    "fixed": {
                        "artnet_port": cfg.artnet_port,
                        "http_host": cfg.http_host,
                        "http_port": server_ref.server_port,
                        "password_enabled": bool(expected_password),
                        "fullscreen": cfg.fullscreen,
                        "config_path": str(host.config_path()),
                    },
                }

            def do_GET(self) -> None:  # noqa: N802
                if not self._require_auth():
                    return

                parsed = urlparse(self.path)
                path = parsed.path

                if path == "/":
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", INDEX_HTML_BYTES)
                    return

                if path == "/api/config":
                    cfg = host.get_config()
                    self._send_json(HTTPStatus.OK, self._config_payload(cfg))
                    return

                if path == "/api/state":
                    cfg = host.get_config()
                    query = parse_qs(parsed.query)
                    monitor_universe = cfg.universe
                    if "universe" in query and query["universe"]:
                        try:
                            candidate = int(query["universe"][0])
                            if 0 <= candidate <= MAX_UNIVERSE:
                                monitor_universe = candidate
                        except ValueError:
                            pass

                    dmx_state = host.get_dmx_state()
                    stats = dmx_state.get_stats(target_universe=cfg.universe)
                    recv = host.get_receiver_status()
                    channels = list(dmx_state.get_universe(monitor_universe))

                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "config": {
                                "fixture_name": "RGB OCT",
                                "channel_count": RGB_OCT_CHANNEL_COUNT,
                                "universe": cfg.universe,
                                "start_address": cfg.start_address,
                                "end_address": cfg.start_address + RGB_OCT_CHANNEL_COUNT - 1,
                                "glow_quality": cfg.glow_quality,
                                "frost_strength": cfg.frost_strength,
                                "frost_spread": cfg.frost_spread,
                            },
                            "config_warning": host.get_config_warning(),
                            "web_write_locked": host.is_web_write_locked(),
                            "cli_overrides": host.get_frost_overrides(),
                            "artnet": {**recv, **stats},
                            "monitor": {
                                "universe": monitor_universe,
                                "channels": channels,
                            },
                        },
                    )
                    return

                self._send_error_json(HTTPStatus.NOT_FOUND, "Not Found")

            def do_POST(self) -> None:  # noqa: N802
                if not self._require_auth():
                    return

                parsed = urlparse(self.path)
                if parsed.path != "/api/config":
                    self._send_error_json(HTTPStatus.NOT_FOUND, "Not Found")
                    return

                if host.is_web_write_locked():
                    self._send_error_json(
                        HTTPStatus.FORBIDDEN,
                        "設定ファイルの認証設定を確認できなかったため、Web からの変更をロックしています。",
                    )
                    return

                if self.headers.get_content_type() != "application/json":
                    self._send_error_json(
                        HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                        "Content-Type は application/json を指定してください。",
                    )
                    return

                try:
                    content_length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._send_error_json(HTTPStatus.BAD_REQUEST, "不正な Content-Length です。")
                    return

                if content_length <= 0 or content_length > MAX_JSON_BODY_BYTES:
                    self._send_error_json(HTTPStatus.BAD_REQUEST, "リクエスト本文のサイズが不正です。")
                    return

                raw_body = self.rfile.read(content_length)
                try:
                    data = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as error:
                    self._send_error_json(HTTPStatus.BAD_REQUEST, f"JSON を解釈できません: {error}")
                    return

                if not isinstance(data, dict):
                    self._send_error_json(HTTPStatus.BAD_REQUEST, "JSON オブジェクトを指定してください。")
                    return

                try:
                    current_cfg = host.get_config()
                    universe, start_address = validate_dmx_patch(
                        data.get("universe"),
                        data.get("start_address"),
                    )
                    raw_glow = data.get("glow_quality", current_cfg.glow_quality)
                    glow_quality = validate_glow_quality(raw_glow)
                    raw_strength = data.get("frost_strength", current_cfg.frost_strength)
                    frost_strength = validate_frost_strength(raw_strength)
                    raw_spread = data.get("frost_spread", current_cfg.frost_spread)
                    frost_spread = validate_frost_spread(raw_spread)
                except ValueError as error:
                    self._send_error_json(HTTPStatus.BAD_REQUEST, str(error))
                    return

                try:
                    updated = host.update_runtime_settings(
                        universe,
                        start_address,
                        glow_quality,
                        frost_strength,
                        frost_spread,
                    )
                except ValueError as error:
                    self._send_error_json(HTTPStatus.BAD_REQUEST, str(error))
                    return
                except TimeoutError as error:
                    self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, str(error))
                    return
                except Exception as error:
                    self._send_error_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        f"設定の保存に失敗しました: {error}",
                    )
                    return

                self._send_json(HTTPStatus.OK, self._config_payload(updated))

        return RequestHandler
