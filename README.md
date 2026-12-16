# displight_DJ1220

Raspberry Pi 単一ディスプレイ用の `RGB OCT`（26ch）仮想照明アプリケーションです。  
ランチャー画面を持たず、起動直後から全画面で灯体出力だけを行い、Universe / Start address / 散乱光（グロー）負荷の設定や Art-Net 受信状況の確認は同一 LAN 上のブラウザから行えます。

## ドキュメント

- [使い方ガイド](docs/usage.md)：ラズパイの準備、画面消灯無効化、LAN 経由の操作、照明卓へのパッチ、自動起動、トラブルシューティングまで

## 主な特徴

- **ランチャーなし・1 ウィンドウ**: 起動時からフルスクリーン＋カーソル非表示で `RGB OCT`（4列×2段の 8 分割 RGB＋フロスト表現）のみを表示します。
- **ネットワーク経由で設定・監視**: 内蔵 Web サーバー（既定 `http://<ラズパイIP>:8080/`）から `Universe`、`Start address`、`glow_quality`（`off` / `low` / `high`）、`frost_strength`（`0.0`〜`2.0`）、`frost_spread`（`0.25`〜`2.0`）をリアルタイム変更して `config.json` に保存でき、パッチ中 Universe ごとの Art-Net 受信状態と 512ch DMX 値も確認できます。
- **現場向けフェイルセーフ**: `config.json` が破損していても `config.json` を上書きせず `config.json.bad` に退避してメモリ上の既定値で起動します（`web_password` が読めれば引き継ぎ、読めない場合は Web 変更をロックします。すでに `.bad` がある場合は日時付き名前に繰り上げて前のファイルも残します）。警告やロックを解除するには `config.json.bad` を修正して `config.json` に戻してから再起動してください。Web ポートが使用中でも照明表示は継続します。
- **外部ランタイム依存なし**: Python `3.11` 以上の標準ライブラリ（`tkinter`, `socket`, `http.server`, `threading` 等）のみで動作します。

## クイックスタート

### Raspberry Pi OS（Bookworm 標準 `python3`）の場合

```bash
sudo apt update && sudo apt install -y python3-tk
cd ~/displight_DJ1220
PYTHONPATH=src python3 -m displight_dj1220
```

### `uv` を使う場合

```bash
uv sync
uv run displight-dj1220
```

開発・動作確認用にウィンドウモードで起動する場合：

```bash
PYTHONPATH=src python3 -m displight_dj1220 --windowed
# または
uv run displight-dj1220 --windowed
```

## CLI オプション・操作

| オプション | 内容 |
| --- | --- |
| `--config <パス>` | 設定ファイル `config.json` のパス（既定: カレントディレクトリの `config.json`） |
| `--windowed` | フルスクリーンにせず `800x600` のウィンドウで起動（`F11` / `Esc` で全画面切替可） |
| `--port <番号>` | Web 設定画面の待ち受けポートを一時的に上書き |
| `--frost-strength <値>` | フロスト強さ倍率 (`0.0`〜`2.0`) を起動中のみ一時的に上書き |
| `--frost-spread <値>` | フロスト広がり倍率 (`0.25`〜`2.0`) を起動中のみ一時的に上書き |

終了ショートカット：`Ctrl+Q`（またはコンソールから `Ctrl+C`）

## 設定ファイル（`config.json`）

初回起動時にカレントディレクトリ（または `--config` で指定した場所）に自動生成されます。見本は [config.example.json](config.example.json) を参照してください。

