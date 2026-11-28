#!/usr/bin/env python3
"""登記所備付地図データ（法務省・G空間情報センター）→ 筆の索引 CSV に変換する。

使い方:
    python3 tools/build_parcel_index.py 46215-3403-2026.zip  出力先ディレクトリ

入力: G空間情報センターの市町村単位ZIP（中に 46215-3403-NN.zip と search-list.csv）
出力: <市区町村コード>.pcl と .towns.json（町名ごとに読み出せる形式。write_index を参照）
      各町のCSVの列: 地番, 緯度, 経度, 面積(㎡), 外形
          外形 = 頂点の（緯度, 経度）を、代表点からの差（10万分の1度）の整数で並べた文字列

・公共座標系（1系〜）の図面だけ位置を出せる。任意座標系（公図など）は位置が無いので除外。
・面積は図面上の座標から計算した概算値（登記簿の地積ではない）。
・出典表示: 「登記所備付データ ○○市」（法務省）を加工して作成
"""
import csv
import gzip
import io
import math
import re
import sys
import zipfile
from pathlib import Path

from lxml import etree

NS_Z = "{http://www.moj.go.jp/MINJI/tizuzumen}"

# 公共座標系（JGD2000/2011 平面直角座標）の原点: (緯度, 経度)
ZONE_ORIGIN = {
    1: (33.0, 129.5),
    2: (33.0, 131.0),
    3: (36.0, 132.1666666667),
    4: (33.0, 133.5),
    5: (36.0, 134.3333333333),
    6: (36.0, 136.0),
    7: (36.0, 137.1666666667),
    8: (36.0, 138.5),
    9: (36.0, 139.8333333333),
    10: (40.0, 140.8333333333),
    11: (44.0, 140.25),
    12: (44.0, 142.25),
    13: (44.0, 144.25),
    14: (26.0, 142.0),
    15: (26.0, 127.5),
    16: (26.0, 124.0),
    17: (26.0, 131.0),
    18: (20.0, 136.0),
    19: (26.0, 154.0),
}

_A = 6378137.0
_F = 1 / 298.257222101
_M0 = 0.9999


def _tm_consts():
    n = _F / (2 - _F)
    a_ = _A / (1 + n) * (1 + n**2 / 4 + n**4 / 64)
    alpha = [
        None,
        n / 2 - 2 * n**2 / 3 + 5 * n**3 / 16 + 41 * n**4 / 180,
        13 * n**2 / 48 - 3 * n**3 / 5 + 557 * n**4 / 1440,
        61 * n**3 / 240 - 103 * n**4 / 140,
        49561 * n**4 / 161280,
    ]
    beta = [
        None,
        n / 2 - 2 * n**2 / 3 + 37 * n**3 / 96 - n**4 / 360,
        n**2 / 48 + n**3 / 15 - 437 * n**4 / 1440,
        17 * n**3 / 480 - 37 * n**4 / 840,
        4397 * n**4 / 161280,
    ]
    delta = [
        None,
        2 * n - 2 * n**2 / 3 - 2 * n**3 + 116 * n**4 / 45,
        7 * n**2 / 3 - 8 * n**3 / 5 - 227 * n**4 / 45,
        56 * n**3 / 15 - 136 * n**4 / 35,
        4279 * n**4 / 630,
    ]
    return n, a_, alpha, beta, delta


_N, _AA, _ALPHA, _BETA, _DELTA = _tm_consts()


def plane_to_latlon(x_north, y_east, zone):
    """平面直角座標（X=北, Y=東, m）→ (緯度, 経度)。"""
    lat0, lon0 = ZONE_ORIGIN[zone]
    lat0r = math.radians(lat0)
    e = math.sqrt(_F * (2 - _F))
    # 原点の子午線弧長
    t0 = math.sinh(math.atanh(math.sin(lat0r)) - e * math.atanh(e * math.sin(lat0r)))
    xi0 = math.atan(t0)
    s0 = xi0 + sum(_ALPHA[j] * math.sin(2 * j * xi0) for j in range(1, 5))
    s0 *= _M0 * _AA
    xi = (x_north + s0) / (_M0 * _AA)
    eta = y_east / (_M0 * _AA)
    xi_p = xi - sum(_BETA[j] * math.sin(2 * j * xi) * math.cosh(2 * j * eta) for j in range(1, 5))
    eta_p = eta - sum(_BETA[j] * math.cos(2 * j * xi) * math.sinh(2 * j * eta) for j in range(1, 5))
    chi = math.asin(math.sin(xi_p) / math.cosh(eta_p))
    lat = chi + sum(_DELTA[j] * math.sin(2 * j * chi) for j in range(1, 5))
    lon = math.radians(lon0) + math.atan2(math.sinh(eta_p), math.cos(xi_p))
    return math.degrees(lat), math.degrees(lon)


