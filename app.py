import base64
import html
import io
import json
import math
import os
import re
import struct
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zlib

import pydeck as pdk
import streamlit as st
from PIL import Image

USER_AGENT = "sanrin-hazard-mini-tool/1.0 (local streamlit demo)"


def _setting(name: str, default: str = "") -> str:
    """環境変数、次に Streamlit の secrets から設定値を読む（どちらも無ければ default）。"""
    value = os.environ.get(name, "").strip()
    if value:
        return value
    try:
        return str(st.secrets.get(name, "") or "").strip()
    except Exception:  # secrets.toml が無い場合
        return default


def _normalized_url(url: str) -> str:
    """末尾の「/」を除く。スキームが無ければ https:// を付ける。"""
    url = url.strip()
    if not url:
        return ""
    if "://" not in url:
        url = "https://" + url
    return url.rstrip("/")


# 公開URLの既定値（自社サイトのURL）。自社サイト側（Firebase Hosting の redirects）が
# 実際のアプリへ転送するので、移転先が変わっても、お客様へ案内するURLは変わらない。
# 環境変数または secrets の APP_BASE_URL（このツール）、DOCS_APP_URL（書類作成ツール）で上書きできる。
_DEFAULT_APP_URL = "https://sanrin-partners.com/hazard"
_DEFAULT_DOCS_APP_URL = "https://sanrin-partners.com/shorui"
GSI_URL = "https://msearch.gsi.go.jp/address-search/AddressSearch"
GEONEX_LOOKUP_URL = "https://geonex-maps.com/lookup"
GEONEX_API_URL = "https://geonex-maps.com/api"
GEOLONIA_TOWN_URL = "https://japanese-addresses-v2.geoloniamaps.com/api/ja"
# 国土地理院 全国最新写真（シームレス）。出典表示が必要。
_AERIAL_MAP_STYLE = {
    "version": 8,
    "sources": {
        "gsi-aerial": {
            "type": "raster",
            "tiles": ["https://cyberjapandata.gsi.go.jp/xyz/seamlessphoto/{z}/{x}/{y}.jpg"],
            "tileSize": 256,
            "maxzoom": 18,
            "attribution": "国土地理院",
        }
    },
    "layers": [{"id": "gsi-aerial", "type": "raster", "source": "gsi-aerial"}],
}
# Streamlit の地図は mapStyle を文字列として読むため、スタイルJSONを data URL にする。
_AERIAL_MAP_STYLE_URL = "data:application/json," + urllib.parse.quote(
    json.dumps(_AERIAL_MAP_STYLE, ensure_ascii=False, separators=(",", ":"))
)
_KANA_ROWS = (
    ("あ", "ぁあぃいぅうぇえぉお"),
    ("か", "かがきぎくぐけげこご"),
    ("さ", "さざしじすずせぜそぞ"),
    ("た", "ただちぢっつづてでとど"),
    ("な", "なにぬねの"),
    ("は", "はばぱひびぴふぶぷへべぺほぼぽ"),
    ("ま", "まみむめも"),
    ("や", "ゃやゅゆょよ"),
    ("ら", "らりるれろ"),
    ("わ", "ゎわゐゑをん"),
)
_GOJUON_RANK = {
    char: index
    for index, char in enumerate("".join(chars for _, chars in _KANA_ROWS) + "ー・")
}
# 公開マップ画面が筆ポリゴン取得に使っているクライアントキー
GEONEX_API_KEY = "ab5eddf53320d70f0cf0c908d6b69e9179e14296752eb226c699fcbd6fa8874e"

# ページの設定
st.set_page_config(
    page_title="ハザード自動判定ツール",
    page_icon="🌲",
    layout="centered",
)


class GeocodeError(Exception):
    """住所から座標を取得できなかったときに使う。"""


def _compact(text: str) -> str:
    return "".join(text.split())


def _fetch_json(url: str):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise GeocodeError(
            f"位置情報サービスがエラーを返しました（HTTP {exc.code}）。しばらく待ってから再度お試しください。"
        ) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise GeocodeError(
            "位置情報サービスに接続できませんでした。ネットワークを確認して再度お試しください。"
        ) from exc
    except json.JSONDecodeError as exc:
        raise GeocodeError("位置情報サービスの応答を読み取れませんでした。") from exc


def _point_from_parcel_page(page_url: str) -> tuple[float, float] | None:
    """地番ページのリダイレクト先から、筆の代表点（緯度, 経度）を読む。"""

    class _StopRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(_StopRedirect)
    request = urllib.request.Request(page_url, headers={"User-Agent": USER_AGENT})
    try:
        with opener.open(request, timeout=20) as response:
            final_url = response.geturl()
    except urllib.error.HTTPError as exc:
        if exc.code not in {301, 302, 303, 307, 308}:
            return None
        location = exc.headers.get("Location")
        if not location:
            return None
        final_url = urllib.parse.urljoin(page_url, location)
    except (urllib.error.URLError, TimeoutError):
        return None

    query = urllib.parse.parse_qs(urllib.parse.urlparse(final_url).query)
    try:
        if "selpt" in query:
            lon_text, lat_text = query["selpt"][0].split(",")
            return float(lat_text), float(lon_text)
        if "fbbox" in query:
            lon1, lat1, lon2, lat2 = (float(value) for value in query["fbbox"][0].split(","))
            return (lat1 + lat2) / 2, (lon1 + lon2) / 2
    except (ValueError, IndexError):
        return None
    return None


def _geolonia_city_name(city: dict) -> str:
    name = (city.get("city") or "").strip()
    ward = (city.get("ward") or "").strip()
    county = (city.get("county") or "").strip()
    if ward:
        return f"{name}{ward}"
    if county:
        return f"{county}{name}"
    return name


def _read_json(url: str):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read().decode("utf-8"))


@st.cache_data(show_spinner=False, ttl=60 * 60 * 24)
def _geolonia_directory() -> dict:
    """登記所の一覧が取れないとき、住所データから都道府県と市区町村を組み立てる。"""
    try:
        payload = _read_json(f"{GEOLONIA_TOWN_URL}.json")
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, UnicodeError) as exc:
        raise GeocodeError("住所の一覧を取得できませんでした。") from exc
    prefectures = []
    cities: dict[str, list[dict]] = {}
    for row in payload.get("data") or []:
        name = (row.get("pref") or "").strip()
        code = str(row.get("code") or name)
        if not name:
            continue
        prefectures.append({"code": code, "name": name})
        city_rows = []
        for city in row.get("cities") or []:
            city_name = _geolonia_city_name(city)
            if not city_name:
                continue
            city_rows.append({"code": str(city.get("code") or city_name), "name": city_name})
        cities[name] = city_rows
    if not prefectures:
        raise GeocodeError("住所の一覧を取得できませんでした。")
    return {"prefectures": prefectures, "cities": cities}


@st.cache_data(show_spinner=False, ttl=60 * 60 * 24)
def _address_prefectures() -> list[dict]:
    payload = _fetch_geonex_api("/cascade/prefectures")
    items = []
    if isinstance(payload, dict):
        items = [
            {"code": str(item["code"]), "name": item["name"]}
            for item in payload.get("prefectures") or []
            if item.get("name") and item.get("code")
        ]
    if not items:
        items = _geolonia_directory()["prefectures"]
    if not items:
        raise GeocodeError("都道府県の一覧を取得できませんでした。")
    return items


@st.cache_data(show_spinner=False, ttl=60 * 60 * 24)
def _address_cities(pref_code: str, pref_name: str) -> list[dict]:
    payload = _fetch_geonex_api(f"/cascade/cities?pref_code={urllib.parse.quote(pref_code)}")
    items = []
    if isinstance(payload, dict):
        items = [
            {"code": str(item["code"]), "name": item["name"]}
            for item in payload.get("cities") or []
            if item.get("name") and item.get("code")
        ]
    if not items:
        items = _geolonia_directory()["cities"].get(pref_name) or []
    if not items:
        raise GeocodeError("市区町村の一覧を取得できませんでした。")
    return items


def _town_names_from_rows(rows: list) -> list[str]:
    """町名（大字・町）の一覧を作る。

    住所データに大字・町の行がある場合は、小字だけの行（甑島の「阿母」「芦浜」など）を除く。
    """
    dicts = [item for item in rows if isinstance(item, dict)]
    has_town_rows = any(item.get("name") or item.get("oaza_cho") for item in dicts)
    names = []
    seen = set()
    for item in dicts:
        name = (item.get("name") or item.get("oaza_cho") or "").strip()
        if not name and not has_town_rows:
            name = (item.get("koaza") or "").strip()
        if not name or name == "（地区なし）" or name in seen:
            continue
        seen.add(name)
        names.append(name)
    return names


@st.cache_data(show_spinner=False, ttl=60 * 60 * 24)
def _geolonia_towns(prefecture_name: str, city_name: str) -> list[str]:
    """住所データから町名（大字・町）の一覧を取る。小字だけの行は含めない。"""
    path = f"{urllib.parse.quote(prefecture_name)}/{urllib.parse.quote(city_name)}.json"
    try:
        payload = _read_json(f"{GEOLONIA_TOWN_URL}/{path}")
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, UnicodeError) as exc:
        raise GeocodeError("町名の一覧を取得できませんでした。") from exc
    names = _town_names_from_rows(payload.get("data") or [])
    if not names:
        raise GeocodeError("町名の一覧を取得できませんでした。")
    return names


@st.cache_data(show_spinner=False, ttl=60 * 60 * 24)
def _address_towns(city_code: str, prefecture_name: str, city_name: str) -> list[str]:
    """町名の一覧。geonex が使えないときは住所データ（大字・町のみ）で代用する。"""
    payload = _fetch_geonex_api(f"/cascade/oaza?city_code={urllib.parse.quote(city_code)}")
    names = _town_names_from_rows(payload.get("oaza") or []) if isinstance(payload, dict) else []
    if not names:
        names = _geolonia_towns(prefecture_name, city_name)
    if not names:
        raise GeocodeError("町名の一覧を取得できませんでした。")
    return names


@st.cache_data(show_spinner=False, ttl=60 * 60 * 24)
def _area_readings() -> dict:
    """都道府県と市区町村の読み。市区町村名は登記所データの表記に合わせる。"""
    request = urllib.request.Request(
        f"{GEOLONIA_TOWN_URL}.json",
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, UnicodeError):
        return {"prefectures": {}, "cities": {}}
    prefectures = {}
    cities: dict[str, dict[str, str]] = {}
    for row in payload.get("data") or []:
        prefecture_name = (row.get("pref") or "").strip()
        prefecture_kana = (row.get("pref_k") or "").strip()
        if prefecture_name and prefecture_kana:
            prefectures[prefecture_name] = prefecture_kana
        city_readings = {}
        for city in row.get("cities") or []:
            name = (city.get("city") or "").strip()
            reading = (city.get("city_k") or "").strip()
            ward = (city.get("ward") or "").strip()
            county = (city.get("county") or "").strip()
            if ward:
                name = f"{name}{ward}"
                reading = f"{reading}{(city.get('ward_k') or '').strip()}"
            elif county:
                name = f"{county}{name}"
            if name and reading and name not in city_readings:
                city_readings[name] = reading
        if prefecture_name:
            cities[prefecture_name] = city_readings
    return {"prefectures": prefectures, "cities": cities}


def _choice_index(options: list[str], preferred: str) -> int:
    if preferred in options:
        return options.index(preferred)
    return 0


def _to_hiragana(text: str) -> str:
    chars = []
    for char in text:
        code = ord(char)
        if 0x30A1 <= code <= 0x30F6:
            chars.append(chr(code - 0x60))
        else:
            chars.append(char)
    return "".join(chars)


def _kana_row(reading: str) -> str | None:
    hiragana = _to_hiragana(reading)
    if not hiragana:
        return None
    first = hiragana[0]
    for label, chars in _KANA_ROWS:
        if first in chars:
            return label
    return None


def _reading_key(reading: str) -> tuple[int, ...]:
    return tuple(_GOJUON_RANK.get(char, 10_000 + ord(char)) for char in _to_hiragana(reading))


@st.cache_data(show_spinner=False, ttl=60 * 60 * 24)
def _town_readings(prefecture_name: str, city_name: str) -> dict[str, str]:
    """町名の公式な読み（カタカナ）を、住所ベースレジストリ由来のデータから取る。"""
    path = f"{urllib.parse.quote(prefecture_name)}/{urllib.parse.quote(city_name)}.json"
    request = urllib.request.Request(
        f"{GEOLONIA_TOWN_URL}/{path}",
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, UnicodeError):
        return {}
    readings = {}
    for row in payload.get("data") or []:
        name = (row.get("oaza_cho") or row.get("koaza") or "").strip()
        kana = (row.get("oaza_cho_k") or row.get("koaza_k") or "").strip()
        if name and kana and name not in readings:
            readings[name] = kana
    return readings


def _town_reading(name: str, readings: dict[str, str]) -> str:
    recorded = readings.get(name)
    if recorded:
        return recorded
    if _kana_row(name):
        return name
    return ""


def _group_towns(names: list[str], readings: dict[str, str]) -> dict[str, list[str]]:
    grouped = {label: [] for label, _ in _KANA_ROWS}
    unread = []
    ranked = []
    for name in names:
        reading = _town_reading(name, readings)
        row = _kana_row(reading)
        if row is None:
            unread.append(name)
            continue
        ranked.append((row, _reading_key(reading), name))
    ranked.sort(key=lambda item: (item[1], item[2]))
    for row, _, name in ranked:
        grouped[row].append(name)
    if unread:
        grouped["他"] = sorted(unread)
    ordered = [label for label, _ in _KANA_ROWS if grouped[label]]
    if grouped.get("他"):
        ordered.append("他")
    return {label: grouped[label] for label in ordered}


def _town_label(name: str, readings: dict[str, str]) -> str:
    reading = _to_hiragana(_town_reading(name, readings))
    if not reading or reading == _to_hiragana(name):
        return name
    return f"{name}（{reading}）"


@st.cache_data(show_spinner=False, ttl=120)
def _geonex_online() -> bool:
    """GEONEXに今つながるか。つながらないときは、2分間は問い合わせを止めて、待ち時間を減らす。"""
    request = urllib.request.Request(
        f"{GEONEX_API_URL}/cascade/prefectures",
        headers={"User-Agent": USER_AGENT, "X-Geonex-Api-Key": GEONEX_API_KEY},
    )
    try:
        with urllib.request.urlopen(request, timeout=4):
            return True
    except urllib.error.HTTPError:
        return True  # サーバーは応答している
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _fetch_geonex_api(path: str):
    if not _geonex_online():
        return None
    request = urllib.request.Request(
        f"{GEONEX_API_URL}{path}",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "X-Geonex-Api-Key": GEONEX_API_KEY,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, UnicodeError):
        _geonex_online.clear()  # 次の問い合わせで、つながるかをもう一度確かめる
        return None