| キー | 既定値 | 変更方法 | 内容 |
| --- | --- | --- | --- |
| `universe` | `0` | Web UI / ファイル | 受信する Art-Net Universe（**0 始まり**: `0`〜`32767`） |
| `start_address` | `1` | Web UI / ファイル | 開始アドレス（`1`〜`487`、26ch 使用） |
| `glow_quality` | `"high"` | Web UI / ファイル | 散乱光負荷（`"off"` / `"low"` / `"high"`） |
| `frost_strength` | `0.45` | Web UI / ファイル | フロスト強さ倍率（`0.0`〜`2.0`、`0.0` でグロー非表示） |
| `frost_spread` | `0.45` | Web UI / ファイル | フロスト広がり倍率（`0.25`〜`2.0`） |
| `artnet_port` | `6454` | ファイル編集＋再起動 | Art-Net UDP 待ち受けポート |
| `http_host` | `"0.0.0.0"` | ファイル編集＋再起動 | Web 設定画面の待ち受け IP |
| `http_port` | `8080` | ファイル編集＋再起動 | Web 設定画面の待ち受けポート |
| `web_password` | `""` | ファイル編集＋再起動 | 空なら認証なし。文字列を指定すると HTTP Basic 認証（平文 HTTP） |
| `fullscreen` | `true` | ファイル編集＋再起動 | 起動時フルスクリーン（`--windowed` で一時無効化） |

## 実行ファイルの出力（Windows `.exe` / Linux / Raspberry Pi 向け）

用途に合わせて単一実行ファイルを作成できます（出力先はいずれも `dist/`）。

### 1. Windows 向け単一 `.exe`（PyInstaller）

Windows 上で `uv` を使って `displight-dj1220.spec` から単一実行ファイル `dist/displight-dj1220.exe` を作成できます（`uv` を使わない場合は `python -m pip install "pyinstaller>=6.0"` のあと `python -m PyInstaller --clean --noconfirm displight-dj1220.spec` を実行してください）。

```powershell
uv run --with "pyinstaller>=6.0" pyinstaller --clean --noconfirm displight-dj1220.spec
.\dist\displight-dj1220.exe --windowed
```

### 2. 単一 `.pyz` 実行ファイル（Windows / Linux どこからでも作成可）

Windows PC 上からも標準ライブラリだけで 1 ファイル形式の `dist/displight-dj1220.pyz` を作成できます。Raspberry Pi 側に `python3`（3.11 以上）と `python3-tk` が入っていれば、ファイルをコピーするだけで起動できます。

```bash
python scripts/build_pyz.py
```

Raspberry Pi 側での起動例：

```bash
chmod +x displight-dj1220.pyz
./displight-dj1220.pyz
```

### 3. Linux / Raspberry Pi 向け単一ネイティブバイナリ（PyInstaller）

OS・CPU アーキテクチャが異なるため Windows から Linux 用バイナリは生成できませんが、Linux PC（x86_64）や Raspberry Pi 実機上でビルドすると `dist/displight-dj1220`（ELF 単一実行ファイル）を作成できます。

事前に Python 3.11 以上と Tkinter を用意してください（Debian / Ubuntu / Raspberry Pi OS の場合）：

```bash
sudo apt update && sudo apt install -y python3-tk
```

**方法 A：同梱スクリプトを使う場合（`uv` / システム PyInstaller / 一時 venv を自動利用）**

```bash
bash scripts/build_pi.sh
./dist/displight-dj1220 --windowed
```

**方法 B：`uv` や `PyInstaller` を直接実行する場合**

```bash
# uv を使う場合
uv run --with "pyinstaller>=6.0" pyinstaller --clean --noconfirm displight-dj1220.spec
./dist/displight-dj1220 --windowed

# venv + pip でビルドする場合
python3 -m venv .venv
.venv/bin/pip install "pyinstaller>=6.0"
.venv/bin/pyinstaller --clean --noconfirm displight-dj1220.spec
./dist/displight-dj1220 --windowed
```

## ディレクトリ構成

```text
displight_DJ1220/
├─ config.example.json
├─ displight-dj1220.spec
├─ pyproject.toml
├─ README.md
├─ docs/
│  └─ usage.md
├─ scripts/
│  ├─ build_pi.sh
│  └─ build_pyz.py
├─ src/
│  └─ displight_dj1220/
│     ├─ __init__.py
│     ├─ __main__.py
│     ├─ app.py
│     ├─ artnet.py
│     ├─ config.py
│     ├─ index.html
│     ├─ rgboct.py
│     └─ web.py
└─ tests/
   └─ test_core.py
```

## テスト

```bash
python3 -m unittest discover -s tests -v
```