def _polygon_stats(pts):
    """面積と、内部にある代表点を返す。pts=[(x,y),...]（閉じていてもよい）。"""
    if len(pts) > 1 and pts[0] == pts[-1]:
        pts = pts[:-1]
    n = len(pts)
    if n < 3:
        return 0.0, None
    a2 = cx = cy = 0.0
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        c = x0 * y1 - x1 * y0
        a2 += c
        cx += (x0 + x1) * c
        cy += (y0 + y1) * c
    area = abs(a2) / 2
    if abs(a2) < 1e-9:
        return 0.0, None
    cx /= 3 * a2
    cy /= 3 * a2
    if _inside(cx, cy, pts):
        return area, (cx, cy)
    # 凹形などで重心が外に出た場合: 重心を通る水平線と辺の交点から内側の区間の中点を取る
    xs = []
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        if (y0 > cy) != (y1 > cy):
            xs.append(x0 + (cy - y0) * (x1 - x0) / (y1 - y0))
    xs.sort()
    best = None
    for i in range(0, len(xs) - 1, 2):
        w = xs[i + 1] - xs[i]
        if best is None or w > best[0]:
            best = (w, (xs[i] + xs[i + 1]) / 2)
    if best:
        return area, (best[1], cy)
    return area, (pts[0][0], pts[0][1])


def _inside(px, py, pts):
    ins = False
    n = len(pts)
    j = n - 1
    for i in range(n):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > py) != (yj > py) and px < (xj - xi) * (py - yi) / (yj - yi) + xi:
            ins = not ins
        j = i
    return ins


def _text(el, tag):
    c = el.find(tag)
    return (c.text or "").strip() if c is not None and c.text else ""


def parse_map_xml(fp, zone):
    """1枚の地図XML → [(所在, 地番, 緯度, 経度, 面積), ...]"""
    points = {}
    curves = {}
    surfaces = {}
    parcels = []
    for _, el in etree.iterparse(fp, events=("end",), huge_tree=True):
        tag = el.tag
        if tag == NS_Z + "GM_Point":
            x = el.find(f".//{NS_Z}X")
            y = el.find(f".//{NS_Z}Y")
            if x is not None and y is not None:
                points[el.get("id")] = (float(x.text), float(y.text))
            el.clear()
        elif tag == NS_Z + "GM_Curve":
            pts = []
            for col in el.iter(NS_Z + "GM_PointArray.column"):
                d = col.find(NS_Z + "GM_Position.direct")
                if d is not None:
                    pts.append((float(d.find(NS_Z + "X").text), float(d.find(NS_Z + "Y").text)))
                    continue
                ref = col.find(f".//{NS_Z}GM_PointRef.point")
                if ref is not None:
                    pts.append(ref.get("idref"))  # 後で点IDを座標に解決する
            ori = el.find(NS_Z + "GM_OrientablePrimitive.orientation")
            curves[el.get("id")] = (pts, (ori.text.strip() if ori is not None and ori.text else "+"))
            el.clear()
        elif tag == NS_Z + "GM_Surface":
            ring = []
            ext = el.find(f".//{NS_Z}GM_SurfaceBoundary.exterior")
            if ext is not None:
                for g in ext.iter(NS_Z + "GM_CompositeCurve.generator"):
                    ring.append(g.get("idref"))
            surfaces[el.get("id")] = ring
            el.clear()
        elif tag.endswith("}筆") or tag == "筆":
            ref = el.find("形状") if el.find("形状") is not None else None
            if ref is None:
                for c in el:
                    if c.tag.endswith("形状"):
                        ref = c
                        break
            sid = ref.get("idref") if ref is not None else None
            parcels.append(
                {
                    "oaza": _t(el, "大字名"),
                    "chome": _t(el, "丁目名"),
                    "koaza": _t(el, "小字名"),
                    "chiban": _t(el, "地番"),
                    "sid": sid,
                }
            )
            el.clear()
    out = []
    for p in parcels:
        ring = surfaces.get(p["sid"], [])
        pts = []
        for cid in ring:
            seg = curves.get(cid)
            if not seg:
                continue
            cp, ori = seg
            cp = [points.get(q) if isinstance(q, str) else q for q in cp]
            if any(q is None for q in cp):
                continue
            cp = list(reversed(cp)) if ori == "-" else cp
            if pts and cp and pts[-1] == cp[0]:
                cp = cp[1:]
            pts.extend(cp)
        area, rep = _polygon_stats(pts)
        if rep is None:
            continue
        lat, lon = plane_to_latlon(rep[0], rep[1], zone)
        lat, lon = round(lat, 6), round(lon, 6)
        name = p["oaza"] + p["chome"] + p["koaza"]
        out.append((name, p["chiban"], lat, lon, round(area, 1), _shape(pts, zone, lat, lon)))
    return out


