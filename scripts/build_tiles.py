"""OSM の日本データから、ランニングコース用の地域タイルを作る。

出力（out_dir）:
  pack-000.bin, pack-001.bin, ... : タイル（raw DEFLATE 圧縮した JSON）を連結したファイル（各 1.9GiB 未満）
  index.json.gz                    : タイル → (パック番号, 開始位置, 長さ) の索引
アプリは索引を取得し、必要なタイルだけを HTTP の Range 指定で読み取る。

タイル（z13 のスリッピータイル）の JSON 形式 v2:
  {"v":2,"z":13,"x":X,"y":Y,
   "roads":[[wayId,{tags},[[nodeId,latE6,lonE6,signal(0/1)],...]],...],
   "names":{"nodeId":"交差点名",...},
   "scenery":[[kind,closed(0/1),[[latE6,lonE6],...],name],...]}
  v2 で追加：道の名前（tags の name）、信号の交差点名（names）、景色の地物の名前（scenery の4番目）
  kind: park / water / coast / trees
道路と景色の判定条件は、アプリの Overpass 問い合わせ（CourseKit/OSM.swift）と合わせている。
出典: © OpenStreetMap contributors（ODbL）
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import shutil
import time
import zlib
from collections import defaultdict

import osmium

Z = 13
RUNNABLE = {
    "footway", "path", "pedestrian", "living_street", "residential", "unclassified", "service", "track",
    "cycleway", "tertiary", "tertiary_link", "secondary", "secondary_link", "primary", "primary_link", "steps",
}
KEEP_TAGS = ("highway", "name", "footway", "sidewalk", "sidewalk:both", "sidewalk:width", "sidewalk:both:width",
             "sidewalk:left:width", "sidewalk:right:width", "width", "lanes", "maxspeed", "bridge", "tunnel")
PACK_LIMIT = 1_900_000_000
SCENERY_CLIP_M = 200  # 大きな地物は、タイルの外側 200m までの点だけを残す


def tile_of(lat: float, lon: float) -> tuple[int, int]:
    n = 1 << Z
    x = int((lon + 180) / 360 * n)
    r = math.radians(lat)
    y = int((1 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2 * n)
    return x, y


def tile_bounds(x: int, y: int):
    n = 1 << Z
    def lat(yy): return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * yy / n))))
    return lat(y + 1), x / n * 360 - 180, lat(y), (x + 1) / n * 360 - 180  # south, west, north, east


def scenery_kind(t) -> str | None:
    nat, ww, lei, lu = t.get("natural"), t.get("waterway"), t.get("leisure"), t.get("landuse")
    if nat in ("coastline", "beach"): return "coast"
    if nat == "water" or ww in ("river", "canal", "stream"): return "water"
    if nat in ("tree_row", "tree"): return "trees"
    if lei in ("park", "garden") or nat == "wood" or lu in ("forest", "grass", "recreation_ground"): return "park"
    return None


class TileWriter:
    """タイルごとの一時ファイル（JSON Lines）に追記する。メモリを抑えるため一定量ごとに書き出す。"""
    def __init__(self, tmp: str):
        self.tmp, self.buf, self.size = tmp, defaultdict(list), 0
        os.makedirs(tmp, exist_ok=True)

    def add(self, tile, line: str):
        self.buf[tile].append(line)
        self.size += len(line)
        if self.size > 300_000_000:
            self.flush()

    def flush(self):
        for (x, y), lines in self.buf.items():
            with open(os.path.join(self.tmp, f"{x}_{y}.jsonl"), "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        self.buf.clear(); self.size = 0


class Handler(osmium.SimpleHandler):
    def __init__(self, writer: TileWriter):
        super().__init__()
        self.w = writer
        self.signals: set[int] = set()
        self.names: dict[int, str] = {}
        self.count = defaultdict(int)

    def node(self, n):
        t = n.tags
        if t.get("highway") == "traffic_signals" or t.get("crossing") == "traffic_signals":
            self.signals.add(n.id); self.count["signals"] += 1
            name = t.get("name")
            if name:
                self.names[n.id] = name; self.count["signal_names"] += 1
        if t.get("natural") == "tree" and n.location.valid():
            lat, lon = n.location.lat, n.location.lon
            self.w.add(tile_of(lat, lon), json.dumps(["s", "trees", 0, [[round(lat * 1e6), round(lon * 1e6)]], None]))
            self.count["trees"] += 1

    def way(self, w):
        t = w.tags
        hw = t.get("highway")
        pts = []
        for nd in w.nodes:
            if nd.location.valid():
                pts.append((nd.ref, nd.location.lat, nd.location.lon))
        if len(pts) < 2:
            return
        if hw in RUNNABLE and t.get("access") not in ("private", "no") and t.get("foot") != "no":
            tags = {k: t.get(k) for k in KEEP_TAGS if t.get(k) is not None}
            coords = [[ref, round(lat * 1e6), round(lon * 1e6), 1 if ref in self.signals else 0] for ref, lat, lon in pts]
            names = {str(ref): self.names[ref] for ref, _, _ in pts if ref in self.names}
            line = json.dumps(["r", w.id, tags, coords, names], ensure_ascii=False, separators=(",", ":"))
            for tile in {tile_of(lat, lon) for _, lat, lon in pts}:
                self.w.add(tile, line)
            self.count["roads"] += 1
            return
        kind = scenery_kind(t)
        if kind:
            closed = 1 if pts[0][0] == pts[-1][0] else 0
            tiles = {tile_of(lat, lon) for _, lat, lon in pts}
            small = len(tiles) <= 4
            for tile in tiles:
                if small:
                    keep = pts
                else:  # 大きな地物はタイル周辺の点だけ残す（面の内側判定は行わない）
                    s, wst, nth, e = tile_bounds(*tile)
                    m = SCENERY_CLIP_M / 111_320
                    keep = [p for p in pts if s - m <= p[1] <= nth + m and wst - m <= p[2] <= e + m]
                    if len(keep) < 2:
                        continue
                c = 1 if small and closed else 0
                self.w.add(tile, json.dumps(["s", kind, c, [[round(la * 1e6), round(lo * 1e6)] for _, la, lo in keep],
                                             t.get("name")], ensure_ascii=False, separators=(",", ":")))
            self.count[kind] += 1


def finalize(tmp: str, out: str):
    os.makedirs(out, exist_ok=True)
    index, packs = {}, []
    pack = None
    total_raw = total_comp = 0
    for name in sorted(os.listdir(tmp)):
        x, y = map(int, name[:-6].split("_"))
        roads, scenery, seen, names = [], [], set(), {}
        with open(os.path.join(tmp, name), encoding="utf-8") as f:
            for line in f:
                rec = json.loads(line)
                if rec[0] == "r":
                    if rec[1] in seen: continue
                    seen.add(rec[1]); roads.append(rec[1:4]); names.update(rec[4])
                else:
                    scenery.append(rec[1:])
        if not roads:
            continue  # 道路のないタイルは出さない
        data = json.dumps({"v": 2, "z": Z, "x": x, "y": y, "roads": roads, "names": names, "scenery": scenery},
                          ensure_ascii=False, separators=(",", ":")).encode()
        c = zlib.compressobj(9, zlib.DEFLATED, -15)  # raw DEFLATE（iOS の Compression で展開できる形式）
        comp = c.compress(data) + c.flush()
        if pack is None or pack.tell() + len(comp) > PACK_LIMIT:
            if pack: pack.close()
            packs.append(f"pack-{len(packs):03d}.bin")
            pack = open(os.path.join(out, packs[-1]), "wb")
        index[f"{x}/{y}"] = [len(packs) - 1, pack.tell(), len(comp)]
        pack.write(comp)
        total_raw += len(data); total_comp += len(comp)
    if pack: pack.close()
    with gzip.open(os.path.join(out, "index.json.gz"), "wt", encoding="utf-8") as f:
        json.dump({"v": 2, "z": Z, "created": time.strftime("%Y-%m-%d"), "packs": packs, "tiles": index}, f,
                  separators=(",", ":"))
    return len(index), total_raw, total_comp, packs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input", help=".osm.pbf または .osm")
    ap.add_argument("out")
    ap.add_argument("--tmp", default="tiles_tmp")
    a = ap.parse_args()
    t0 = time.time()
    shutil.rmtree(a.tmp, ignore_errors=True)
    w = TileWriter(a.tmp)
    h = Handler(w)
    h.apply_file(a.input, locations=True, idx="flex_mem")
    w.flush()
    t1 = time.time()
    n, raw, comp, packs = finalize(a.tmp, a.out)
    print(json.dumps({"counts": h.count, "tiles": n, "raw_mb": round(raw / 1e6, 1), "compressed_mb": round(comp / 1e6, 1),
                      "packs": packs, "parse_sec": round(t1 - t0), "finalize_sec": round(time.time() - t1)},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
