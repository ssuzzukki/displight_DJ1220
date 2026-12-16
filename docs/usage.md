# 使い方ガイド

`displight_DJ1220` を Raspberry Pi に導入して、本番で LAN 経由から操作・監視するまでの手順をまとめたガイドです。

- [1. 用意するもの](#1-用意するもの)
- [2. Raspberry Pi の準備とインストール](#2-raspberry-pi-の準備とインストール)
- [3. はじめての起動](#3-はじめての起動)
- [4. ネットワークの準備とファイアウォール](#4-ネットワークの準備とファイアウォール)
- [5. ブラウザ操作画面の使い方](#5-ブラウザ操作画面の使い方)
- [6. 照明卓へのパッチ（RGB OCT 26ch）](#6-照明卓へのパッチrgb-oct-26ch)
- [7. 散乱光（グロー）の負荷調整](#7-散乱光グローの負荷調整)
- [8. 電源投入での自動起動設定](#8-電源投入での自動起動設定)
- [9. 本番前のチェックリスト](#9-本番前のチェックリスト)
- [10. 困ったとき](#10-困ったとき)

---

## 1. 用意するもの

| もの | 内容 |
| --- | --- |
| Raspberry Pi | Raspberry Pi OS（Desktop 版、Bookworm 以降・Python `3.11` 以上推奨） |
| ディスプレイ | Raspberry Pi に HDMI 接続した照明用ディスプレイ 1 台 |
| 照明卓（または PC ソフト） | Art-Net（ArtDMX / UDP `6454`）を送信できる環境 |
| 操作用端末 | ブラウザが使える PC / スマートフォン / タブレット |
| ネットワーク | ラズパイ・照明卓・操作用端末が同じ LAN に接続されていること（有線 LAN 推奨） |

---

## 2. Raspberry Pi の準備とインストール

### 2.1 コードの配置と Tkinter の導入

Raspberry Pi OS Bookworm の標準 `python3`（3.11）を使う場合、`python3-tk` パッケージが必要です。

```bash
sudo apt update && sudo apt install -y python3-tk
cd ~
git clone <リポジトリURL> displight_DJ1220
```

> `uv` 環境を使う場合は `uv sync` だけで仮想環境を構築できます（外部パッケージ依存はありません）。

### 2.2 画面の自動消灯（スクリーンブランキング）を無効にする

Raspberry Pi OS は既定で無操作時に画面を消灯します。照明用途では本番中に映像が消えてしまうため、**必ず事前に無効化**してください。

```bash
sudo raspi-config
# 1. Display Options を選択
# 2. Screen Blanking を選択
# 3. No を選択して再起動
```

X11 環境でさらに確実に抑止したい場合は、自動起動スクリプト側で `xset s off -dpms` や `xset s noblank` を併用することもできます。

### 2.3 単一実行ファイルとして出力・配置する（任意）

ソース一式ではなく 1 ファイルの実行形式で持ち歩きたい場合は、次のいずれかを作成できます。

- **単一 Windows `.exe`（Windows PC 上でビルド）**：
  リポジトリ直下の `displight-dj1220.spec` を使って `dist/displight-dj1220.exe` を生成できます。

  ```powershell
  uv run --with "pyinstaller>=6.0" pyinstaller --clean --noconfirm displight-dj1220.spec
  .\dist\displight-dj1220.exe --windowed
  ```

- **単一ネイティブバイナリ（Pi 実機でビルド、Python 環境不要で起動可能）**：
  Raspberry Pi 上でリポジトリ内から実行します（事前に `python3-tk` が必要です）。

  ```bash
  cd ~/displight_DJ1220
  bash scripts/build_pi.sh
  # dist/displight-dj1220 が生成されます
  ./dist/displight-dj1220 --windowed
  ```

- **単一 `.pyz` ファイル（Windows PC からも作成可能）**：
  手元の Windows PC または Linux で生成し、できた `dist/displight-dj1220.pyz` を Raspberry Pi にコピーして使います（Pi 側には `python3` 3.11 以上と `python3-tk` が必要です）。

  ```bash
  python scripts/build_pyz.py
  ```

  Raspberry Pi にコピーしたあとは実行権限を付けて起動します（設定ファイルはカレントディレクトリの `config.json` または `--config` で指定したパスが使われます）：

  ```bash
  chmod +x ~/displight-dj1220.pyz
  ~/displight-dj1220.pyz --config "$HOME/displight_DJ1220/config.json"
  ```

---

## 3. はじめての起動

最初はモニターを確認しながらテスト起動します。

```bash
cd ~/displight_DJ1220
PYTHONPATH=src python3 -m displight_dj1220 --windowed
```

起動するとコンソールに次のようなログが出ます。

```text
[Displight DJ1220] RGB OCT (26ch) 起動: Universe=0, StartAddress=1, Glow=high, Frost=0.45/0.45, Art-Net UDP=6454
[Displight DJ1220] Web設定画面: http://192.168.1.50:8080/
[Displight DJ1220] Web設定画面: http://raspberrypi.local:8080/
[Displight DJ1220] Web設定画面: http://127.0.0.1:8080/
```

- 初回起動時は `config.json` が既定値で自動作成されます。
- `--windowed` を外して起動すると、最初から**フルスクリーン＋マウスカーソル非表示**で起動します。
- 終了するときはウィンドウにフォーカスした状態で `Ctrl+Q`、またはコンソールで `Ctrl+C` を押します（フルスクリーンで起動したとき（`fullscreen: true` かつ `--windowed` なし）は誤操作防止のため `Esc` キーは無効です。`--windowed` または `fullscreen: false` でウィンドウ起動したときのみ `F11` / `Esc` で全画面を切り替えられます）。

---

## 4. ネットワークの準備とファイアウォール

### 使用ポート

| ポート | 用途 |
| --- | --- |
| UDP `6454` | Art-Net（ArtDMX）の受信 |
| TCP `8080` | ブラウザ操作画面・設定 API（`config.json` の `http_port` で変更可） |

### 他端末から接続するときの注意

- 既定では `http_host` が `"0.0.0.0"` のため、同じ LAN 内の別 PC やスマホから `http://<ラズパイのIP>:8080/` または `http://<ホスト名>.local:8080/` で接続できます。
- Raspberry Pi 側で `ufw` 等のファイアウォールを有効にしている場合は、`8080/tcp` と `6454/udp` を許可してください。
- Windows PC 上でテスト起動する場合は、初回起動時の Windows Defender ファイアウォール確認で「プライベート ネットワーク」を許可しないと他の PC から開けません。

### パスワード保護（任意）

既定では認証なしで LAN 内の誰でも設定を変更できます。イベント会場などで共有 LAN に繋ぐ場合は、`config.json` に `web_password` を設定して再起動してください。

```json
{
  "universe": 0,
  "start_address": 1,
  "glow_quality": "high",
  "frost_strength": 0.45,
  "frost_spread": 0.45,
  "artnet_port": 6454,
  "http_host": "0.0.0.0",
  "http_port": 8080,
  "web_password": "your-password-here",
  "fullscreen": true
}
```

- ブラウザで開くと HTTP Basic 認証のダイアログが出ます（ユーザー名は任意の文字列、パスワードは `web_password` の値を入力）。
- **注意**: HTTP 通信のためパスワードは LAN 上を平文で流れます。会場 LAN 内での簡易保護として使ってください。

---

## 5. ブラウザ操作画面の使い方

コンソールに表示された URL（例: `http://192.168.1.50:8080/`）を、照明卓 PC やスマホのブラウザで開きます。

### 5.1 上部ステータスバッジ

| 表示 | 意味 |
| --- | --- |
| `U0 受信中`（緑） | パッチ中の Universe に 2.5 秒以内で Art-Net が届いている |
| `U0 未受信（他 U1 は受信中）`（黄） | 他の Universe には届いているが、設定中の Universe と一致していない（卓との Universe 番号ずれを確認） |
| `U0 信号途絶`（黄） | 一度は届いたが 2.5 秒以上信号が止まっている |
| `Art-Net 待機中`（灰） | 起動後まだ一度も Art-Net を受信していない |
| `受信エラー: ...`（赤） | Art-Net UDP ポート（既定 `6454`）の待ち受けに失敗している（他プロセスとのポート競合など） |
| `本体と通信できません`（赤） | アプリ本体が停止しているか、ブラウザ端末とのネットワーク接続が切れている |

### 5.2 DMX パッチ・描画設定

- **Universe (`0`〜`32767`)**: 受信する Art-Net Universe（0 始まり）。
- **Start address (`1`〜`487`)**: `RGB OCT` の開始チャンネル。入力すると下に `使用範囲: CH 001 ～ 026 (26ch)` が表示されます。
- **散乱光 (グロー) 負荷**: `off` / `low` / `high` から選択できます。
- **フロスト強さ (`0.00`〜`2.00`)**: 散乱光の濃さ（明るさ倍率、既定 `0.45`）をスライダーまたは数値入力で調整できます（`0.00` にするとグロー計算もスキップします）。
- **フロスト広がり (`0.25`〜`2.00`)**: 散乱光のぼけ幅倍率（既定 `0.45`）をスライダーまたは数値入力で調整できます。
- **保存して反映**: 押した瞬間にエラーがなければ `config.json` へ安全に保存され、映像を止めずに即時反映されます。

> `artnet_port`、`http_host`、`http_port`、`web_password`、`fullscreen` はブラウザから誤って変更して接続不能になるのを防ぐため、Web 画面からは変更できません。変更したい場合は `config.json` を直接編集してアプリを再起動してください。

### 5.3 Art-Net モニター

- **パッチ中 Universe 受信 / 全 Universe 最終受信 / 送信元 IP / 総パケット数** を 0.25 秒ごとに更新表示します。
- 下段の 512ch 表には `001`〜`512` チャンネルの値が `000`〜`255` で並び、現在パッチ中の 26ch 範囲が青枠で強調表示されます。
- **表示 Universe** を変えると、別の Universe に信号が来ていないかもその場で確認できます（**設定中 Universe に合わせる** で元に戻せます）。

---

## 6. 照明卓へのパッチ（RGB OCT 26ch）

### 6.1 Universe 番号の数え方に注意

`displight_DJ1220` の Universe は **0 始まり** です。

| `displight_DJ1220` | Art-Net（Net / Sub-Net / Universe） | 1 始まり表記のソフト（例: `ProjectorBeam`） |
| --- | --- | --- |
| `0` | `0:0:0` | `1` |
| `1` | `0:0:1` | `2` |

### 6.2 チャンネル配置とセグメント位置

画面の 4列×2段の 8 セグメントは、**左上から右下へ横順**に並んでいます。

```text
+--------+--------+--------+--------+
| Seg 1  | Seg 2  | Seg 3  | Seg 4  |   CH1-3,  CH4-6,  CH7-9,  CH10-12
+--------+--------+--------+--------+
| Seg 5  | Seg 6  | Seg 7  | Seg 8  |   CH13-15, CH16-18, CH19-21, CH22-24
+--------+--------+--------+--------+
```

| 相対 ch | 機能 | 値と動作 |
| --- | --- | --- |
| 1–3 | Seg 1 (Red / Green / Blue) | `0`〜`255` |
| 4–6 | Seg 2 (Red / Green / Blue) | `0`〜`255` |
| 7–9 | Seg 3 (Red / Green / Blue) | `0`〜`255` |
| 10–12 | Seg 4 (Red / Green / Blue) | `0`〜`255` |
| 13–15 | Seg 5 (Red / Green / Blue) | `0`〜`255` |
| 16–18 | Seg 6 (Red / Green / Blue) | `0`〜`255` |
| 19–21 | Seg 7 (Red / Green / Blue) | `0`〜`255` |
| 22–24 | Seg 8 (Red / Green / Blue) | `0`〜`255` |
| 25 | Master Dimmer | `0` = 消灯、`255` = 最大（全セグメントに乗算） |
| 26 | Strobe | `0` = 常時点灯、`1`〜`255` = 約 `1`〜`20Hz`（デューティ比 50%） |

> Master Dimmer（CH25）が `0` のままだと RGB 値を上げても発光しないため、卓側で CH25 を上げるのを忘れないでください。

---

## 7. 散乱光（グロー）の負荷調整

`RGB OCT` は周囲への散乱光（フロスト）画像を計算するため、Raspberry Pi では負荷設定（`glow_quality`）によってフレームレートとストロボの追従性が変わります。

| 設定値 | 内容 | 目安 |
| --- | --- | --- |
| `high`（既定） | 最大 16,000px、最小ズーム 2、最大 30Hz 更新 | 高精細な散乱光（既定値） |
| `low` | 最大 6,000px、最小ズーム 3、最大 20Hz 更新 | 見た目と負荷のバランスを取った軽量設定（Pi で負荷が高い場合向け） |
| `off` | グロー計算を完全に停止（8 セグメント角丸正方形のみ描画） | 最も軽量。Pi でストロボ 20Hz や滑らかなフェードを最優先したい場合 |

実機でストロボを速く点滅させたりフェードを動かしながら、Web 設定画面から `glow_quality` や「フロスト強さ（`frost_strength`）」「フロスト広がり（`frost_spread`）」を切り替えて、見た目と負荷のバランスを調整してください。起動時だけ一時的に試したい場合は `--frost-strength 0.6 --frost-spread 0.8` のように CLI オプションでも指定できます。

---

## 8. 電源投入での自動起動設定

ディスプレイを接続した状態で、電源を入れるだけで自動起動させる手順です。

1. `sudo raspi-config` → `System Options` → `Boot / Auto Login` → **`Desktop Autologin`** を有効にする。
2. お使いのデスクトップセッションに合わせて自動起動を設定する。

### 第一候補：`.desktop` ファイルを使う場合（推奨）

`~/.config/autostart/displight-dj1220.desktop`（フォルダが無ければ `mkdir -p ~/.config/autostart`）を作成します：

```ini
[Desktop Entry]
Type=Application
Name=Displight DJ1220
Exec=/bin/sh -c 'cd "$HOME/displight_DJ1220" && PYTHONPATH=src python3 -m displight_dj1220 --config "$HOME/displight_DJ1220/config.json"'
X-GNOME-Autostart-enabled=true
```

### 第二候補：Wayland (`labwc`) の `autostart` を使う場合

Raspberry Pi OS Bookworm（既定 Wayland / `labwc`）では、ユーザー側の `~/.config/labwc/autostart` が存在するとシステム側の `/etc/xdg/labwc/autostart`（タスクバー起動や `.desktop` 自動起動処理）が読み込まれなくなります。  
そのため新規作成するときは **必ずシステム側のファイルをコピーしてから末尾に追記** してください：

```sh
mkdir -p ~/.config/labwc
if [ ! -f ~/.config/labwc/autostart ] && [ -f /etc/xdg/labwc/autostart ]; then
  cp /etc/xdg/labwc/autostart ~/.config/labwc/autostart
fi
echo 'cd "$HOME/displight_DJ1220" && PYTHONPATH=src python3 -m displight_dj1220 --config "$HOME/displight_DJ1220/config.json" &' >> ~/.config/labwc/autostart
```

> **重要**: 設定後は必ず一度 `sudo reboot` で再起動し、全画面表示とカーソル非表示、ブラウザからの接続まで実機で確認してください。`systemd --user` を使う場合は `default.target` ではなく `WantedBy=graphical-session.target` / `PartOf=graphical-session.target` に結びつけ、GUI 用環境変数（`DISPLAY=:0` 等）が渡ることを確認してください。

---

## 9. 本番前のチェックリスト

- [ ] Raspberry Pi の **Screen Blanking（画面自動消灯）が無効** になっている
- [ ] 再起動して自動で **フルスクリーン＆カーソル非表示** で立ち上がる
- [ ] 別端末のブラウザから `http://<ラズパイIP>:8080/` が開ける
- [ ] 卓から信号を出した状態で、Web 画面が **`U<設定番号> 受信中`（緑）** になっている
- [ ] Seg 1（左上）〜 Seg 8（右下）と Master Dimmer（CH25）、Strobe（CH26）が意図どおりに光る
- [ ] `glow_quality` が実機の負荷（フェードやストロボの滑らかさ）に合っている
- [ ] 共有 LAN の場合は `config.json` に `web_password` を設定済み

---

## 10. 困ったとき

### Web 画面は「受信中」なのに画面が真っ暗

1. 上部バッジが **`U0 未受信（他 U1 は受信中）`** のような黄色表示になっていないか確認してください（Universe が 0 始まりと 1 始まりで 1 ずれているケースが多いです）。
2. モニター表で CH25（Master Dimmer）の値が `000` になっていないか確認してください。

### ブラウザ上部に「config.json の読み込みに失敗したため既定値で起動しました」と出る

- 手書き編集した `config.json` に JSON 構文ミスや範囲外の値（例: `start_address: 500`）があったため、アプリが止まらないよう元のファイルを **`config.json.bad`** に退避して既定値で起動しています。
- 構文エラー等で認証設定を読めなかった場合は、不正な書き込みを防ぐため Web 画面からの設定変更がロックされます。`config.json.bad` を正しい JSON に直して `config.json` にリネームし、アプリを再起動してください。

### Web 画面が開けないが、照明は光っている

- コンソールログに `Web 設定画面を開始できませんでした` と出ていれば、他のプロセスが `8080` ポートを使っています（照明出力と Art-Net 受信は継続します）。`--port 8081` 等で起動するか、`config.json` の `http_port` を変更してください。
- ポート競合がないのに他端末から開けない場合は、ラズパイ／PC のファイアウォール（`8080/tcp`）や、別サブネット・Wi-Fi ゲストネットワークの端末間通信制限を確認してください。