def _open_ring(ring: list) -> list[tuple[float, float]]:
    points = [(float(point[0]), float(point[1])) for point in ring if len(point) >= 2]
    if len(points) >= 2 and points[0] == points[-1]:
        points = points[:-1]
    return points


def _signed_area(points: list[tuple[float, float]]) -> float:
    if len(points) < 3:
        return 0.0
    origin_x, origin_y = points[0]
    area = 0.0
    shifted = [(lon - origin_x, lat - origin_y) for lon, lat in points]
    for index, (x1, y1) in enumerate(shifted):
        x2, y2 = shifted[(index + 1) % len(shifted)]
        area += x1 * y2 - x2 * y1
    return area / 2


def _point_inside(lon: float, lat: float, points: list[tuple[float, float]]) -> bool:
    inside = False
    previous = len(points) - 1
    for index, (xi, yi) in enumerate(points):
        xj, yj = points[previous]
        if (yi > lat) != (yj > lat):
            x_cross = (xj - xi) * (lat - yi) / (yj - yi) + xi
            if lon < x_cross:
                inside = not inside
        previous = index
    return inside


def _interior_point(
    points: list[tuple[float, float]], fallback: tuple[float, float]
) -> tuple[float, float]:
    """筆の内側にある重心を返す。重心が外なら fallback（緯度, 経度）。"""
    area = _signed_area(points)
    if area == 0:
        return fallback
    origin_x, origin_y = points[0]
    shifted = [(lon - origin_x, lat - origin_y) for lon, lat in points]
    centroid_x = 0.0
    centroid_y = 0.0
    for index, (x1, y1) in enumerate(shifted):
        x2, y2 = shifted[(index + 1) % len(shifted)]
        cross = x1 * y2 - x2 * y1
        centroid_x += (x1 + x2) * cross
        centroid_y += (y1 + y2) * cross
    divisor = 6 * area
    lon = centroid_x / divisor + origin_x
    lat = centroid_y / divisor + origin_y
    if _point_inside(lon, lat, points):
        return lat, lon
    return fallback


def _outer_ring(geometry: dict | None) -> list[tuple[float, float]] | None:
    if not isinstance(geometry, dict):
        return None
    coordinates = geometry.get("coordinates") or []
    if geometry.get("type") == "Polygon":
        polygons = [coordinates]
    elif geometry.get("type") == "MultiPolygon":
        polygons = coordinates
    else:
        return None
    rings = []
    for polygon in polygons:
        if not polygon:
            continue
        points = _open_ring(polygon[0])
        if len(points) >= 3:
            rings.append(points)
    if not rings:
        return None
    return max(rings, key=lambda ring: abs(_signed_area(ring)))


def _refine_parcel(lat: float, lon: float, expected_chiban: str) -> dict | None:
    """代表点の下にある筆ポリゴンを読み、筆の内側の中心へ寄せる。"""
    detail = _fetch_geonex_api(f"/parcels/at-point?lng={lon}&lat={lat}")
    if not isinstance(detail, dict) or not detail.get("id"):
        return None
    found_chiban = str(detail.get("chiban") or "")
    if expected_chiban and found_chiban and _compact(expected_chiban) != _compact(found_chiban):
        return None

    geometry = _fetch_geonex_api(f"/parcels/geom?pk={detail['id']}")
    ring = _outer_ring(geometry.get("geometry") if isinstance(geometry, dict) else None)
    if ring is None:
        return None

    center_lat, center_lon = _interior_point(ring, (lat, lon))
    return {
        "lat": center_lat,
        "lon": center_lon,
        "polygon": [[point[0], point[1]] for point in ring],
        "area_m2": detail.get("area_m2"),
        "full_address": detail.get("full_address") or "",
    }


def _view_for_points(lons: list[float], lats: list[float], zoom_floor: int) -> tuple[float, float, int]:
    mid_lat = (min(lats) + max(lats)) / 2
    mid_lon = (min(lons) + max(lons)) / 2
    lon_span = max(lons) - min(lons)
    lat_span = (max(lats) - min(lats)) / max(math.cos(math.radians(mid_lat)), 0.2)
    span = max(lon_span, lat_span, 1e-7)
    # 対象が画面の半分強を占める縮尺。離れた筆は町全体が見えるところまで引く。
    zoom = math.log2((360 * 2.2) / (span / 0.55))
    return mid_lat, mid_lon, int(max(zoom_floor, min(19, round(zoom))))


def _risk_colors(risk: str) -> tuple[list[int], list[int]]:
    if "安全" in risk:
        fill = [46, 168, 84, 120]
    elif "イエロー" in risk:
        fill = [250, 190, 0, 140]
    else:
        fill = [214, 48, 40, 150]
    return fill, [255, 255, 255, 255]


# ピンにカーソルを合わせたときの吹き出し。長い名前は折り返して、画面の外に出ないようにする。
_MAP_TOOLTIP = {
    "html": (
        '<div style="font-weight:bold;">{name}</div>'
        '<div>{detail}</div>'
        '<div style="color:#ddd;font-size:12px;">{note}</div>'
    ),
    "style": {
        "whiteSpace": "normal",
        "wordBreak": "break-all",
        "maxWidth": "min(280px, 70vw)",
        "fontSize": "14px",
        "lineHeight": "1.5",
        "padding": "8px 10px",
        "backgroundColor": "rgba(30, 30, 30, 0.92)",
        "color": "#ffffff",
    },
}


def _tip_fields(name: str, detail: str = "", note: str = "") -> dict:
    """吹き出しに出す3つの欄。HTMLとして扱われるため、入力された文字は無害にしてから渡す。"""
    return {
        "name": html.escape(name or ""),
        "detail": html.escape(detail or ""),
        "note": html.escape(note or ""),
    }


def _render_location_map(features: list[dict]) -> None:
    polygons = []
    points = []
    lons: list[float] = []
    lats: list[float] = []
    for feature in features:
        lat = float(feature["lat"])
        lon = float(feature["lon"])
        lons.append(lon)
        lats.append(lat)
        fill, line = _risk_colors(feature.get("risk") or "")
        points.append(
            {
                "position": [lon, lat],
                "fill": [fill[0], fill[1], fill[2], 255],
                **_tip_fields(feature.get("name") or feature.get("label") or "", feature.get("detail") or "", feature.get("note") or ""),
            }
        )
        polygon = feature.get("polygon")
        if not polygon:
            continue
        ring = polygon + [polygon[0]] if polygon[0] != polygon[-1] else polygon
        for point in ring:
            lons.append(float(point[0]))
            lats.append(float(point[1]))
        polygons.append(
            {
                "polygon": [ring],
                "fill": fill,
                "line": line,
                **_tip_fields(feature.get("name") or feature.get("label") or "", feature.get("detail") or "", feature.get("note") or ""),
            }
        )

    has_polygon = any(feature.get("polygon") for feature in features)
    if len(features) == 1 and not has_polygon:
        zoom = {"town": 15, "banchi": 16}.get(features[0].get("precision"), 18)
        mid_lat = float(features[0]["lat"])
        mid_lon = float(features[0]["lon"])
    else:
        mid_lat, mid_lon, zoom = _view_for_points(lons, lats, 16 if len(features) == 1 else 5)

    layers = []
    if polygons:
        layers.append(
            pdk.Layer(
                "PolygonLayer",
                polygons,
                get_polygon="polygon",
                get_fill_color="fill",
                get_line_color="line",
                stroked=True,
                filled=True,
                line_width_min_pixels=2,
                pickable=True,
            )
        )
    layers.append(
        pdk.Layer(
            "ScatterplotLayer",
            points,
            get_position="position",
            get_fill_color="fill",
            get_line_color=[255, 255, 255, 255],
            get_radius=2,
            radius_min_pixels=6,
            stroked=True,
            line_width_min_pixels=1,
            pickable=True,
        )
    )
    deck = pdk.Deck(
        layers=layers,
        initial_view_state=pdk.ViewState(latitude=mid_lat, longitude=mid_lon, zoom=zoom),
        map_style=_AERIAL_MAP_STYLE_URL,
        map_provider="maplibre",
        tooltip=_MAP_TOOLTIP,
    )
    st.pydeck_chart(deck, height=460)


def _choose_candidate(query: str, candidates: list[dict]) -> dict:
    normalized_query = _compact(query)

    def score(candidate: dict) -> tuple[int, int]:
        address = candidate.get("address") or ""
        chiban = candidate.get("chiban") or ""
        rank = 2
        if address and _compact(address) in normalized_query:
            rank = 0
        elif chiban and chiban in normalized_query:
            rank = 1
        return rank, abs(len(_compact(address + chiban)) - len(normalized_query))

    return min(candidates, key=score)


def _lookup_parcel(query: str) -> dict | None:
    """登記所備付地図から地番の位置を探す。見つからなければ None。"""
    if not _geonex_online():
        return None
    url = f"{GEONEX_LOOKUP_URL}?{urllib.parse.urlencode({'q': query})}"
    try:
        payload = _fetch_json(url)
    except GeocodeError:
        return None
    if not isinstance(payload, dict) or payload.get("status") not in {"found", "ambiguous"}:
        return None

    candidates = list(payload.get("candidates") or [])
    if payload.get("url") and not any(item.get("url") == payload["url"] for item in candidates):
        candidates.insert(0, {"url": payload["url"], "address": "", "chiban": ""})
    if not candidates:
        return None

    if payload.get("status") == "found" and payload.get("url"):
        chosen = next(
            (item for item in candidates if item.get("url") == payload["url"]),
            candidates[0],
        )
        page_url = payload["url"]
    else:
        chosen = _choose_candidate(query, candidates)
        page_url = chosen.get("url")
    if not page_url:
        return None

    point = _point_from_parcel_page(page_url)
    if point is None:
        return None

    lat, lon = point
    matched_address = chosen.get("address") or query
    matched_chiban = chosen.get("chiban") or ""
    exact = payload.get("status") == "found" and payload.get("exact") is not False
    refined = _refine_parcel(lat, lon, matched_chiban)
    polygon = None
    area_m2 = None
    if refined is not None:
        lat, lon = refined["lat"], refined["lon"]
        polygon = refined["polygon"]
        area_m2 = refined["area_m2"]
        if refined.get("full_address"):
            display_name = refined["full_address"]
        else:
            display_name = f"{matched_address} {matched_chiban}".strip()
    else:
        display_name = f"{matched_address} {matched_chiban}".strip()
    return {
        "lat": lat,
        "lon": lon,
        "display_name": display_name,
        "precision": "parcel" if exact else "nearby",
        "polygon": polygon,
        "area_m2": area_m2,
    }


def _choose_gsi_feature(query: str, features: list[dict]) -> dict:
    normalized_query = _compact(query)
    for feature in features:
        title = _compact(feature.get("properties", {}).get("title", ""))
        if title == normalized_query:
            return feature
    contained = [
        feature
        for feature in features
        if normalized_query.startswith(_compact(feature.get("properties", {}).get("title", "")))
    ]
    if contained:
        return max(
            contained,
            key=lambda feature: len(_compact(feature.get("properties", {}).get("title", ""))),
        )
    return features[0]


def _lookup_town(address: str) -> dict:
    """地番が見つからないとき、国土地理院の町名代表点を返す。"""
    url = f"{GSI_URL}?{urllib.parse.urlencode({'q': address})}"
    payload = _fetch_json(url)
    if not isinstance(payload, list) or not payload:
        raise GeocodeError(
            "この住所の緯度経度を見つけられませんでした。都道府県から町名までを入れ直してください。"
        )
    feature = _choose_gsi_feature(address, payload)
    lon, lat = feature["geometry"]["coordinates"]
    title = feature.get("properties", {}).get("title", address)
    return {
        "lat": float(lat),
        "lon": float(lon),
        "display_name": title,
        "precision": "town",
        "polygon": None,
        "area_m2": None,
    }


def _lookup_banchi(address: str, chiban: str) -> dict | None:
    """備付地図に位置が無い地番のとき、国土地理院の住所検索で「同じ番号の番地」の位置を探す。

    地番そのものの位置ではなく、同じ番号の番地の代表点（近似）。町名の代表点よりずっと近い。
    """
    normalized = unicodedata.normalize("NFKC", _normalize_chiban(chiban))
    head = re.match(r"\d+", normalized)
    if not head:
        return None
    number = head.group(0)
    prefix = unicodedata.normalize("NFKC", address.strip())
    try:
        payload = _fetch_json(f"{GSI_URL}?{urllib.parse.urlencode({'q': f'{address.strip()}{number}'})}")
    except GeocodeError:
        return None
    if not isinstance(payload, list):
        return None
    for feature in payload:
        title = str(feature.get("properties", {}).get("title", ""))
        flat = unicodedata.normalize("NFKC", title)
        if not flat.startswith(prefix):
            continue
        rest = flat[len(prefix) :]
        if not re.match(rf"{number}(?!\d)", rest):
            continue
        lon, lat = feature["geometry"]["coordinates"]
        return {
            "lat": float(lat),
            "lon": float(lon),
            "display_name": title,
            "precision": "banchi",
            "polygon": None,
            "area_m2": None,
        }
    return None


def _normalize_chiban(chiban: str) -> str:
    """全角数字と各種ハイフンを、検索用の半角表記にそろえる。"""
    return chiban.translate(str.maketrans("０１２３４５６７８９－−ーｰ‐―", "0123456789------")).strip()


def _chiban_stems(chiban: str) -> list[str]:
    """3302-4 のように枝番が付く地番から、親の地番を長い順に返す。"""
    current = _normalize_chiban(chiban)
    stems = []
    while current:
        cut = max((current.rfind(sep) for sep in ("-", "番", "の")), default=-1)
        if cut <= 0:
            break
        head = current[:cut].strip()
        if not head or not any(character.isdigit() for character in head):
            break
        if head not in stems:
            stems.append(head)
        current = head
    return stems


def _parcel_queries(address: str, chiban: str) -> list[str]:
    queries = []
    if chiban and chiban not in address:
        queries.append(f"{address}{chiban}")
        queries.append(f"{address} {chiban}")
    return queries


