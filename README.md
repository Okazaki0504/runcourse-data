# runcourse-data

ランニングコース提案アプリ「ランコース提案」が使う地域タイルを作り、Release で配信するリポジトリです。

- 道路・信号・景色のデータ：© OpenStreetMap contributors。Open Database License（ODbL）で提供します。
- 加工処理：`scripts/build_tiles.py`。`region.txt` に Geofabrik の地域名（例：`asia/japan`）を書いて push すると、GitHub Actions がタイルを作り、Release に置きます。

## 配信形式

- `index.json.gz`：タイル（z13）→（パック番号, 開始位置, 長さ）の索引
- `pack-NNN.bin`：タイルを raw DEFLATE で圧縮して連結したファイル。必要なタイルだけを HTTP の Range 指定で取得します。