def _rdp(points, tol):
    """頂点の間引き（Ramer-Douglas-Peucker）。points=[(x,y),...]（m単位の平面座標）。"""
    if len(points) < 4:
        return points
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        i, j = stack.pop()
        x1, y1 = points[i]
        x2, y2 = points[j]
        dx, dy = x2 - x1, y2 - y1
        norm = math.hypot(dx, dy)
        far, far_d = -1, 0.0
        for k in range(i + 1, j):
            x0, y0 = points[k]
            d = abs(dy * (x0 - x1) - dx * (y0 - y1)) / norm if norm else math.hypot(x0 - x1, y0 - y1)
            if d > far_d:
                far, far_d = k, d
        if far_d > tol:
            keep[far] = True
            stack.append((i, far))
            stack.append((far, j))
    return [pt for pt, flag in zip(points, keep) if flag]


def _shape(pts, zone, base_lat, base_lon):
    """外形の頂点を、代表点からの差（10万分の1度＝約1m）の整数列にして文字列で返す。

    頂点は0.4m以内の誤差で間引く。区域図（約1m四方）より細かい精度は要らないため。
    """
    if len(pts) > 1 and pts[0] == pts[-1]:
        pts = pts[:-1]
    pts = _rdp(list(pts) + [pts[0]], 0.4)[:-1]
    parts = []
    last = None
    for x, y in pts:
        la, lo = plane_to_latlon(x, y, zone)
        cell = (round(la * 1e5) - round(base_lat * 1e5), round(lo * 1e5) - round(base_lon * 1e5))
        if cell == last:
            continue
        last = cell
        parts.append(f"{cell[0]} {cell[1]}")
    return " ".join(parts)


def _t(el, name):
    for c in el:
        if c.tag.endswith(name) and c.tag.split("}")[-1] == name:
            return (c.text or "").strip()
    return ""


def _header(fp_bytes):
    head = fp_bytes[:6000].decode("utf-8", "ignore")
    m = re.search(r"<座標系>(.*?)</座標系>", head)
    name = re.search(r"<地図名>(.*?)</地図名>", head)
    city = re.search(r"<市区町村名>(.*?)</市区町村名>", head)
    return (m.group(1) if m else ""), (name.group(1) if name else ""), (city.group(1) if city else "")


