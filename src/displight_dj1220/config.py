"""設定ファイルの読み込み・検証・保存。"""

from __future__ import annotations

import json
import math
import os
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

DMX_CHANNEL_COUNT = 512
MAX_UNIVERSE = 32767
RGB_OCT_CHANNEL_COUNT = 26
MAX_START_ADDRESS = DMX_CHANNEL_COUNT - RGB_OCT_CHANNEL_COUNT + 1

GLOW_QUALITIES = ("off", "low", "high")
DEFAULT_GLOW_QUALITY = "high"

DEFAULT_FROST_STRENGTH = 0.45
MIN_FROST_STRENGTH = 0.0
MAX_FROST_STRENGTH = 2.0

DEFAULT_FROST_SPREAD = 0.45
MIN_FROST_SPREAD = 0.25
MAX_FROST_SPREAD = 2.0

DEFAULT_ARTNET_PORT = 6454
DEFAULT_HTTP_HOST = "0.0.0.0"
DEFAULT_HTTP_PORT = 8080


@dataclass(frozen=True)
class AppConfig:
    """アプリケーション設定。"""

    universe: int = 0
    start_address: int = 1
    glow_quality: str = DEFAULT_GLOW_QUALITY
    frost_strength: float = DEFAULT_FROST_STRENGTH
    frost_spread: float = DEFAULT_FROST_SPREAD
    artnet_port: int = DEFAULT_ARTNET_PORT
    http_host: str = DEFAULT_HTTP_HOST
    http_port: int = DEFAULT_HTTP_PORT
    web_password: str = ""
    fullscreen: bool = True

    def with_runtime_settings(
        self,
        universe: int,
        start_address: int,
        glow_quality: str,
        frost_strength: float | None = None,
        frost_spread: float | None = None,
    ) -> "AppConfig":
        """Web から変更可能な設定だけを更新した新しい設定を返す。"""
        return AppConfig(
            universe=universe,
            start_address=start_address,
            glow_quality=glow_quality,
            frost_strength=self.frost_strength if frost_strength is None else frost_strength,
            frost_spread=self.frost_spread if frost_spread is None else frost_spread,
            artnet_port=self.artnet_port,
            http_host=self.http_host,
            http_port=self.http_port,
            web_password=self.web_password,
            fullscreen=self.fullscreen,
        )

    def with_patch(self, universe: int, start_address: int) -> "AppConfig":
        """DMX パッチだけを更新した新しい設定を返す。"""
        return self.with_runtime_settings(universe, start_address, self.glow_quality)


@dataclass(frozen=True)
class ConfigLoadResult:
    """起動時の設定読み込み結果。"""

    config: AppConfig
    warning: str | None = None
    backup_path: Path | None = None
    web_write_locked: bool = False


def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} は整数で指定してください。")
    return value


def validate_dmx_patch(universe: Any, start_address: Any) -> tuple[int, int]:
    """Universe と Start address を検証して (universe, start_address) を返す。"""
    u = _require_int(universe, "universe")
    addr = _require_int(start_address, "start_address")

    if not 0 <= u <= MAX_UNIVERSE:
        raise ValueError(f"universe は 0～{MAX_UNIVERSE} で指定してください。")
    if not 1 <= addr <= MAX_START_ADDRESS:
        raise ValueError(
            f"start_address は 1～{MAX_START_ADDRESS} で指定してください"
            f"（RGB OCT は {RGB_OCT_CHANNEL_COUNT}ch 使用するため）。"
        )
    return u, addr


def validate_glow_quality(value: Any) -> str:
    """グロー品質設定 (off / low / high) を検証する。"""
    if not isinstance(value, str):
        raise ValueError("glow_quality は off / low / high のいずれかで指定してください。")
    normalized = value.strip().lower()
    if normalized not in GLOW_QUALITIES:
        raise ValueError("glow_quality は off / low / high のいずれかで指定してください。")
    return normalized


def _require_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} は数値で指定してください。")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} は有限の数値で指定してください。")
    return result


def validate_frost_strength(value: Any) -> float:
    """フロスト強さ倍率を検証する。"""
    strength = _require_finite_float(value, "frost_strength")
    if not MIN_FROST_STRENGTH <= strength <= MAX_FROST_STRENGTH:
        raise ValueError(
            f"frost_strength は {MIN_FROST_STRENGTH}～{MAX_FROST_STRENGTH} で指定してください。"
        )
    return round(strength, 3)


def validate_frost_spread(value: Any) -> float:
    """フロスト広がり倍率を検証する。"""
    spread = _require_finite_float(value, "frost_spread")
    if not MIN_FROST_SPREAD <= spread <= MAX_FROST_SPREAD:
        raise ValueError(
            f"frost_spread は {MIN_FROST_SPREAD}～{MAX_FROST_SPREAD} で指定してください。"
        )
    return round(spread, 3)


def validate_port(value: Any, name: str) -> int:
    """UDP/TCP ポート番号を検証する。"""
    port = _require_int(value, name)
    if not 1 <= port <= 65535:
        raise ValueError(f"{name} は 1～65535 で指定してください。")
    return port