# --- 手元の登記所備付地図データ（法務省）による地番検索 ---------------------------------
# data/parcels/<市区町村コード>.pcl（町名ごとに圧縮した筆の一覧）と .towns.json を tools/build_parcel_index.py で作っている。
# GEONEX が止まっていても動く。見つからないときだけ GEONEX に聞く。
_PARCEL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "parcels")
_KANJI_DIGITS = {"〇": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _kanji_to_int(text: str) -> int | None:
    if not text:
        return None
    if all(ch in _KANJI_DIGITS for ch in text):
        return int("".join(str(_KANJI_DIGITS[ch]) for ch in text))
    total = 0
    current = 0
    for ch in text:
        if ch == "十":
            total += (current or 1) * 10
            current = 0
        elif ch in _KANJI_DIGITS:
            current = _KANJI_DIGITS[ch]
        else:
            return None
    return total + current


def _name_key(text: str) -> str:
    """所在の表記ゆれ（全角半角・「四丁目」と「4丁目」・ヶ/ケ）をそろえる。"""
    flat = unicodedata.normalize("NFKC", text or "")
    flat = re.sub(r"\s+", "", flat).replace("ヶ", "ケ").replace("ヵ", "カ").replace("大字", "")
    flat = re.sub(
        r"([〇一二三四五六七八九十]+)丁目",
        lambda m: f"{_kanji_to_int(m.group(1))}丁目" if _kanji_to_int(m.group(1)) is not None else m.group(0),
        flat,
    )
    return flat


def _chiban_key(chiban: str) -> str:
    flat = unicodedata.normalize("NFKC", _normalize_chiban(chiban or ""))
    flat = re.sub(r"\s+", "", flat)
    return flat.replace("番地", "").replace("番", "-").replace("の", "-").strip("-")


@st.cache_data(show_spinner=False, ttl=60 * 60)
def _parcel_cities() -> dict:
    """{市区町村名: 市区町村コード} を、data/parcels の .name ファイルから作る。"""
    cities = {}
    try:
        for file_name in os.listdir(_PARCEL_DIR):
            if file_name.endswith(".name"):
                with open(os.path.join(_PARCEL_DIR, file_name), encoding="utf-8") as handle:
                    name = handle.read().strip()
                if name:
                    cities[name] = file_name[:-5]
    except OSError:
        pass
    return cities


@st.cache_data(show_spinner=False, max_entries=64, ttl=60 * 60)
def _parcel_rows(city_code: str, town: str) -> dict:
    """指定した所在（町名）の筆だけを読み出す。{地番キー: (緯度, 経度, 面積, 外形の文字列)}。

    data/parcels/<コード>.pcl は町名ごとに別々に圧縮してあり、.towns.json の位置から該当部分だけを読む。
    """
    import csv
    import gzip

    found = {}
    try:
        span = _parcel_town_spans(city_code).get(town)
        if not span:
            return {}
        with open(os.path.join(_PARCEL_DIR, f"{city_code}.pcl"), "rb") as handle:
            handle.seek(span[0])
            blob = handle.read(span[1])
        text = gzip.decompress(blob).decode("utf-8")
    except (OSError, ValueError):
        return {}
    for row in csv.reader(text.splitlines()):
        if len(row) >= 4:
            found.setdefault(
                _chiban_key(row[0]),
                (float(row[1]), float(row[2]), float(row[3]), row[4] if len(row) > 4 else ""),
            )
    return found


@st.cache_data(show_spinner=False, max_entries=16, ttl=60 * 60)
def _parcel_town_spans(city_code: str) -> dict:
    """{町名: [開始位置, 長さ]}。"""
    try:
        with open(os.path.join(_PARCEL_DIR, f"{city_code}.towns.json"), encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def _parcel_town_names(city_code: str) -> tuple:
    return tuple(sorted(_parcel_town_spans(city_code)))


def _decode_shape(lat: float, lon: float, shape: str) -> list | None:
    """外形の文字列（代表点からの差、10万分の1度）を [[経度, 緯度], ...] に戻す。"""
    numbers = shape.split()
    if len(numbers) < 6 or len(numbers) % 2:
        return None
    try:
        ring = [
            [round(lon + int(numbers[i + 1]) / 1e5, 6), round(lat + int(numbers[i]) / 1e5, 6)]
            for i in range(0, len(numbers), 2)
        ]
    except ValueError:
        return None
    return ring


def _lookup_local_parcel(address: str, chiban: str) -> dict | None:
    """手元の備付地図データから地番の位置を探す。無ければ None。"""
    flat = _name_key(address)
    city_code = ""
    rest = ""
    variants = []
    for city_name, code in _parcel_cities().items():
        key = _name_key(city_name)
        variants.append((key, code))
        short = re.sub(r"^.+?郡", "", key)  # 「薩摩郡さつま町」→「さつま町」（住所に郡が無い場合）
        if short and short != key:
            variants.append((short, code))
    for key, code in sorted(variants, key=lambda item: -len(item[0])):
        index = flat.find(key)
        if index >= 0:
            city_code = code
            rest = flat[index + len(key) :]
            break
    if not city_code or not rest:
        return None
    all_names = _parcel_town_names(city_code)
    names = [name for name in all_names if _name_key(name) == rest]
    exact_name = bool(names)
    if not names:
        # 所在が「樋脇町塔之原○○」のように住所より長いとき
        names = [name for name in all_names if _name_key(name).startswith(rest)]
    key = _chiban_key(chiban)
    if not key:
        return None
    hits = []
    for name in names:
        hit = _parcel_rows(city_code, name).get(key)
        if hit:
            hits.append(hit)
    # 住所が曖昧（複数の所在に同じ地番）なら当てずっぽうにせず、見つからない扱いにする
    if not hits or (not exact_name and len(hits) != 1):
        return None
    hit = hits[0]
    return {
        "lat": hit[0],
        "lon": hit[1],
        "display_name": f"{address} {chiban}".strip(),
        "precision": "parcel",
        "polygon": _decode_shape(hit[0], hit[1], hit[3]) if len(hit) > 3 else None,
        "area_m2": hit[2] if hit[2] > 0 else None,
        "source": "local",
    }


def geocode_address(address: str, chiban: str) -> dict:
    """住所と地番から、筆の内側の中心座標を返す。枝番が無ければ親の筆、それも無ければ町名の代表点。

    手元の備付地図データは、毎回その場で調べる（記憶しない）。外部サービスに聞く部分だけ記憶する。
    こうしておくと、データや判定を直したあと、古い結果が残らない。
    """
    address = address.strip()
    original = chiban.strip()
    normalized = _normalize_chiban(original)
    search_chibans = []
    for candidate in (original, normalized):
        if candidate and candidate not in search_chibans:
            search_chibans.append(candidate)

    for value in search_chibans:
        local = _lookup_local_parcel(address, value)
        if local is not None:
            return local

    remote = _geocode_address_remote(address, chiban)
    if remote["precision"] in ("parcel", "parent"):
        return remote
    for stem in _chiban_stems(normalized or original):
        local = _lookup_local_parcel(address, stem)
        if local is not None:
            parent = dict(local)
            parent["precision"] = "parent"
            return parent
    return remote


# 外部サービスに聞いた結果の記憶は30分だけにする。つながらなかったときの近似の結果を、長く残さないため。
@st.cache_data(show_spinner=False, ttl=60 * 30)
def _geocode_address_remote(address: str, chiban: str) -> dict:
    """手元のデータに無い地番を、GEONEX・国土地理院で探す。"""
    address = address.strip()
    original = chiban.strip()
    normalized = _normalize_chiban(original)
    search_chibans = []
    for candidate in (original, normalized):
        if candidate and candidate not in search_chibans:
            search_chibans.append(candidate)

    def find_exact(value: str) -> tuple[dict | None, dict | None]:
        exact = None
        nearby = None
        for query in _parcel_queries(address, value):
            parcel = _lookup_parcel(query)
            if parcel is None:
                continue
            if parcel["precision"] == "parcel":
                exact = parcel
                break
            nearby = nearby or parcel
        return exact, nearby

    nearby = None
    for value in search_chibans:
        exact, fallback = find_exact(value)
        if exact is not None:
            return exact
        nearby = nearby or fallback

    for stem in _chiban_stems(normalized or original):
        exact, _fallback = find_exact(stem)
        if exact is None:
            continue
        parent = dict(exact)
        parent["precision"] = "parent"
        parent["display_name"] = exact.get("display_name") or stem
        return parent

    banchi = _lookup_banchi(address, normalized or original)
    if banchi is not None:
        return banchi

    if nearby is not None:
        return nearby
    return _lookup_town(address)


HAZARD_LAYERS = (
    ("土石流", "05_dosekiryukeikaikuiki"),
    ("急傾斜地の崩壊", "05_kyukeishakeikaikuiki"),
    ("地すべり", "05_jisuberikeikaikuiki"),
)
HAZARD_ZOOM = 17


class HazardLookupError(Exception):
    """土砂災害の区域タイルを読めなかったときに使う。"""


def _tile_pixel(lat: float, lon: float, zoom: int) -> tuple[int, int, int, int]:
    scale = 2**zoom
    x = (lon + 180) / 360 * scale
    lat_rad = math.radians(lat)
    y = (1 - math.log(math.tan(lat_rad) + 1 / math.cos(lat_rad)) / math.pi) / 2 * scale
    tile_x = math.floor(x)
    tile_y = math.floor(y)
    pixel_x = min(255, int((x - tile_x) * 256))
    pixel_y = min(255, int((y - tile_y) * 256))
    return tile_x, tile_y, pixel_x, pixel_y


def _classify_hazard_pixel(red: int, green: int, blue: int, alpha: int) -> str | None:
    """塗りつぶされた区域だけを見る。薄い縁や透明は区域外。"""
    if alpha < 160:
        return None
    # 特別警戒区域: 急傾斜地は赤(250,40,0)、土石流は暗い赤(165,0,33)なので、赤みが強ければ拾う。
    if red >= 140 and green <= 160 and red > green + 40:
        return "red"
    # 警戒区域: 黄(250,230,0)・土石流の黄土色(230,200,50)など。白い文字などは青みで除く。
    if red >= 180 and green >= 170 and blue <= 150:
        return "yellow"
    return None


@st.cache_data(show_spinner=False, ttl=60 * 60 * 24)
def _hazard_tile(layer_id: str, zoom: int, tile_x: int, tile_y: int) -> bytes | None:
    url = f"https://disaportaldata.gsi.go.jp/raster/{layer_id}/{zoom}/{tile_x}/{tile_y}.png"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise HazardLookupError(
            "土砂災害の区域情報を取得できませんでした。しばらく待ってから再度お試しください。"
        ) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise HazardLookupError(
            "土砂災害の区域情報に接続できませんでした。ネットワークを確認して再度お試しください。"
        ) from exc


@st.cache_resource(show_spinner=False, max_entries=128)
def _hazard_image(layer_id: str, zoom: int, tile_x: int, tile_y: int):
    """タイルを画像として読み込んで覚えておく（筆の内側を何十点も調べるため）。"""
    tile = _hazard_tile(layer_id, zoom, tile_x, tile_y)
    if tile is None:
        return None
    return Image.open(io.BytesIO(tile)).convert("RGBA")


def _hazard_level_at(lat: float, lon: float, layer_id: str) -> str | None:
    tile_x, tile_y, pixel_x, pixel_y = _tile_pixel(lat, lon, HAZARD_ZOOM)
    image = _hazard_image(layer_id, HAZARD_ZOOM, tile_x, tile_y)
    if image is None:
        return None
    if image.size != (256, 256):
        scale_x = image.size[0] / 256
        scale_y = image.size[1] / 256
        pixel_x = min(image.size[0] - 1, int(pixel_x * scale_x))
        pixel_y = min(image.size[1] - 1, int(pixel_y * scale_y))
    red, green, blue, alpha = image.getpixel((pixel_x, pixel_y))
    return _classify_hazard_pixel(red, green, blue, alpha)


def _point_in_ring(lon: float, lat: float, ring: list) -> bool:
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _hazard_sample_points(lat: float, lon: float, polygon: list | None) -> list[tuple[float, float]]:
    """筆の中心、外形の頂点、外形の内側を格子状に拾った点を返す。筆の一部でも区域にかかれば拾うため。"""
    points = [(lat, lon)]
    if not polygon:
        return points
    step = max(1, len(polygon) // 24)
    for lon_value, lat_value, *_rest in polygon[::step]:
        points.append((float(lat_value), float(lon_value)))
    lons = [float(point[0]) for point in polygon]
    lats = [float(point[1]) for point in polygon]
    # 区域図は約1m四方の画素なので、約3m間隔の格子（最大 40x40）で内側を調べる
    cells_lat = min(40, max(2, int((max(lats) - min(lats)) / 3e-5)))
    cells_lon = min(40, max(2, int((max(lons) - min(lons)) / 3e-5)))
    for i in range(cells_lat + 1):
        for j in range(cells_lon + 1):
            sample_lat = min(lats) + (max(lats) - min(lats)) * i / cells_lat
            sample_lon = min(lons) + (max(lons) - min(lons)) * j / cells_lon
            if _point_in_ring(sample_lon, sample_lat, polygon):
                points.append((sample_lat, sample_lon))
    return points


def assess_sediment_hazard(lat: float, lon: float, polygon: list | None = None) -> dict:
    """筆の中心と外形が、土砂災害の警戒区域・特別警戒区域に入るか調べる。"""
    red_kinds: list[str] = []
    yellow_kinds: list[str] = []
    for sample_lat, sample_lon in _hazard_sample_points(lat, lon, polygon):
        for kind, layer_id in HAZARD_LAYERS:
            level = _hazard_level_at(sample_lat, sample_lon, layer_id)
            if level == "red" and kind not in red_kinds:
                red_kinds.append(kind)
            elif level == "yellow" and kind not in yellow_kinds:
                yellow_kinds.append(kind)
    if red_kinds:
        joined = "・".join(red_kinds)
        risk = f"危険（土砂災害特別警戒区域：レッド／{joined}）"
        kinds = red_kinds
    elif yellow_kinds:
        joined = "・".join(yellow_kinds)
        risk = f"要警戒（土砂災害警戒区域：イエロー／{joined}）"
        kinds = yellow_kinds
    else:
        risk = "安全（区域外）"
        kinds = []
    return {"risk": risk, "kinds": kinds}


_CHIBAN_LIMIT = 30


def _starts_with_prefecture(address: str) -> bool:
    head = address[:4]
    return any(mark in head for mark in ("都", "道", "府", "県"))


def _town_from_address(address: str) -> str:
    """都道府県と市区町村を除いた町名以降を返す。"""
    rest = address
    for mark in ("都", "道", "府", "県"):
        index = rest.find(mark)
        if 1 <= index <= 3:
            rest = rest[index + 1 :]
            break
    gun = rest.find("郡")
    if 0 <= gun < len(rest) - 1:
        return rest[gun + 1 :]
    city_end = -1
    city_mark = ""
    for mark in ("市", "区", "町", "村"):
        index = rest.find(mark)
        if index >= 0 and (city_end < 0 or index < city_end):
            city_end = index
            city_mark = mark
    if city_end >= 0 and city_mark == "市":
        ward = rest.find("区", city_end + 1)
        if 0 < ward - city_end <= 6:
            city_end = ward
    if city_end >= 0 and city_end + 1 < len(rest):
        return rest[city_end + 1 :]
    return address


def _looks_like_chiban(token: str) -> bool:
    if not token:
        return False
    first = token[0]
    if first.isdigit() or "０" <= first <= "９":
        return True
    return "番" in token


_DIGITS = "0123456789０１２３４５６７８９"
_CHIBAN_TAIL = re.compile(r"[0-9０-９]+(?:[-－−ー‐―][0-9０-９]+)*")


def _split_parcel_tokens(text: str) -> list[str]:
    """空白・読点・カンマ・セミコロンのほか、数字どうしを結ぶ「・」「/」でも区切る。"""
    normalized = re.sub(r"(?<=[0-9０-９])[・/／](?=[0-9０-９])", " ", text)
    for mark in ("、", "，", ",", ";", "；"):
        normalized = normalized.replace(mark, " ")
    return [part for part in normalized.split() if part]


def _match_known_town(token: str, towns_by_length: list[str]) -> tuple[str, str] | None:
    """token が既知の町名で始まっていれば（町名, 残り）を返す。"""
    for town in towns_by_length:
        if not token.startswith(town):
            continue
        rest = token[len(town) :]
        if rest == "" or rest[0] in _DIGITS:
            return town, rest
    return None


def _split_address_chiban(token: str) -> tuple[str, str] | None:
    """「…市比野３２００−１０１」のように町名と地番がつながった語を分ける。"""
    match = re.fullmatch(r"(.+?[^0-9０-９\-－−ー‐―\s])(" + _CHIBAN_TAIL.pattern + ")", token)
    if match and not _looks_like_chiban(match.group(1)):
        return match.group(1), match.group(2)
    return None


def _parse_parcels(
    text: str,
    town_names: list[str],
    base_address: str,
    default_town: str,
) -> list[dict]:
    """行ごとに、町名と地番へ分ける。町名が無い地番は、直前の町か選択中の町を使う。

    同じ行に町名と地番が何度出てきてもよい（例：「平佐町 1 2 天辰町 3」）。
    """
    towns_by_length = sorted(town_names, key=len, reverse=True)
    parcels: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def add(address: str, town: str, chiban: str, error: str = "") -> None:
        key = (address, chiban)
        if not error:
            if key in seen:
                return
            seen.add(key)
        parcels.append({"address": address, "town": town, "chiban": chiban, "error": error})

    def free_town(pieces: list[str]) -> tuple[str, str]:
        address = "".join(pieces)
        if base_address and not _starts_with_prefecture(address):
            return f"{base_address}{address}", address
        if _starts_with_prefecture(address):
            return address, _town_from_address(address)
        return address, address

    for raw_line in text.splitlines():
        tokens = _split_parcel_tokens(raw_line.strip())
        if not tokens:
            continue
        current: tuple[str, str] | None = None  # (住所, 町名)
        count = 0  # current の町で数えた地番の数
        free_pieces: list[str] = []

        def close_current() -> None:
            if current is not None and count == 0:
                add(current[0], current[1], "", "地番がありません。")

        for raw_token in tokens:
            token = raw_token
            if base_address and token.startswith(base_address) and len(token) > len(base_address):
                token = token[len(base_address) :]
            hit = _match_known_town(token, towns_by_length)
            if hit:
                close_current()
                town, rest = hit
                current = (f"{base_address}{town}", town)
                count = 0
                free_pieces = []
                if rest:
                    add(current[0], current[1], rest)
                    count += 1
                continue
            if _looks_like_chiban(token):
                if current is None:
                    if free_pieces:
                        current = free_town(free_pieces)
                        free_pieces = []
                    elif default_town and base_address:
                        current = (f"{base_address}{default_town}", default_town)
                    else:
                        add("", "", token, "町名がありません。行の先頭に町名を書くか、リストから町を選んでください。")
                        continue
                    count = 0
                add(current[0], current[1], token)
                count += 1
                continue
            joined = _split_address_chiban(token)
            if joined:
                close_current()
                current = free_town([*free_pieces, joined[0]])
                free_pieces = []
                count = 0
                add(current[0], current[1], joined[1])
                count += 1
                continue
            # 既知の町名でも地番でもない語は、自由入力の住所の一部として貯める。
            if current is not None:
                close_current()
                current = None
            free_pieces.append(token)
        close_current()
    return parcels


def _append_town_line(current: str, base: str, town: str, chibans: str) -> str:
    line = f"{base}{town} {chibans.strip()}"
    rows = [row.strip() for row in current.splitlines() if row.strip()]
    if line not in rows:
        rows.append(line)
    return "\n".join(rows)


def _precision_note(precision: str, display_name: str) -> str:
    if precision == "parcel":
        return f"照合した地番：{display_name}"
    if precision == "parent":
        return f"枝番は備付地図に無かったため、親の筆を表示しています：{display_name}"
    if precision == "manual":
        return f"指定された位置です：{display_name}"
    if precision == "banchi":
        return f"備付地図に位置が無いため、同じ番号の番地の位置（近似）です。筆の実際の位置とずれることがあります：{display_name}"
    if precision == "nearby":
        return f"同じ番号で始まる別の筆です（指定の地番ではありません）：{display_name}"
    return f"筆は見つからず、町名の代表点です：{display_name}"


def _risk_short(risk: str) -> str:
    if "安全" in risk:
        return "安全（区域外）"
    if "イエロー" in risk:
        return "要警戒（イエロー）"
    return "危険（レッド）"


def _show_risk_detail(risk: str) -> None:
    if "安全" in risk:
        st.success(
            f"**判定結果：{risk}**\n\n"
            "土石流・急傾斜地の崩壊・地すべりの警戒区域、特別警戒区域には入っていません。"
        )
    elif "イエロー" in risk:
        st.warning(
            f"**判定結果：{risk}**\n\n"
            "土砂災害警戒区域に入っています。現地確認や引き取り条件の調整に注意が必要です。"
        )
    else:
        st.error(
            f"**判定結果：{risk}**\n\n"
            "土砂災害特別警戒区域（レッドゾーン）に入っています。"
            "建築制限や大きなリスクがあるため、慎重なフィルタリングが必要です。"
        )


def _fmt_m2(value: float, comma: bool = True) -> str:
    """地積の表示。備付地図の計算値は小数1桁、登記簿の値を手入力したときは小数2桁まで出す。"""
    one = round(float(value), 1)
    digits = 1 if abs(float(value) - one) < 1e-6 else 2
    return f"{float(value):{',' if comma else ''}.{digits}f}"


def _google_maps_url(lat: float, lon: float) -> str:
    query = urllib.parse.urlencode({"api": "1", "query": f"{lat:.7f},{lon:.7f}"})
    return f"https://www.google.com/maps/search/?{query}"


def _mapple_url(lat: float, lon: float, zoom: int = 16) -> str:
    """MAPPLE法務局地図ビューアを、指定の位置で開くリンク（リンクを開くだけで、データは取り込まない）。"""
    return f"https://labs.mapple.com/mapplexml.html#{zoom}.00/{lat:.8f}/{lon:.8f}"


_LOCATION_PATTERNS = (
    r"!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)",  # Googleマップ（ピンの位置）
    r"@(-?\d+\.\d+),(-?\d+\.\d+)",  # Googleマップ（地図の中心）
    r"#\d+(?:\.\d+)?/(-?\d+\.\d+)/(-?\d+\.\d+)",  # 地理院地図・MAPPLE
    r"[?&]lat=(-?\d+\.\d+)&(?:lon|lng)=(-?\d+\.\d+)",  # Yahoo!地図など
    r"[?&](?:ll|q|query|center)=(-?\d+\.\d+)(?:,|%2C)(-?\d+\.\d+)",
    r"(-?\d+\.\d+)\s*[,\s]\s*(-?\d+\.\d+)",  # 「31.78, 130.39」
)


def _parse_location_text(text: str) -> tuple[float, float] | None:
    """緯度経度、または地図サービスのURLから（緯度, 経度）を読む。日本国内の値だけ受け付ける。"""
    flat = unicodedata.normalize("NFKC", text or "").strip()
    if not flat:
        return None
    for pattern in _LOCATION_PATTERNS:
        for match in re.finditer(pattern, flat):
            first, second = float(match.group(1)), float(match.group(2))
            if 20 <= first <= 46 and 122 <= second <= 154:
                return first, second
            if 20 <= second <= 46 and 122 <= first <= 154:
                return second, first
    return None


def _share_color(risk: str) -> str:
    if "安全" in risk:
        return "#2ea854"
    if "イエロー" in risk:
        return "#f0b400"
    if "レッド" in risk or "危険" in risk:
        return "#d63028"
    return "#3c78d8"


def _share_place_name(record: dict) -> str:
    name = (record.get("address") or "").strip()
    chiban = (record.get("chiban") or "").strip()
    if chiban and chiban not in name:
        name = f"{name} {chiban}".strip()
    return name or f"{record.get('town') or ''} {chiban}".strip()


def _share_items(records: list[dict]) -> list[dict]:
    """位置が分かった筆を、共有用地図の番号つき一覧にする。"""
    multi = len(records) > 1
    items = []
    for record in records:
        location = record.get("location") or {}
        if record.get("error") or not location:
            continue
        if multi and location.get("precision") == "town":
            continue
        lat = float(location["lat"])
        lon = float(location["lon"])
        risk = _risk_short(record["hazard"]["risk"]) if record.get("hazard") else ""
        area_m2 = location.get("area_m2")
        ring = [
            [float(point[1]), float(point[0])]
            for point in (location.get("polygon") or [])
        ]
        if location.get("precision") == "manual":
            note = "指定された位置です。"
        elif location.get("precision") == "banchi":
            note = "備付地図に位置が無いため、同じ番号の番地の位置（近似）です。"
        elif location.get("precision") == "nearby":
            note = "指定の地番そのものではなく、同じ番号で始まる別の筆の位置です。"
        elif location.get("precision") == "parent":
            note = "地番そのものは備付地図に無かったため、親の筆の位置です。"
        elif location.get("precision") == "town":
            note = "地番の筆は見つからず、町名の代表点です。"
        else:
            note = ""
        items.append(
            {
                "name": _share_place_name(record),
                "risk": risk,
                "area": f"{_fmt_m2(area_m2)}㎡" if area_m2 else "",
                "note": note,
                "lat": round(lat, 7),
                "lon": round(lon, 7),
                "ring": ring,
                "color": _share_color(risk),
                "maps_url": _google_maps_url(lat, lon),
            }
        )
    for index, item in enumerate(items, start=1):
        item["number"] = index
    return items


def _missed_labels(records: list[dict]) -> list[str]:
    multi = len(records) > 1
    labels = []
    for record in records:
        location = record.get("location") or {}
        located = location and not record.get("error")
        if located and not (multi and location.get("precision") == "town"):
            continue
        label = f"{record.get('town') or record.get('address') or ''} {record.get('chiban') or ''}".strip()
        if label:
            labels.append(label)
    return labels


def _share_message(
    items: list[dict],
    missed: list[str],
    include_judgment: bool = True,
    map_url: str = "",
) -> str:
    lines = [
        "物件の場所をお送りします。",
        "リンクは一つです。開くと、調べた土地がすべて一つの地図に表示されます。ピンの数は筆の数です。",
    ]
    if map_url:
        lines.extend(["", map_url, ""])
    for item in items:
        lines.append(f"{item['number']}. {item['name']}")
        if include_judgment:
            detail = " / ".join(part for part in (item["risk"], item["area"]) if part)
            if detail:
                lines.append(detail)
        if item["note"]:
            lines.append(item["note"])
        lines.append("")
    if missed:
        lines.append("場所を特定できなかった筆: " + "、".join(missed))
    return "\n".join(lines).strip()


def _display_items(items: list[dict], include_judgment: bool) -> list[dict]:
    if include_judgment:
        return items
    shown = []
    for item in items:
        copy = dict(item)
        copy["color"] = "#d63028"
        copy["risk"] = ""
        copy["area"] = ""
        shown.append(copy)
    return shown


def _hex_rgb(color: str) -> tuple[int, int, int]:
    value = color.lstrip("#")
    return tuple(int(value[index : index + 2], 16) for index in (0, 2, 4))


_RISK_CODE = {"安全（区域外）": 1, "要警戒（イエロー）": 2, "危険（レッド）": 3}
_CODE_RISK = {1: "安全（区域外）", 2: "要警戒（イエロー）", 3: "危険（レッド）"}
_CODE_COLOR = {0: "#d63028", 1: "#2ea854", 2: "#f0b400", 3: "#d63028"}
_NOTE_TEXT = {
    1: "指定の地番そのものではなく、近い筆の位置です。",
    2: "地番の筆は見つからず、町名の代表点です。",
    3: "地番そのものは備付地図に無かったため、親の筆の位置です。",
}


def _common_prefix(texts: list[str]) -> str:
    if not texts:
        return ""
    prefix = texts[0]
    for text in texts[1:]:
        while prefix and not text.startswith(prefix):
            prefix = prefix[:-1]
    return prefix


def _note_code(note: str) -> int:
    if "親の筆" in note:
        return 3
    if "近い" in note:
        return 1
    if "町名" in note:
        return 2
    return 0


def _area_tenths(area: str) -> int:
    text = area.replace("㎡", "").replace(",", "").strip()
    if not text:
        return 0
    try:
        return max(0, min(int(round(float(text) * 10)), 0xFFFFFFFF))
    except ValueError:
        return 0


def _format_area(tenths: int) -> str:
    if tenths <= 0:
        return ""
    return f"{tenths / 10:,.1f}㎡"


def _encode_places(items: list[dict], include_judgment: bool) -> str:
    """地図に必要な情報だけを詰め、共有リンクを短くする。"""
    shown = _display_items(items, include_judgment)
    prefix = _common_prefix([item["name"] for item in shown])
    prefix_bytes = prefix.encode()
    body = bytearray(struct.pack("<BBH", 2, 1 if include_judgment else 0, len(prefix_bytes)))
    body += prefix_bytes
    body += struct.pack("<B", len(shown))
    for item in shown:
        suffix = item["name"][len(prefix) :].encode()[:65535]
        lat_micro = int(round(float(item["lat"]) * 1_000_000))
        lon_micro = int(round(float(item["lon"]) * 1_000_000))
        ring: list[tuple[int, int]] = []
        for point in item.get("ring") or []:
            if len(point) < 2:
                continue
            dy = int(round(float(point[0]) * 1_000_000)) - lat_micro
            dx = int(round(float(point[1]) * 1_000_000)) - lon_micro
            if not -32768 <= dy <= 32767 or not -32768 <= dx <= 32767:
                ring = []
                break
            ring.append((dy, dx))
        if len(ring) < 3 or len(ring) > 255:
            ring = []
        body += struct.pack(
            "<BiiBBIH",
            int(item["number"]) & 255,
            lat_micro,
            lon_micro,
            _RISK_CODE.get(item.get("risk") or "", 0),
            _note_code(item.get("note") or ""),
            _area_tenths(item.get("area") or "") if include_judgment else 0,
            len(suffix),
        )
        body += suffix
        body += struct.pack("<B", len(ring))
        for dy, dx in ring:
            body += struct.pack("<hh", dy, dx)
    return base64.urlsafe_b64encode(bytes(body)).decode().rstrip("=")


def _unpack_from(data: bytes, offset: int, fmt: str) -> tuple[tuple, int]:
    size = struct.calcsize(fmt)
    if offset + size > len(data):
        raise ValueError("places")
    return struct.unpack_from(fmt, data, offset), offset + size


def _decode_compact_places(data: bytes) -> tuple[list[dict], bool]:
    values, offset = _unpack_from(data, 0, "<BBH")
    _version, flags, prefix_len = values
    if offset + prefix_len > len(data):
        raise ValueError("places")
    prefix = data[offset : offset + prefix_len].decode()
    offset += prefix_len
    (count,), offset = _unpack_from(data, offset, "<B")
    items = []
    for _ in range(min(count, 30)):
        values, offset = _unpack_from(data, offset, "<BiiBBIH")
        number, lat_micro, lon_micro, risk_code, note_code, area_tenths, suffix_len = values
        if offset + suffix_len > len(data):
            raise ValueError("places")
        name = prefix + data[offset : offset + suffix_len].decode()
        offset += suffix_len
        (ring_count,), offset = _unpack_from(data, offset, "<B")
        ring = []
        for _point in range(ring_count):
            (dy, dx), offset = _unpack_from(data, offset, "<hh")
            ring.append([(lat_micro + dy) / 1_000_000, (lon_micro + dx) / 1_000_000])
        lat = lat_micro / 1_000_000
        lon = lon_micro / 1_000_000
        items.append(
            {
                "number": int(number),
                "name": name,
                "risk": _CODE_RISK.get(risk_code, ""),
                "area": _format_area(area_tenths),
                "note": _NOTE_TEXT.get(note_code, ""),
                "lat": lat,
                "lon": lon,
                "ring": ring,
                "color": _CODE_COLOR.get(risk_code, "#d63028"),
                "maps_url": _google_maps_url(lat, lon),
            }
        )
    if not items:
        raise ValueError("places")
    return items, bool(flags & 1)


def _decode_legacy_places(data: bytes) -> tuple[list[dict], bool]:
    decoder = zlib.decompressobj()
    raw = decoder.decompress(data, 200_000)
    rest = decoder.flush()
    if decoder.unconsumed_tail or len(raw) + len(rest) > 200_000:
        raise ValueError("places")
    payload = json.loads(raw + rest)
    if not isinstance(payload, dict) or not isinstance(payload.get("p"), list):
        raise ValueError("places")
    items = []
    for entry in payload["p"][:30]:
        if not isinstance(entry, dict):
            continue
        lat = float(entry["y"])
        lon = float(entry["x"])
        items.append(
            {
                "number": int(entry["n"]),
                "name": str(entry.get("a") or ""),
                "risk": str(entry.get("r") or ""),
                "area": str(entry.get("s") or ""),
                "note": str(entry.get("e") or ""),
                "lat": lat,
                "lon": lon,
                "ring": entry.get("g") or [],
                "color": str(entry.get("c") or "#d63028"),
                "maps_url": _google_maps_url(lat, lon),
            }
        )
    if not items:
        raise ValueError("places")
    return items, bool(payload.get("j"))


def _decode_places(token: str) -> tuple[list[dict], bool]:
    if len(token) > 50_000:
        raise ValueError("places")
    padded = token + "=" * (-len(token) % 4)
    try:
        data = base64.urlsafe_b64decode(padded.encode())
    except (ValueError, TypeError):
        raise ValueError("places") from None
    if data[:1] == b"\x02":
        return _decode_compact_places(data)
    return _decode_legacy_places(data)


def _app_base_url() -> str:
    configured = _normalized_url(_setting("APP_BASE_URL"))
    if configured:
        return configured
    # 手元（localhost）で動かしているときだけ、開いているURLをそのまま使う。
    current = ""
    try:
        current = str(st.context.url or "")
    except AttributeError:
        current = ""
    parsed = urllib.parse.urlparse(current) if current else None
    if parsed and parsed.hostname in ("localhost", "127.0.0.1"):
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
    return _DEFAULT_APP_URL


def _share_page_url(token: str) -> str:
    return f"{_app_base_url()}?p={token}"


_SHORTENERS = (
    "https://is.gd/create.php?format=simple&url={url}",
    "https://tinyurl.com/api-create.php?url={url}",
)


def _shorten_url(long_url: str) -> str | None:
    """長いURLを短縮URLにする（is.gd、だめなら TinyURL）。できなかったときは None。"""
    quoted = urllib.parse.quote(long_url, safe="")
    for template in _SHORTENERS:
        request = urllib.request.Request(template.format(url=quoted), headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                text = response.read(512).decode("utf-8", errors="replace").strip()
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            continue
        if re.fullmatch(r"https://[A-Za-z0-9./_\-]{8,60}", text):
            return text
    return None


def _short_share_url(long_url: str) -> str:
    """共有用のURLを短くして返す。同じURLは覚えておき、短縮できなければ元のURLを返す。

    手元（localhost）で動かしているときは、外から開けないURLなので短縮しない。
    """
    host = urllib.parse.urlparse(long_url).hostname or ""
    if host in ("localhost", "127.0.0.1"):
        return long_url
    cache = st.session_state.setdefault("short_urls", {})
    if long_url not in cache:
        short = _shorten_url(long_url)
        if short is None:
            return long_url  # 失敗は覚えず、次の操作でもう一度試す
        cache[long_url] = short
    return cache[long_url]


def _render_share_map(items: list[dict], state_key: str) -> None:
    """すべての筆を一つの航空写真に載せ、拡大・縮小と移動ができるようにする。"""
    choice = "全体を表示"
    place_labels = [f"{item['number']}. {item['name']}" for item in items]
    if len(items) > 1:
        choice_key = f"{state_key}_choice"
        options = ["全体を表示"] + place_labels
        if st.session_state.get(choice_key) not in options:
            st.session_state[choice_key] = "全体を表示"
        choice = st.selectbox(
            "見る場所",
            options,
            key=choice_key,
        )
    lons: list[float] = []
    lats: list[float] = []
    polygons = []
    points = []
    marker_labels = []
    for item in items:
        lat = float(item["lat"])
        lon = float(item["lon"])
        rgb = _hex_rgb(item["color"])
        fill = [rgb[0], rgb[1], rgb[2], 150]
        detail = " / ".join(part for part in (item.get("risk") or "", item.get("area") or "") if part)
        tip = _tip_fields(f"{item['number']}. {item['name']}", detail, item.get("note") or "")
        lons.append(lon)
        lats.append(lat)
        ring = item.get("ring") or []
        if len(ring) >= 3:
            polygon = [[float(point[1]), float(point[0])] for point in ring]
            if polygon[0] != polygon[-1]:
                polygon.append(polygon[0])
            for point in polygon:
                lons.append(float(point[0]))
                lats.append(float(point[1]))
            polygons.append({"polygon": [polygon], "fill": fill, "line": [255, 255, 255, 255], **tip})
        points.append(
            {
                "position": [lon, lat],
                "fill": [rgb[0], rgb[1], rgb[2], 235],
                **tip,
            }
        )
        marker_labels.append({"position": [lon, lat], "text": str(item["number"]), **tip})

    if choice not in place_labels:
        choice = "全体を表示"
    if choice == "全体を表示":
        mid_lat, mid_lon, zoom = _view_for_points(lons, lats, 4)
    else:
        selected = items[place_labels.index(choice)]
        mid_lat = float(selected["lat"])
        mid_lon = float(selected["lon"])
        zoom = 18

    layers = []
    if polygons:
        layers.append(
            pdk.Layer(
                "PolygonLayer",
                polygons,
                get_polygon="polygon",
                get_fill_color="fill",
                get_line_color="line",
                stroked=True,
                filled=True,
                line_width_min_pixels=2,
                pickable=True,
            )
        )
    layers.append(
        pdk.Layer(
            "ScatterplotLayer",
            points,
            get_position="position",
            get_fill_color="fill",
            get_line_color=[255, 255, 255, 255],
            get_radius=8,
            radius_min_pixels=18,
            stroked=True,
            line_width_min_pixels=3,
            pickable=True,
        )
    )
    layers.append(
        pdk.Layer(
            "TextLayer",
            marker_labels,
            get_position="position",
            get_text="text",
            get_size=16,
            get_color=[255, 255, 255, 255],
            get_alignment_baseline="'center'",
            get_text_anchor="'middle'",
            billboard=True,
            size_min_pixels=14,
            pickable=False,
        )
    )
    deck = pdk.Deck(
        layers=layers,
        initial_view_state=pdk.ViewState(
            latitude=mid_lat,
            longitude=mid_lon,
            zoom=zoom,
            min_zoom=4,
            max_zoom=18,
        ),
        map_style=_AERIAL_MAP_STYLE_URL,
        map_provider="maplibre",
        tooltip=_MAP_TOOLTIP,
    )
    st.pydeck_chart(deck, height=560, key=f"{state_key}_{choice}")
    st.caption("ドラッグで移動、スクロールやピンチで拡大・縮小できます。航空写真: 国土地理院")


def _show_shared_places(items: list[dict], include_judgment: bool) -> None:
    st.title("🌲 ハザード自動判定ツール")
    st.subheader("調べた土地")
    if include_judgment:
        st.caption("ピンの数は筆の数です。色は判定です。緑は区域外、黄は警戒区域、赤は特別警戒区域です。")
    else:
        st.caption("ピンの数は筆の数です。赤いピンが、土地の場所です。")
    _render_share_map(items, "shared_place")
    for item in items:
        detail = " / ".join(part for part in (item.get("risk") or "", item.get("area") or "") if part)
        st.markdown(f"**{item['number']}. {item['name']}**")
        if detail:
            st.write(detail)
        if item.get("note"):
            st.caption(item["note"])
    st.link_button("新しく調べる", _app_base_url())


def _shared_places_from_query() -> tuple[list[dict], bool] | None:
    token = str(st.query_params.get("p", "") or st.query_params.get("places", "") or "")
    if not token:
        return None
    try:
        return _decode_places(token)
    except (ValueError, OSError, json.JSONDecodeError, zlib.error):
        st.error("地図のリンクを読み取れませんでした。")
        st.stop()


def _show_share(records: list[dict]) -> None:
    items = _share_items(records)
    if not items:
        return
    st.subheader("📤 引き取り手へ場所を共有")
    include_judgment = st.checkbox(
        "判定結果を入れる",
        value=True,
        key="share_include_judgment",
    )
    if include_judgment:
        st.caption("ピンの色が判定です。外すと、場所と筆の形だけを赤いピンで表示します。")
    else:
        st.caption("場所と筆の形だけを、赤いピンで表示しています。")
    st.caption("リンクは一つです。複数の筆があっても、同じ地図にピンが並びます。")
    shown = _display_items(items, include_judgment)
    _render_share_map(shown, "share_place")
    long_url = _share_page_url(_encode_places(items, include_judgment))
    map_url = _short_share_url(long_url)
    if map_url == long_url and urllib.parse.urlparse(long_url).hostname not in ("localhost", "127.0.0.1"):
        st.caption("短縮URLを作れなかったため、長いURLのままです。しばらくしてから、もう一度お試しください。")
    st.link_button("この地図を開いて確認", map_url)
    st.code(_share_message(items, _missed_labels(records), include_judgment, map_url), language=None)
    st.caption("上の文面をコピーして送ると、受け取った人も同じ地図を開けます。")



def _map_feature(label_prefix: str, location: dict, hazard: dict | None) -> dict:
    risk = hazard["risk"] if hazard else ""
    label = label_prefix if not risk else f"{label_prefix}　{_risk_short(risk)}"
    area_m2 = location.get("area_m2")
    detail_parts = []
    if risk:
        detail_parts.append(_risk_short(risk))
    if area_m2:
        detail_parts.append(f"地積 {_fmt_m2(area_m2)}㎡" + ("（手入力）" if location.get("area_manual") else ""))
    return {
        "name": label_prefix,
        "detail": " / ".join(detail_parts),
        "lat": location["lat"],
        "lon": location["lon"],
        "polygon": location.get("polygon"),
        "precision": location["precision"],
        "risk": risk,
        "label": label,
    }



_shared_places = _shared_places_from_query()
if _shared_places is not None:
    _shared_items, _shared_judgment = _shared_places
    _show_shared_places(_shared_items, _shared_judgment)
    st.stop()

st.title("🌲 ハザード自動判定ツール")
if not _geonex_online():
    st.warning(
        "地番の位置を調べる外部サービス（GEONEX）に、いまつながりません。"
        "手元の登記所備付地図データに載っている地番は、これまでどおり正確に判定できます。"
        "載っていない地番は、町の代表点などの近似になり、警戒区域の判定がずれることがあります。"
        "結果に「位置が特定できません」と出た筆は、「位置を指定して判定し直す」で、"
        "MAPPLEなどで確かめた位置を入れてください。しばらくしてから、もう一度お試しください。"
    )
st.write("住所と地番を入力して、一次スクリーニング（災害リスク判定）を行います。")
st.text_input(
    "受付番号（任意）",
    placeholder="0001",
    key="receipt_no",
    help="入れると、書類作成ツールの受付番号に入ります。空欄のままでも調査できます。",
)

# --- 入力フォーム ---
st.subheader("📍 査定物件の入力")
address_mode = st.radio(
    "住所の入れ方",
    ["リストから選ぶ", "自由に入力する"],
    horizontal=True,
)

base_address = ""
default_town = ""
known_towns: list[str] = []
if address_mode == "リストから選ぶ":
    try:
        prefectures = _address_prefectures()
    except GeocodeError:
        prefectures = []
    if not prefectures:
        st.error("都道府県の一覧を取得できませんでした。自由入力に切り替えてください。")
    else:
        area_readings = _area_readings()
        prefecture_names = [item["name"] for item in prefectures]
        prefecture_readings = area_readings["prefectures"]
        prefecture_grouped = _group_towns(prefecture_names, prefecture_readings)
        preferred_prefecture = "鹿児島県"
        preferred_prefecture_row = next(
            (row for row, names in prefecture_grouped.items() if preferred_prefecture in names),
            next(iter(prefecture_grouped)),
        )
        prefecture_row = st.pills(
            "頭文字",
            list(prefecture_grouped),
            default=preferred_prefecture_row,
            required=True,
            key="address_pref_kana",
        )
        if prefecture_row not in prefecture_grouped:
            prefecture_row = preferred_prefecture_row
        visible_prefectures = prefecture_grouped[prefecture_row]
        prefecture_name = st.selectbox(
            "都道府県",
            visible_prefectures,
            index=_choice_index(
                visible_prefectures,
                preferred_prefecture if preferred_prefecture in visible_prefectures else visible_prefectures[0],
            ),
            format_func=lambda name: _town_label(name, prefecture_readings),
            key=f"address_prefecture_{prefecture_row}",
        )
        prefecture_code = next(
            item["code"] for item in prefectures if item["name"] == prefecture_name
        )
        try:
            cities = _address_cities(prefecture_code, prefecture_name)
        except GeocodeError:
            cities = []
        if not cities:
            st.error("市区町村の一覧を取得できませんでした。")
        else:
            city_names = [item["name"] for item in cities]
            city_readings = area_readings["cities"].get(prefecture_name, {})
            city_grouped = _group_towns(city_names, city_readings)
            preferred_city = "薩摩川内市" if prefecture_name == "鹿児島県" else city_names[0]
            preferred_city_row = next(
                (row for row, names in city_grouped.items() if preferred_city in names),
                next(iter(city_grouped)),
            )
            city_row = st.pills(
                "頭文字",
                list(city_grouped),
                default=preferred_city_row,
                required=True,
                key=f"address_city_kana_{prefecture_code}",
            )
            if city_row not in city_grouped:
                city_row = preferred_city_row
            visible_cities = city_grouped[city_row]
            city_name = st.selectbox(
                "市区町村",
                visible_cities,
                index=_choice_index(
                    visible_cities,
                    preferred_city if preferred_city in visible_cities else visible_cities[0],
                ),
                format_func=lambda name: _town_label(name, city_readings),
                key=f"address_city_{prefecture_code}_{city_row}",
            )
            city_code = next(item["code"] for item in cities if item["name"] == city_name)
            try:
                town_names = _address_towns(city_code, prefecture_name, city_name)
            except GeocodeError:
                town_names = []
            if not town_names:
                st.error("町名の一覧を取得できませんでした。")
            else:
                readings = _town_readings(prefecture_name, city_name)
                grouped = _group_towns(town_names, readings)
                preferred_town = "平佐町" if city_name == "薩摩川内市" else ""
                preferred_row = next(
                    (row for row, names in grouped.items() if preferred_town in names),
                    next(iter(grouped)),
                )
                kana_row = st.pills(
                    "頭文字",
                    list(grouped),
                    default=preferred_row,
                    required=True,
                    key=f"address_kana_{city_code}",
                )
                if kana_row not in grouped:
                    kana_row = preferred_row
                visible_towns = grouped[kana_row]
                town_in_row = preferred_town if preferred_town in visible_towns else visible_towns[0]
                town_name = st.selectbox(
                    "町名",
                    visible_towns,
                    index=_choice_index(visible_towns, town_in_row),
                    format_func=lambda name: _town_label(name, readings),
                    key=f"address_town_{city_code}_{kana_row}",
                )
                base_address = f"{prefecture_name}{city_name}"
                default_town = town_name
                known_towns = town_names
                st.caption(f"選択中の町：{base_address}{town_name}")
else:
    st.caption("1行に、都道府県から町名までの住所と地番を書いてください。")

if "parcel_lines" not in st.session_state:
    st.session_state.parcel_lines = ""
if default_town:
    with st.form("queue_town_form", clear_on_submit=True, border=False):
        chiban_col, add_col = st.columns([3, 1], vertical_alignment="bottom")
        with chiban_col:
            pending_chibans = st.text_input(
                "地番",
                placeholder="2180, 2181",
                help="選択中の町の地番です。複数の地番はスペースかカンマで区切れます。",
            )
        with add_col:
            added = st.form_submit_button("この地番を追加", width="stretch")
    if added:
        if pending_chibans.strip():
            st.session_state.parcel_lines = _append_town_line(
                st.session_state.get("parcel_lines", ""),
                base_address,
                default_town,
                pending_chibans,
            )
        else:
            st.warning("地番を入力してから追加してください。")

if st.session_state.get("parcel_lines", "").strip() and st.button("一覧を空にする"):
    st.session_state.parcel_lines = ""
    st.session_state.last_report = None

parcel_placeholder = (
    "鹿児島県薩摩川内市大小路町 2180, 2181\n鹿児島県薩摩川内市天辰町 1"
)
parcel_text = st.text_area(
    "調べる筆",
    key="parcel_lines",
    height=140,
    placeholder=parcel_placeholder,
    help="1行が1つの町です。地番はスペースかカンマで区切れます。町名だけの行は、選択中の市区町村と組み合わせます。",
)
if default_town:
    st.caption("町を選んで地番を書き、「この地番を追加」を押してください。別の町も同じ手順で一覧に足せます。")
submitted = st.button("🔍 査定・ハザード調査を実行する", type="primary")

# 引き取り費用
# ・通常料金はホームページの料金シミュレーションと同じ計算
# ・シミュレーションは区域外の概算なので、警戒区域の加算は含まない
# ・警戒区域（イエロー）・特別警戒区域（レッド）は、通常料金に加えて面積1,000㎡ごとに加算
_QUOTE_BASIC_PARCELS = 3
_QUOTE_BASIC_TAX_LIMIT = 10_000
_QUOTE_BASIC_FEE = 300_000
_QUOTE_TAX_SCALE = 30
_QUOTE_EXEMPT_FEE = 100_000
_QUOTE_AREA_UNIT_M2 = 1_000
_QUOTE_YELLOW_PER_1000M2 = 100_000
_QUOTE_RED_PER_1000M2 = 200_000


def _quote_yen(value: float) -> int:
    return int(value + 0.5) if value >= 0 else int(value - 0.5)


def _yen_text(amount: int) -> str:
    return f"{amount:,}円"


def _quote_zone(value: object) -> str:
    text = str(value or "").strip()
    if "レッド" in text or "危険" in text or "特別" in text:
        return "レッド"
    if "イエロー" in text or "警戒" in text:
        return "イエロー"
    return "通常"


def _quote_area_m2(value: object) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    text = (
        str(value)
        .replace("㎡", "")
        .replace("m2", "")
        .replace("m²", "")
        .replace(",", "")
        .replace("，", "")
        .strip()
    )
    if not text:
        return 0.0
    try:
        return max(0.0, float(text))
    except ValueError:
        return 0.0


def _quote_area_units(area_m2: float) -> int:
    """1,000㎡ごとに切り上げ。面積未入力でも警戒区域内なら最低1単位で仮計算する。"""
    if area_m2 <= 0:
        return 1
    return max(1, math.ceil(area_m2 / _QUOTE_AREA_UNIT_M2))


def _quote_risk_amount(zone: str, area_m2: float) -> tuple[int, str]:
    """警戒区域・特別警戒区域のリスク引受料（通常料金への加算）。"""
    if zone == "レッド":
        units = _quote_area_units(area_m2)
        amount = units * _QUOTE_RED_PER_1000M2
        area_note = f"{_fmt_m2(area_m2)}㎡" if area_m2 > 0 else "面積未入力→1,000㎡分で仮計算"
        return amount, f"特別警戒区域 {area_note} / {units}×{_yen_text(_QUOTE_RED_PER_1000M2)}"
    if zone == "イエロー":
        units = _quote_area_units(area_m2)
        amount = units * _QUOTE_YELLOW_PER_1000M2
        area_note = f"{_fmt_m2(area_m2)}㎡" if area_m2 > 0 else "面積未入力→1,000㎡分で仮計算"
        return amount, f"警戒区域 {area_note} / {units}×{_yen_text(_QUOTE_YELLOW_PER_1000M2)}"
    return 0, ""


def _quote_extra_amount(tax: int) -> tuple[int, str]:
    """基本枠に入らない筆。ホームページの4筆目以降と同じ区分。"""
    if tax <= 0:
        return _QUOTE_EXEMPT_FEE, "免税点未満（非課税）"
    if tax <= 1_500:
        return 50_000, "固定資産税額 1,500円以下"
    steps = (tax - 1) // 1_500 + 1
    amount = 50_000 * steps
    band_end = 1_500 * steps
    band_start = band_end - 1_499
    if tax >= 21_001:
        return amount, f"{_yen_text(band_start)}〜{_yen_text(band_end)}（1,500円ごとに＋50,000円）"
    return amount, f"固定資産税額 {_yen_text(band_start)}〜{_yen_text(band_end)}"


def _quote_base_group_cost(group: list[dict]) -> int:
    """ホームページの基本枠。1〜3筆の通常料金で、最低額は基本料金。"""
    exempt_count = sum(1 for item in group if item["固定資産税額"] <= 0)
    tax_sum = sum(item["固定資産税額"] for item in group if item["固定資産税額"] > 0)
    if exempt_count == 0:
        return _QUOTE_BASIC_FEE + max(0, tax_sum - _QUOTE_BASIC_TAX_LIMIT) * _QUOTE_TAX_SCALE
    frame = _QUOTE_BASIC_FEE - exempt_count * _QUOTE_EXEMPT_FEE
    scaled = tax_sum * _QUOTE_TAX_SCALE
    if scaled <= frame:
        return _QUOTE_BASIC_FEE
    return _QUOTE_BASIC_FEE + (scaled - frame)


def _quote_rows(raw_rows: object) -> list[dict]:
    if hasattr(raw_rows, "to_dict"):
        records = raw_rows.to_dict("records")
    else:
        records = list(raw_rows or [])
    rows = []
    for record in records:
        if not isinstance(record, dict):
            continue
        chiban = str(record.get("地番") or "").strip()
        tax_value = record.get("固定資産税額")
        try:
            tax = int(tax_value or 0)
        except (TypeError, ValueError):
            tax = 0
        if tax < 0:
            tax = 0
        zone = _quote_zone(record.get("ハザード判定"))
        area_m2 = _quote_area_m2(record.get("面積_m2", record.get("地積")))
        if not chiban and tax == 0 and zone == "通常" and area_m2 <= 0:
            continue
        rows.append(
            {
                "地番": chiban or "（地番未入力）",
                "固定資産税額": tax,
                "ハザード判定": zone,
                "面積_m2": area_m2,
            }
        )
    return rows


def _quote_plan(rows: list[dict]) -> dict:
    """通常料金はホームページの概算と同じ。そのうえで警戒区域のリスク引受料を加算する。

    基本枠は最大3筆。合計が安い組み合わせを選ぶ。
    基本枠の外の筆は、その筆の年間固定資産税額の区分で加算する。
    """
    priced = []
    for index, row in enumerate(rows):
        risk_amount, risk_formula = _quote_risk_amount(row["ハザード判定"], row.get("面積_m2") or 0.0)
        priced.append(
            {
                **row,
                "index": index,
                "risk_amount": risk_amount,
                "risk_formula": risk_formula,
            }
        )

    def candidates(size: int, start: int, chosen: tuple[int, ...]):
        if len(chosen) == size:
            yield chosen
            return
        for index in range(start, len(priced)):
            yield from candidates(size, index + 1, chosen + (index,))

    def normal_total(frame: tuple[int, ...]) -> int:
        inside = set(frame)
        group = [priced[index] for index in frame]
        total = _quote_base_group_cost(group) if group else 0
        for item in priced:
            if item["index"] in inside:
                continue
            fee, _formula = _quote_extra_amount(item["固定資産税額"])
            total += fee
        return total

    best_total = None
    best_frame: tuple[int, ...] = ()
    base_size = min(_QUOTE_BASIC_PARCELS, len(priced))
    if priced:
        for frame in candidates(base_size, 0, ()):
            total = normal_total(frame)
            if best_total is None or total < best_total:
                best_total = total
                best_frame = frame

    frame_indexes = set(best_frame)
    frame_parcels = [item for item in priced if item["index"] in frame_indexes]
    frame_lines = []
    frame_tax = sum(item["固定資産税額"] for item in frame_parcels)
    base_cost = _quote_base_group_cost(frame_parcels) if frame_parcels else 0
    base_surcharge = max(0, base_cost - _QUOTE_BASIC_FEE) if frame_parcels else 0
    if frame_parcels:
        frame_lines.append(
            {
                "地番": "、".join(item["地番"] for item in frame_parcels),
                "ハザード判定": "／".join(sorted({item["ハザード判定"] for item in frame_parcels})),
                "固定資産税額": _yen_text(frame_tax),
                "計算": f"基本引き取り料金（{len(frame_parcels)}筆・税込）",
                "金額": _yen_text(_QUOTE_BASIC_FEE),
                "_amount": _QUOTE_BASIC_FEE,
            }
        )
        if base_surcharge:
            frame_lines.append(
                {
                    "地番": "、".join(item["地番"] for item in frame_parcels),
                    "ハザード判定": "",
                    "固定資産税額": _yen_text(frame_tax),
                    "計算": "基本料金を上回る加算（筆数と年間固定資産税額）",
                    "金額": _yen_text(base_surcharge),
                    "_amount": base_surcharge,
                }
            )
    extra_lines = []
    risk_lines = []
    for item in priced:
        if item["index"] not in frame_indexes:
            amount, formula = _quote_extra_amount(item["固定資産税額"])
            extra_lines.append(
                {
                    "地番": item["地番"],
                    "ハザード判定": item["ハザード判定"],
                    "固定資産税額": _yen_text(item["固定資産税額"]),
                    "計算": formula,
                    "金額": _yen_text(amount),
                    "_amount": amount,
                }
            )
        if item["risk_amount"] > 0:
            area_m2 = item.get("面積_m2") or 0.0
            risk_lines.append(
                {
                    "地番": item["地番"],
                    "ハザード判定": item["ハザード判定"],
                    "固定資産税額": _yen_text(item["固定資産税額"]),
                    "地積": f"{_fmt_m2(area_m2)}㎡" if area_m2 > 0 else "未入力",
                    "計算": item["risk_formula"],
                    "金額": _yen_text(item["risk_amount"]),
                    "_amount": item["risk_amount"],
                }
            )
    frame_subtotal = sum(line["_amount"] for line in frame_lines)
    extra_subtotal = sum(line["_amount"] for line in extra_lines)
    risk_subtotal = sum(line["_amount"] for line in risk_lines)
    return {
        "frame_lines": frame_lines,
        "extra_lines": extra_lines,
        "risk_lines": risk_lines,
        "frame_count": len(best_frame),
        "frame_subtotal": frame_subtotal,
        "extra_subtotal": extra_subtotal,
        "risk_subtotal": risk_subtotal,
        "frame_tax": frame_tax,
        "base_surcharge": base_surcharge,
        "total": frame_subtotal + extra_subtotal + risk_subtotal,
    }



def _quote_item_label(line: dict) -> str:
    """見積書の明細に載せる項目名（基本料金と追加料金）。"""
    calc = str(line.get("計算", ""))
    if calc.startswith("基本引き取り料金") or calc.startswith("基本料金を上回る加算"):
        return f"{calc}（{line['地番']}）"
    return f"{line['地番']}（追加料金・{calc}）"


def _quote_risk_label(line: dict) -> str:
    """見積書の「リスク引き受け料」の内訳1行（筆ごと）。"""
    return f"{line['地番']}（{line['計算']}）"


def _quote_doc_url(total: int, rows: list[dict], plan: dict | None = None) -> str:
    """見積の合計・内訳・対象地を、書類作成ツールへ渡すURLにする。"""
    params: list[tuple[str, str]] = [("fee", str(total))]
    for line in ((plan or {}).get("frame_lines") or []) + ((plan or {}).get("extra_lines") or []):
        if line.get("_amount", 0) > 0:
            params.append(("item", f"{_quote_item_label(line)}|{line['_amount']}"))
    for line in (plan or {}).get("risk_lines") or []:
        if line.get("_amount", 0) > 0:
            params.append(("risk", f"{_quote_risk_label(line)}|{line['_amount']}"))
    receipt = str(st.session_state.get("receipt_no") or "").strip()
    if receipt:
        params.append(("receipt", receipt))
    report = {}
    for record in st.session_state.get("last_report") or []:
        label = f"{record.get('town') or ''} {record.get('chiban') or ''}".strip()
        report[label] = record
    for row in rows:
        label = str(row.get("地番") or "").strip()
        if not label or label == "（地番未入力）":
            continue
        record = report.get(label)
        if record:
            location = record.get("location") or {}
            area = _fmt_m2(location["area_m2"], comma=False) if location.get("area_m2") else ""
            params.append(("land", "|".join([
                str(record.get("address") or ""),
                str(record.get("chiban") or ""),
                area,
                str(row.get("固定資産税額") or ""),
            ])))
        else:
            params.append(("land", f"|{label}||{row.get('固定資産税額') or ''}"))
    docs_url = _normalized_url(_setting("DOCS_APP_URL")) or _DEFAULT_DOCS_APP_URL
    return docs_url + "?" + urllib.parse.urlencode(params)


def _show_quote_table(lines: list[dict]) -> None:
    st.dataframe(
        [{key: value for key, value in line.items() if not key.startswith("_")} for line in lines],
        hide_index=True,
        width="stretch",
    )


def _blank_quote_row() -> dict:
    return {"地番": "", "固定資産税額": 0, "ハザード判定": "通常", "面積_m2": 0.0}


def _quote_tax_text(value: object) -> str:
    """固定資産税の入力を、先頭の0がない半角数字にする。未入力は空欄。"""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        if isinstance(value, float) and math.isnan(value):
            return ""
        number = int(value)
        return "" if number <= 0 else str(number)
    text = str(value or "").translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    digits = "".join(ch for ch in text if ch.isdigit())
    return digits.lstrip("0")


def _quote_tax_value(value: object) -> int:
    text = _quote_tax_text(value)
    return int(text) if text else 0


def _quote_rows_from_widgets() -> list[dict]:
    rows = []
    index = 0
    while f"quote_tax_{index}" in st.session_state:
        rows.append(
            {
                "地番": str(st.session_state.get(f"quote_chiban_{index}") or ""),
                "固定資産税額": _quote_tax_value(st.session_state.get(f"quote_tax_{index}")),
                "ハザード判定": _quote_zone(st.session_state.get(f"quote_zone_{index}")),
                "面積_m2": _quote_area_m2(st.session_state.get(f"quote_area_{index}")),
            }
        )
        index += 1
    return rows


def _write_quote_widgets(rows: list[dict]) -> None:
    """入力欄を描く前に呼ぶ。各筆の税額・面積を手入力できる状態にする。"""
    cleaned = [
        {
            "地番": str(row.get("地番") or ""),
            "固定資産税額": _quote_tax_value(row.get("固定資産税額")),
            "ハザード判定": _quote_zone(row.get("ハザード判定")),
            "面積_m2": _quote_area_m2(row.get("面積_m2", row.get("地積"))),
        }
        for row in rows
    ] or [_blank_quote_row()]
    for index, row in enumerate(cleaned):
        st.session_state[f"quote_chiban_{index}"] = row["地番"]
        st.session_state[f"quote_tax_{index}"] = _quote_tax_text(row["固定資産税額"])
        st.session_state[f"quote_zone_{index}"] = row["ハザード判定"]
        area = row["面積_m2"]
        st.session_state[f"quote_area_{index}"] = _fmt_m2(area, comma=False) if area > 0 else ""
    index = len(cleaned)
    while f"quote_tax_{index}" in st.session_state or f"quote_area_{index}" in st.session_state:
        for name in ("chiban", "tax", "zone", "area"):
            st.session_state.pop(f"quote_{name}_{index}", None)
        index += 1
    st.session_state.quote_table = cleaned


def _add_quote_row() -> None:
    rows = _quote_rows_from_widgets() or list(st.session_state.get("quote_table") or [])
    rows.append(_blank_quote_row())
    _write_quote_widgets(rows)


def _delete_quote_row(index: int) -> None:
    rows = _quote_rows_from_widgets() or list(st.session_state.get("quote_table") or [])
    if 0 <= index < len(rows):
        del rows[index]
    _write_quote_widgets(rows)


def _load_quote_from_report() -> None:
    previous_tax = {row["地番"]: row["固定資産税額"] for row in _quote_rows_from_widgets()}
    previous_area = {row["地番"]: row.get("面積_m2") or 0.0 for row in _quote_rows_from_widgets()}
    loaded = []
    for record in st.session_state.get("last_report") or []:
        zone = _quote_zone(record["hazard"]["risk"]) if record.get("hazard") else "通常"
        chiban = f"{record.get('town') or ''} {record.get('chiban') or ''}".strip()
        location = record.get("location") or {}
        area_m2 = _quote_area_m2(location.get("area_m2") or previous_area.get(chiban) or 0)
        loaded.append(
            {
                "地番": chiban,
                "固定資産税額": previous_tax.get(chiban, 0),
                "ハザード判定": zone,
                "面積_m2": area_m2,
            }
        )
    if loaded:
        _write_quote_widgets(loaded)


def _sync_quote_with_report() -> None:
    """判定をやり直したとき、見積に入っている筆のハザード判定と面積を、最新の結果に合わせる。"""
    rows = _quote_rows_from_widgets()
    if not rows:
        return
    latest = {}
    for record in st.session_state.get("last_report") or []:
        label = f"{record.get('town') or ''} {record.get('chiban') or ''}".strip()
        hazard = record.get("hazard")
        if hazard:
            location = record.get("location") or {}
            latest[label] = (_quote_zone(hazard["risk"]), _quote_area_m2(location.get("area_m2")))
    for row in rows:
        if row["地番"] in latest:
            zone, area = latest[row["地番"]]
            row["ハザード判定"] = zone
            if area > 0:
                row["面積_m2"] = area
    _write_quote_widgets(rows)


def _unjudged_labels() -> list[str]:
    """位置が特定できず、警戒区域を判定できていない筆（見積では「通常」になっている）。"""
    labels = []
    for record in st.session_state.get("last_report") or []:
        if record.get("hazard") is None and not record.get("error"):
            labels.append(f"{record.get('town') or ''} {record.get('chiban') or ''}".strip())
    return labels


def _show_quote() -> None:
    if st.session_state.pop("quote_resync", False):
        _sync_quote_with_report()
    st.markdown("---")
    st.subheader("💴 引き取り費用の見積")
    st.caption(
        "各筆の固定資産税額（円）と地積（㎡）を入力してください。"
        "通常料金は、ホームページの料金シミュレーションと同じ計算です。"
        "1〜3筆は基本料金30万円を最低額とし、筆数と年間固定資産税額に応じて算出します。"
        "税額が高い場合は、基本料金を上回ることがあります。"
        "3筆を超える筆は、その筆の年間固定資産税額の区分で加算します。"
        "ホームページの概算は区域外の金額です。"
        "警戒区域（イエロー）は面積1,000㎡ごとに10万円、特別警戒区域（レッド）は1,000㎡ごとに20万円を、通常料金に加算します。"
        "一部でも区域に入っていれば対象です。"
    )
    if "quote_table" not in st.session_state:
        st.session_state.quote_table = [_blank_quote_row()]
    st.session_state.pop("quote_editor", None)
    for index, row in enumerate(st.session_state.quote_table):
        st.session_state.setdefault(f"quote_chiban_{index}", str(row.get("地番") or ""))
        st.session_state.setdefault(f"quote_zone_{index}", _quote_zone(row.get("ハザード判定")))
        tax_key = f"quote_tax_{index}"
        st.session_state[tax_key] = _quote_tax_text(st.session_state.get(tax_key, row.get("固定資産税額")))
        area_key = f"quote_area_{index}"
        if area_key not in st.session_state:
            area = _quote_area_m2(row.get("面積_m2"))
            st.session_state[area_key] = _fmt_m2(area, comma=False) if area > 0 else ""
    if st.session_state.get("last_report"):
        st.button("判定結果の地番を見積へ入れる", on_click=_load_quote_from_report)
        quote_labels = {row["地番"] for row in _quote_rows_from_widgets()}
        unjudged = [label for label in _unjudged_labels() if label in quote_labels]
        if unjudged:
            st.warning(
                "位置が特定できず、警戒区域を判定できていない筆があります："
                + "、".join(unjudged)
                + "。いまは「通常」で計算しています。上の「位置を指定して判定し直す」を使うか、"
                "ハザード判定を手で選んでください。"
            )
    edited_rows = []
    for index, _row in enumerate(st.session_state.quote_table):
        with st.container(border=True):
            title, remove = st.columns([4, 1])
            title.markdown(f"**{index + 1}筆目**")
            remove.button("削除", key=f"quote_del_{index}", on_click=_delete_quote_row, args=(index,))
            chiban = st.text_input(
                "地番",
                key=f"quote_chiban_{index}",
                placeholder="町名 地番",
            )
            tax_column, zone_column, area_column = st.columns(3)
            tax = tax_column.text_input(
                "固定資産税額（円）",
                key=f"quote_tax_{index}",
                placeholder="3000",
            )
            zone = zone_column.selectbox(
                "ハザード判定",
                ["通常", "イエロー", "レッド"],
                key=f"quote_zone_{index}",
            )
            area = area_column.text_input(
                "地積（㎡）",
                key=f"quote_area_{index}",
                placeholder="1234.5",
            )
            zone_name = _quote_zone(zone)
            area_m2 = _quote_area_m2(area)
            if zone_name == "通常":
                st.caption("通常の筆は、基本枠の料金、または枠外の追加料金で計算します。")
            else:
                amount, formula = _quote_risk_amount(zone_name, area_m2)
                st.write(f"この筆のリスク引受料　**{_yen_text(amount)}**（通常料金に加算）")
                st.caption(formula)
                if area_m2 <= 0:
                    st.warning("地積が未入力のため、1,000㎡分で仮計算しています。登記の地積を入れてください。")
            edited_rows.append(
                {
                    "地番": chiban,
                    "固定資産税額": _quote_tax_value(tax),
                    "ハザード判定": _quote_zone(zone),
                    "面積_m2": area_m2,
                }
            )
    st.session_state.quote_table = edited_rows or [_blank_quote_row()]
    st.button("筆を追加", on_click=_add_quote_row)
    rows = _quote_rows(edited_rows)
    if not rows:
        st.info("地番を1件以上入れると、見積を計算します。")
        return
    plan = _quote_plan(rows)
    st.metric("合計引き取り費用", _yen_text(plan["total"]))
    if plan["total"] > 0:
        st.link_button("この見積で書類を作る", _quote_doc_url(plan["total"], rows, plan))
        st.caption("書類作成ツールに、合計の引き取り費用、内訳、対象の土地、固定資産税額、入力した受付番号が入ります。見積書もここから作れます。")
    with st.container(border=True):
        st.markdown("**基本枠の内訳**")
        st.caption(
            f"{plan['frame_count']}筆 / 最大{_QUOTE_BASIC_PARCELS}筆　"
            f"固定資産税の合計 {_yen_text(plan['frame_tax'])}"
            + (
                f"　基本料金を上回る{_yen_text(plan['base_surcharge'])}を加算しています。"
                if plan.get("base_surcharge")
                else ""
            )
        )
        if plan["frame_lines"]:
            _show_quote_table(plan["frame_lines"])
            st.write(f"基本枠の小計　**{_yen_text(plan['frame_subtotal'])}**")
        else:
            st.write("基本枠に入る筆はありません。")
    with st.container(border=True):
        st.markdown("**枠外の追加内訳**")
        if plan["extra_lines"]:
            _show_quote_table(plan["extra_lines"])
            st.write(f"追加の小計　**{_yen_text(plan['extra_subtotal'])}**")
        else:
            st.write("追加の筆はありません。")
    with st.container(border=True):
        st.markdown("**リスク引受料（警戒区域・特別警戒区域）**")
        st.caption("イエローは1,000㎡ごとに10万円、レッドは1,000㎡ごとに20万円を通常料金に加算します。")
        if plan["risk_lines"]:
            _show_quote_table(plan["risk_lines"])
            st.write(f"リスク引受料　**{_yen_text(plan['risk_subtotal'])}**")
        else:
            st.write("警戒区域の筆はありません。")


def _needs_manual_location(record: dict) -> bool:
    location = record.get("location")
    if record.get("error") or not location:
        return False
    return location["precision"] in ("town", "banchi", "nearby")


def _show_area_editor(records: list[dict]) -> None:
    """各筆の地積を、登記簿の値に手入力で書き換えられるようにする（見積・書類にも、その値を使う）。"""
    targets = [
        (index, record)
        for index, record in enumerate(records)
        if record.get("location") and not record.get("error") and record["location"]["precision"] != "town"
    ]
    if not targets:
        return
    report_id = st.session_state.get("report_id", 0)
    st.markdown("---")
    st.subheader("📐 地積を手入力で修正")
    st.write(
        "結果の地積は、備付地図の図形から計算した値で、登記簿の地積とは少しずれます。"
        "登記簿の地積（㎡）を入れて「地積を反映」を押すと、結果・見積・書類にその値を使います。"
    )
    st.caption("0 にすると、備付地図から計算した値に戻します。")
    inputs: dict[int, float] = {}
    for index, record in targets:
        location = record["location"]
        label = f"{record['town']} {record['chiban']}".strip()
        current = float(location.get("area_m2") or 0.0)
        computed = location.get("area_computed")
        with st.container(border=True):
            note = "手入力済み" if location.get("area_manual") else (
                "備付地図から計算した値" if current > 0 else "地積の情報がありません"
            )
            st.markdown(f"**{label}**　（今の地積: {current:,.2f}㎡ ／ {note}）")
            inputs[index] = st.number_input(
                "登記簿の地積（㎡）",
                min_value=0.0,
                max_value=100_000_000.0,
                value=current,
                step=0.01,
                format="%.2f",
                key=f"area_edit_{report_id}_{index}_{current:.2f}_{int(bool(location.get('area_manual')))}",
            )
    if not st.button("地積を反映", type="primary", key=f"area_apply_{report_id}"):
        return
    changed = 0
    for index, value in inputs.items():
        location = records[index]["location"]
        current = float(location.get("area_m2") or 0.0)
        if abs(value - current) < 1e-9:
            continue
        if value > 0:
            if not location.get("area_manual"):
                location["area_computed"] = location.get("area_m2")
            location["area_m2"] = round(value, 2)
            location["area_manual"] = True
        else:
            location["area_m2"] = location.pop("area_computed", None)
            location.pop("area_manual", None)
        changed += 1
    if changed:
        st.session_state.last_report = records
        st.session_state.quote_resync = True
        st.rerun()


def _show_manual_locations(records: list[dict]) -> None:
    """地図で確かめた位置（Googleマップのピンなど）を入れて、判定し直せるようにする。

    位置が近似の筆は、いつも表示する。位置が見つかっている筆も、ずれているときのために折りたたんで置く。
    """
    approximate = [(index, record) for index, record in enumerate(records) if _needs_manual_location(record)]
    exact = [
        (index, record)
        for index, record in enumerate(records)
        if record.get("location")
        and not record.get("error")
        and record.get("hazard")
        and record["location"]["precision"] in ("parcel", "parent", "manual")
    ]
    if not approximate and not exact:
        return
    report_id = st.session_state.get("report_id", 0)
    st.markdown("---")
    st.subheader("📌 位置を指定して判定し直す")
    if approximate:
        st.write(
            "備付地図に位置が無い筆は、おおよその位置で表示しています。"
            "MAPPLE法務局地図などで地番を確かめたら、その場所の緯度経度か、地図のURLを入れてください。"
            "指定した位置で、判定をやり直します。"
        )
    else:
        st.write("位置がずれているときは、Googleマップなどでピンを合わせた場所のURLか緯度経度を入れてください。")
    st.caption(
        "入れられるもの: 「31.7869, 130.3964」の緯度経度、Googleマップ・地理院地図・MAPPLE・Yahoo!地図のURL。"
        "地図で筆の中心まで拡大してから、アドレスバーのURLをそのまま貼り付けられます。"
        "短縮URL（maps.app.goo.gl など）は読めないため、緯度経度を入れてください。"
        "手入力した地積は、位置を直しても、そのまま残ります。"
    )
    leftover = st.session_state.pop("manual_location_problems", None)
    if leftover:
        st.warning("位置を読み取れなかった筆: " + "、".join(leftover) + "。日本国内の緯度経度、または地図のURLを入れてください。")
    inputs: dict[int, str] = {}

    def _draw(index: int, record: dict) -> None:
        location = record["location"]
        label = f"{record['town']} {record['chiban']}".strip()
        with st.container(border=True):
            st.markdown(f"**{label}**　（今の位置: {_precision_note(location['precision'], location['display_name'])}）")
            inputs[index] = st.text_input(
                "指定する位置",
                key=f"manual_loc_{report_id}_{index}",
                placeholder="31.7869, 130.3964 または 地図のURL",
                label_visibility="collapsed",
            )
            columns = st.columns(2)
            columns[0].link_button(
                "MAPPLE法務局地図で地番を確かめる",
                _mapple_url(location["lat"], location["lon"]),
            )
            columns[1].link_button("Googleマップで開く", _google_maps_url(location["lat"], location["lon"]))

    for index, record in approximate:
        _draw(index, record)
    if exact:
        with st.expander("位置が見つかっている筆も、ピンで直す", expanded=not approximate):
            for index, record in exact:
                _draw(index, record)
    if not st.button("指定した位置で判定し直す", type="primary", key=f"manual_apply_{report_id}"):
        return
    changed = 0
    problems = []
    for index, text in inputs.items():
        if not text.strip():
            continue
        record = records[index]
        label = f"{record['town']} {record['chiban']}".strip()
        point = _parse_location_text(text)
        if point is None:
            problems.append(label)
            continue
        lat, lon = point
        try:
            hazard = assess_sediment_hazard(lat, lon, None)
        except HazardLookupError as exc:
            problems.append(f"{label}（{exc}）")
            continue
        previous = record.get("location") or {}
        record["location"] = {
            "lat": lat,
            "lon": lon,
            "display_name": f"{label}（緯度経度 {lat:.6f}, {lon:.6f}）",
            "precision": "manual",
            "polygon": None,
            "area_m2": None,
        }
        if previous.get("area_manual"):  # 手入力した地積は、位置を直しても残す
            record["location"]["area_m2"] = previous.get("area_m2")
            record["location"]["area_manual"] = True
        record["hazard"] = hazard
        changed += 1
    if problems:
        st.session_state.manual_location_problems = problems
    if changed:
        st.session_state.last_report = records
        st.session_state.quote_resync = True
    if changed or problems:
        st.rerun()


def _show_report(records: list[dict]) -> None:
    total = len(records)
    st.markdown("---")
    st.subheader("📊 調査結果レポート")
    if total == 1:
        record = records[0]
        if record["error"] or record["location"] is None:
            st.error(f"⚠️ {record['error']}")
        else:
            location = record["location"]
            hazard = record["hazard"]
            st.success("✅ 調査が完了しました！")
            st.write(f"**対象：** {record['address']}　{record['chiban']}")
            precision = location["precision"]
            if precision in ("parcel", "parent"):
                st.caption(_precision_note(precision, location["display_name"]))
            elif precision == "manual":
                st.info(f"指定された位置で判定しています：{location['display_name']}")
            elif precision == "banchi":
                st.warning(
                    "この地番は、備付地図に位置の情報がありません。"
                    f"代わりに、同じ番号の番地の位置（近似）を表示しています：{location['display_name']}\n\n"
                    "筆の実際の位置とは、ずれることがあります。判定は目安です。現地や地図で位置を確かめてください。"
                )
            elif precision == "nearby":
                st.warning(
                    "指定の地番そのものは見つかりませんでした。"
                    f"同じ番号で始まる別の筆を表示しています：{location['display_name']}\n\n"
                    "この筆の判定は、指定の地番の判定ではありません。"
                )
            else:
                st.warning(
                    "この地番の位置は特定できませんでした。表示しているのは、町名の代表点です："
                    f"{location['display_name']}\n\n"
                    "筆の位置ではないため、ハザードの判定は行っていません。"
                    "地番を確かめるか、地図で位置を探してください。"
                )
            area_m2 = location.get("area_m2")
            metric_columns = st.columns(3 if area_m2 else 2)
            with metric_columns[0]:
                st.metric(label="緯度", value=f"{location['lat']:.7f}")
            with metric_columns[1]:
                st.metric(label="経度", value=f"{location['lon']:.7f}")
            if area_m2:
                with metric_columns[2]:
                    st.metric(
                        label="地積（手入力）" if location.get("area_manual") else "地積",
                        value=f"{_fmt_m2(area_m2)} ㎡",
                    )
            if hazard:
                _show_risk_detail(hazard["risk"])
                st.caption(
                    "区域判定: ハザードマップポータル（国土数値情報 土砂災害警戒区域）。"
                    "2.5万分の1相当の参考図で、県の公示図の代わりにはなりません。"
                )
            st.write("📍 **取得した位置マップ**")
            _render_location_map(
                [_map_feature(f"{record['town']} {record['chiban']}".strip(), location, hazard)]
            )
            if hazard:
                st.caption("緑は区域外、黄は警戒区域、赤は特別警戒区域です。航空写真: 国土地理院")
            else:
                st.caption("航空写真: 国土地理院")
            if precision == "manual":
                st.caption("位置情報: 指定された位置")
            elif precision in ("town", "banchi"):
                st.caption("位置情報: 国土地理院 住所検索")
            elif location.get("source") == "local":
                st.caption(
                    "位置情報: 「登記所備付データ」（法務省）（https://www.geospatial.jp/ckan/organization/moj-46kagoshima）"
                    "を加工して作成（筆の代表点と面積を計算したもの）"
                )
            else:
                st.caption("位置情報: 登記所備付地図データ（法務省、G空間情報センター提供）")
    else:
        located = [
            record
            for record in records
            if record["location"] and record["location"]["precision"] != "town" and record["hazard"]
        ]
        missed = [record for record in records if record not in located]
        safe = [record for record in located if "安全" in record["hazard"]["risk"]]
        caution = [record for record in located if "イエロー" in record["hazard"]["risk"]]
        danger = [record for record in located if record not in safe and record not in caution]
        st.success(f"✅ {total}筆をまとめて調べました。")
        summary = st.columns(4)
        summary[0].metric("調べた筆", f"{total}")
        summary[1].metric("安全", f"{len(safe)}")
        summary[2].metric("要警戒", f"{len(caution)}")
        summary[3].metric("危険", f"{len(danger)}")
        areas = [
            record["location"]["area_m2"]
            for record in located
            if record["location"].get("area_m2")
        ]
        if areas:
            st.metric("地積の合計", f"{_fmt_m2(sum(areas))} ㎡")
        def _where(record: dict) -> str:
            return f"{record['town']} {record['chiban']}".strip()

        if danger:
            names = "、".join(_where(record) for record in danger)
            st.error(f"危険（特別警戒区域）の筆が {len(danger)} 件あります：{names}")
        if caution:
            names = "、".join(_where(record) for record in caution)
            st.warning(f"要警戒（警戒区域）の筆が {len(caution)} 件あります：{names}")
        if missed:
            names = "、".join(_where(record) for record in missed)
            st.caption(f"筆を特定できなかったもの {len(missed)} 件：{names}")

        rows = []
        for record in records:
            location = record["location"]
            if record["error"] or location is None:
                rows.append(
                    {
                        "所在": record["town"],
                        "地番": record["chiban"],
                        "判定": "取得できませんでした",
                        "地積（㎡）": "",
                        "緯度": "",
                        "経度": "",
                        "備考": record["error"],
                    }
                )
                continue
            if location["precision"] == "town" or record["hazard"] is None:
                rows.append(
                    {
                        "所在": record["town"],
                        "地番": record["chiban"],
                        "判定": "筆が見つかりません",
                        "地積（㎡）": "",
                        "緯度": "",
                        "経度": "",
                        "備考": _precision_note(location["precision"], location["display_name"]),
                    }
                )
                continue
            area_m2 = location.get("area_m2")
            rows.append(
                {
                    "所在": record["town"],
                    "地番": record["chiban"],
                    "判定": _risk_short(record["hazard"]["risk"]),
                    "地積（㎡）": _fmt_m2(area_m2) if area_m2 else "",
                    "緯度": f"{location['lat']:.7f}",
                    "経度": f"{location['lon']:.7f}",
                    "備考": _precision_note(location["precision"], location["display_name"]),
                }
            )
        st.dataframe(rows, hide_index=True, width="stretch")
        st.caption(
            "区域判定: ハザードマップポータル（国土数値情報 土砂災害警戒区域）。"
            "2.5万分の1相当の参考図で、県の公示図の代わりにはなりません。"
        )
        map_features = [
            _map_feature(
                f"{record['town']} {record['chiban']}".strip(),
                record["location"],
                record["hazard"],
            )
            for record in located
            if record["location"].get("polygon") or record["location"]["precision"] != "town"
        ]
        if map_features:
            st.write("📍 **取得した位置マップ**")
            _render_location_map(map_features)
            st.caption("緑は区域外、黄は警戒区域、赤は特別警戒区域です。航空写真: 国土地理院")
            st.caption("位置情報: 登記所備付地図データ（法務省、G空間情報センター提供）")
            approximate = [
                record for record in located if record["location"]["precision"] in ("banchi", "nearby")
            ]
            if approximate:
                names = "、".join(_where(record) for record in approximate)
                overlap = len({(r["location"]["lat"], r["location"]["lon"]) for r in approximate}) < len(approximate)
                st.warning(
                    f"{len(approximate)}筆は、筆そのものの位置ではなく、近似の位置です（備考欄を見てください）：{names}"
                    + ("\n\n同じ番号の番地を使っているため、地図のピンが同じ場所に重なっています。" if overlap else "")
                )
    _show_area_editor(records)
    _show_manual_locations(records)
    _show_share(records)

# --- 実行ボタンが押された時の処理 ---
if submitted:
    parcels = _parse_parcels(parcel_text, known_towns, base_address, default_town)
    if not parcels:
        st.warning("⚠️ 町名と地番を入力してください。")
    else:
        if len(parcels) > _CHIBAN_LIMIT:
            st.warning(f"一度に調べられるのは{_CHIBAN_LIMIT}筆までです。先頭の{_CHIBAN_LIMIT}筆を調べます。")
            parcels = parcels[:_CHIBAN_LIMIT]
        status = st.empty()
        records = []
        total = len(parcels)
        for index, parcel in enumerate(parcels, start=1):
            label = f"{parcel['town']} {parcel['chiban']}".strip()
            status.progress((index - 1) / total, text=f"{index} / {total} 筆を調べています（{label}）")
            if parcel["error"] or not parcel["address"] or not parcel["chiban"]:
                records.append(
                    {
                        "address": parcel["address"],
                        "town": parcel["town"],
                        "chiban": parcel["chiban"],
                        "location": None,
                        "hazard": None,
                        "error": parcel["error"] or "町名と地番を入力してください。",
                    }
                )
                continue
            try:
                location = geocode_address(parcel["address"], parcel["chiban"])
                if location["precision"] == "town":
                    hazard = None
                else:
                    hazard = assess_sediment_hazard(
                        location["lat"], location["lon"], location.get("polygon")
                    )
                records.append(
                    {
                        "address": parcel["address"],
                        "town": parcel["town"],
                        "chiban": parcel["chiban"],
                        "location": location,
                        "hazard": hazard,
                        "error": "",
                    }
                )
            except (GeocodeError, HazardLookupError) as exc:
                records.append(
                    {
                        "address": parcel["address"],
                        "town": parcel["town"],
                        "chiban": parcel["chiban"],
                        "location": None,
                        "hazard": None,
                        "error": str(exc),
                    }
                )
        status.empty()
        st.session_state.last_report = records
        st.session_state.report_id = st.session_state.get("report_id", 0) + 1

if st.session_state.get("last_report"):
    _show_report(st.session_state.last_report)

_show_quote()