def write_index(rows, out_dir, city_code):
    """筆の一覧を、町名ごとに別々にgzip圧縮して1つのファイルに並べる。

    <市区町村コード>.pcl        町名ごとのgzip（CSV: 地番,緯度,経度,面積,外形）を連結したもの
    <市区町村コード>.towns.json  {町名: [開始位置, 長さ]}。調べたい町名の部分だけを読み出せる
    """
    import json
    from collections import defaultdict

    out_dir = Path(out_dir)
    # 公共座標系と書かれていても座標が仮の値の図面があり、位置が遠く離れてしまう。
    # 市区町村の中央値から 1 度（約110km）以上離れた筆は、位置が信用できないので除く。
    if rows:
        lats = sorted(float(r[2]) for r in rows)
        lons = sorted(float(r[3]) for r in rows)
        mid_lat, mid_lon = lats[len(lats) // 2], lons[len(lons) // 2]
        rows = [r for r in rows if abs(float(r[2]) - mid_lat) < 1.0 and abs(float(r[3]) - mid_lon) < 1.0]
    by_town = defaultdict(list)
    for name, chiban, lat, lon, area, shape in rows:
        by_town[name].append((chiban, lat, lon, area, shape))
    path = out_dir / f"{city_code}.pcl"
    towns = {}
    with open(path, "wb") as f:
        for name in sorted(by_town):
            buf = io.StringIO()
            csv.writer(buf, lineterminator="\n").writerows(by_town[name])
            blob = gzip.compress(buf.getvalue().encode("utf-8"), 9, mtime=0)
            towns[name] = [f.tell(), len(blob)]
            f.write(blob)
    (out_dir / f"{city_code}.towns.json").write_text(
        json.dumps(towns, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )
    return path


def repack(csv_gz_path, out_dir):
    """旧形式（<コード>.csv.gz）を新形式に変換する。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    code = Path(csv_gz_path).name[:5]
    rows = []
    with gzip.open(csv_gz_path, "rt", encoding="utf-8", newline="") as f:
        reader = csv.reader(f)
        next(reader, None)
        for r in reader:
            rows.append((r[0], r[1], r[2], r[3], r[4], r[5] if len(r) > 5 else ""))
    name_file = Path(csv_gz_path).with_name(f"{code}.name")
    if name_file.exists():
        (out_dir / f"{code}.name").write_text(name_file.read_text(encoding="utf-8"), encoding="utf-8")
    return write_index(rows, out_dir, code)


def _work(args):
    """1枚の図面ZIP → (ファイル名, 座標系, 地図名, 市区町村名, 結果)。"""
    n, raw = args
    with zipfile.ZipFile(io.BytesIO(raw)) as inner:
        data = inner.read(inner.namelist()[0])
    coord, map_name, city = _header(data)
    m = re.match(r"公共座標(\d+)系", coord)
    if not m:
        return n, coord, map_name, city, None
    return n, coord, map_name, city, parse_map_xml(io.BytesIO(data), int(m.group(1)))


def convert(zip_path, out_dir, workers=4):
    from concurrent.futures import ProcessPoolExecutor

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    skipped = 0
    city_name = ""
    with zipfile.ZipFile(zip_path) as outer:
        names = sorted(n for n in outer.namelist() if n.endswith(".zip"))
        city_code = re.match(r"(\d{5})", Path(names[0]).name).group(1)
        # search-list: 図面ファイル+地番 → 地番区域（大字名が XML に無い場合の補完用）
        area_by_file = {}
        area_by_parcel = {}
        for n in outer.namelist():
            if n.endswith("search-list.csv"):
                txt = outer.read(n).decode("cp932", "ignore")
                for r in csv.reader(io.StringIO(txt)):
                    if len(r) >= 4 and r[0].endswith(".zip"):
                        area_by_file.setdefault(r[0], set()).add(r[2])
                        area_by_parcel.setdefault((r[0], r[3]), set()).add(r[2])
        jobs = ((n, outer.read(n)) for n in names)
        with ProcessPoolExecutor(workers) as pool:
            results = list(pool.map(_work, jobs, chunksize=1))
    for n, coord, map_name, city, res in results:
        city_name = city_name or city
    for n, coord, map_name, city, res in results:
        if res is None:
            skipped += 1
            continue
        areas = area_by_file.get(n, set())
        for name, chiban, lat, lon, area, shape in res:
            if chiban.startswith("地区外"):
                continue
            if not name:
                cand = area_by_parcel.get((n, chiban)) or areas
                name = sorted(cand)[0] if cand else ""
                if city_name and name.startswith(city_name):
                    name = name[len(city_name):]
                if not name:
                    continue
            rows.append((name, chiban, lat, lon, area, shape))
    path = write_index(rows, out_dir, city_code)
    (out_dir / f"{city_code}.name").write_text(city_name, encoding="utf-8")
    return path, len(rows), skipped


if __name__ == "__main__":
    if sys.argv[1].endswith(".csv.gz"):
        print(repack(sys.argv[1], sys.argv[2]))
        sys.exit(0)
    p, n, sk = convert(sys.argv[1], sys.argv[2])
    print(f"{p}: {n} 筆 / 位置を出せず除外した図面（任意座標系）{sk}枚")