def validate_config(raw: dict[str, Any]) -> AppConfig:
    """辞書から AppConfig を構築・検証する。"""
    if not isinstance(raw, dict):
        raise ValueError("設定ファイルのトップレベルは JSON オブジェクトである必要があります。")

    defaults = asdict(AppConfig())
    merged = {**defaults, **raw}

    universe, start_address = validate_dmx_patch(
        merged["universe"],
        merged["start_address"],
    )
    glow_quality = validate_glow_quality(merged["glow_quality"])
    frost_strength = validate_frost_strength(merged["frost_strength"])
    frost_spread = validate_frost_spread(merged["frost_spread"])
    artnet_port = validate_port(merged["artnet_port"], "artnet_port")
    http_port = validate_port(merged["http_port"], "http_port")

    http_host = merged["http_host"]
    if not isinstance(http_host, str) or not http_host.strip():
        raise ValueError("http_host は空でない文字列で指定してください。")

    web_password = merged["web_password"]
    if not isinstance(web_password, str):
        raise ValueError("web_password は文字列で指定してください。")

    fullscreen = merged["fullscreen"]
    if not isinstance(fullscreen, bool):
        raise ValueError("fullscreen は true / false で指定してください。")

    return AppConfig(
        universe=universe,
        start_address=start_address,
        glow_quality=glow_quality,
        frost_strength=frost_strength,
        frost_spread=frost_spread,
        artnet_port=artnet_port,
        http_host=http_host.strip(),
        http_port=http_port,
        web_password=web_password,
        fullscreen=fullscreen,
    )


def default_config_path() -> Path:
    """既定の設定ファイルパスを返す。"""
    return Path.cwd() / "config.json"


def _salvage_web_password(raw_text: str | None) -> tuple[str, bool]:
    """
    壊れた設定ファイルから web_password だけを安全に取り出す。
    JSON 辞書として解釈でき web_password の有無・型が確定できた場合は (password, True)、
    解釈できなかった場合は ("", False) を返す。
    """
    if raw_text is None:
        return "", False
    try:
        data = json.loads(raw_text)
    except (json.JSONDecodeError, TypeError):
        return "", False
    if not isinstance(data, dict):
        return "", False
    if "web_password" not in data:
        return "", True
    pw = data["web_password"]
    if isinstance(pw, str):
        return pw, True
    return "", False


def load_or_create_config(path: Path) -> AppConfig:
    """設定ファイルを読み込む。存在しない場合は既定値で新規作成する。"""
    if not path.exists():
        cfg = AppConfig()
        save_config(path, cfg)
        return cfg

    raw_text = path.read_text(encoding="utf-8")
    data = json.loads(raw_text)
    return validate_config(data)


def _backup_broken_config(path: Path, bad_path: Path) -> Path | None:
    """壊れた設定ファイルを .bad に退避する（既存の .bad があれば日時付きで残す）。"""
    if bad_path.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        archived = bad_path.with_name(f"{bad_path.name}.{stamp}")
        suffix = 1
        while archived.exists():
            archived = bad_path.with_name(f"{bad_path.name}.{stamp}_{suffix}")
            suffix += 1
        try:
            os.replace(bad_path, archived)
        except OSError:
            pass
    try:
        os.replace(path, bad_path)
        return bad_path
    except OSError:
        return None


def load_config_with_fallback(path: Path) -> ConfigLoadResult:
    """
    設定ファイルを読み込む。
    破損や不正値がある場合は config.json を上書きせず .bad に退避し、
    メモリ上の既定値で起動する（web_password が読めれば引き継ぎ、読めなければ Web 変更をロックする）。
    """
    bad_path = path.with_name(f"{path.name}.bad")

    if not path.exists():
        if bad_path.exists():
            raw_bad: str | None = None
            try:
                raw_bad = bad_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                pass
            pw, pw_known = _salvage_web_password(raw_bad)
            warning = (
                f"{path.name} が存在せず、退避された {bad_path.name} が残っているため既定値で起動しました"
                "（修正して戻すまで警告が表示されます）"
            )
            if not pw_known:
                warning += "。認証設定を確認できないため Web からの設定変更をロックしています。"
            return ConfigLoadResult(
                config=AppConfig(web_password=pw),
                warning=warning,
                backup_path=bad_path,
                web_write_locked=not pw_known,
            )

        cfg = AppConfig()
        try:
            save_config(path, cfg)
        except OSError:
            pass
        return ConfigLoadResult(config=cfg)

    raw_text: str | None = None
    try:
        raw_text = path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
        return ConfigLoadResult(config=validate_config(data))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        pw, pw_known = _salvage_web_password(raw_text)
        backed_up = _backup_broken_config(path, bad_path)

        if backed_up is not None:
            warning = (
                f"{path.name} の読み込みに失敗したため既定値で起動しました"
                f"（元のファイルは {backed_up.name} に退避）: {error}"
            )
        else:
            warning = (
                f"{path.name} の読み込みに失敗したため既定値で起動しました: {error}"
            )
        if not pw_known:
            warning += "（認証設定を確認できないため Web からの設定変更をロックしています）"

        return ConfigLoadResult(
            config=AppConfig(web_password=pw),
            warning=warning,
            backup_path=backed_up,
            web_write_locked=not pw_known,
        )


def save_config(path: Path, cfg: AppConfig) -> None:
    """設定を一時ファイル経由で原子的に保存する。"""
    validate_dmx_patch(cfg.universe, cfg.start_address)
    validate_glow_quality(cfg.glow_quality)
    validate_frost_strength(cfg.frost_strength)
    validate_frost_spread(cfg.frost_spread)
    validate_port(cfg.artnet_port, "artnet_port")
    validate_port(cfg.http_port, "http_port")

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    payload = json.dumps(asdict(cfg), indent=2, ensure_ascii=False) + "\n"
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, path)
