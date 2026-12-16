"""Raspberry Pi / 各環境向けの単一実行ファイル (.pyz) を生成するスクリプト。"""

from __future__ import annotations

import argparse
import shutil
import tempfile
import zipapp
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = REPO_ROOT / "dist" / "displight-dj1220.pyz"


def build_pyz(output_path: Path = DEFAULT_OUTPUT) -> Path:
    """src/displight_dj1220 から単一の圧縮 zipapp (.pyz) を生成する。"""
    source_pkg = REPO_ROOT / "src" / "displight_dj1220"
    if not source_pkg.is_dir():
        raise FileNotFoundError(f"パッケージディレクトリが見つかりません: {source_pkg}")

    output_path = output_path.resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp_dir:
        staging_root = Path(tmp_dir)
        target_pkg = staging_root / "displight_dj1220"
        shutil.copytree(
            source_pkg,
            target_pkg,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        zipapp.create_archive(
            staging_root,
            target=output_path,
            interpreter="/usr/bin/env python3",
            main="displight_dj1220:main",
            compressed=True,
        )

    try:
        output_path.chmod(0o755)
    except OSError:
        pass
    return output_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="displight-dj1220 の単一実行ファイル (.pyz) を生成します。"
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"出力先パス（既定: {DEFAULT_OUTPUT}）",
    )
    args = parser.parse_args()
    built = build_pyz(args.output)
    size_kb = built.stat().st_size / 1024.0
    print(f"[build_pyz] 生成完了: {built} ({size_kb:.1f} KB)")


if __name__ == "__main__":
    main()
