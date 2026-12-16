#!/usr/bin/env sh
set -eu

ROOT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT_DIR"

if [ "$(uname -s)" != "Linux" ]; then
    echo "[build_pi] このスクリプトは Raspberry Pi (Linux) 上で実行してください。" >&2
    exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
    echo "[build_pi] python3 が見つかりません。" >&2
    exit 1
fi

if ! python3 -c "import tkinter" >/dev/null 2>&1; then
    echo "[build_pi] tkinter が見つかりません。先に次を実行してください:" >&2
    echo "  sudo apt update && sudo apt install -y python3-tk" >&2
    exit 1
fi

if command -v uv >/dev/null 2>&1; then
    echo "[build_pi] uv + PyInstaller でビルドします..."
    uv run --with "pyinstaller>=6.0" pyinstaller --clean --noconfirm displight-dj1220.spec
elif python3 -m PyInstaller --version >/dev/null 2>&1; then
    echo "[build_pi] システムの PyInstaller でビルドします..."
    python3 -m PyInstaller --clean --noconfirm displight-dj1220.spec
else
    VENV_DIR="$ROOT_DIR/build/pyinstaller-venv"
    echo "[build_pi] 一時ビルド仮想環境 (build/pyinstaller-venv) に PyInstaller を導入してビルドします..."
    python3 -m venv "$VENV_DIR"
    "$VENV_DIR/bin/python" -m pip install --upgrade pip
    "$VENV_DIR/bin/python" -m pip install "pyinstaller>=6.0"
    "$VENV_DIR/bin/pyinstaller" --clean --noconfirm displight-dj1220.spec
fi

"$ROOT_DIR/dist/displight-dj1220" --help >/dev/null
echo "[build_pi] 生成完了: $ROOT_DIR/dist/displight-dj1220"
