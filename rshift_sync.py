import os
import re
import hashlib
import time
from calendar import monthrange
from datetime import datetime, timezone, timedelta, date
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from icalendar import Calendar, Event

BASE_URL = os.getenv("RSHIFT_BASE_URL", "https://sgy5zm.rshift.jp").rstrip("/")
LOGIN_URL = os.getenv("RSHIFT_LOGIN_URL", "").strip()
STAFF_PAGE_URL = os.getenv("RSHIFT_STAFF_PAGE_URL", "").strip()
USER_ID = os.environ["RSHIFT_USER_ID"]
PASSWORD = os.environ["RSHIFT_PASSWORD"]
HOME_ADDRESS = os.getenv("RSHIFT_HOME_ADDRESS", "").strip()
HOME_LAT = os.getenv("RSHIFT_HOME_LAT", "").strip()
HOME_LON = os.getenv("RSHIFT_HOME_LON", "").strip()
OUTPUT = Path(os.getenv("OUTPUT_ICS_PATH", "docs/shift_calendar.ics"))
JST = timezone(timedelta(hours=9))
TIME_RE = re.compile(r"(?:[01]?\d|2[0-3])[:：][0-5]\d")
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
GEOCODE_CACHE = {}
LAST_GEOCODE_REQUEST = 0.0
TRAVEL_BUFFER_MINUTES = 15
NORMAL_WORKPLACE = "岩成台店"


def target_month():
    value = os.getenv("RSHIFT_TARGET_MONTH", "").strip()
    if value:
        m = re.fullmatch(r"(20\d{2})-(0[1-9]|1[0-2])", value)
        if not m:
            raise RuntimeError("RSHIFT_TARGET_MONTH は YYYY-MM 形式で指定してください")
        return int(m.group(1)), int(m.group(2))
    now = datetime.now(JST)
    return now.year, now.month


def make_shift(d, times):
    if d is None or len(times) < 2:
        return None
    try:
        sh, sm = map(int, re.split(r"[:：]", times[0]))
        eh, em = map(int, re.split(r"[:：]", times[1]))
        start = datetime(d.year, d.month, d.day, sh, sm, tzinfo=JST)
        end = datetime(d.year, d.month, d.day, eh, em, tzinfo=JST)
    except (TypeError, ValueError):
        return None
    if end <= start:
        end += timedelta(days=1)
    return start, end


def find_login_form(response):
    soup = BeautifulSoup(response.text, "html.parser")
    for form in soup.find_all("form"):
        if any(i.get("type", "").lower() == "password" for i in form.select("input[name]")):
            return form, urljoin(response.url, form.get("action") or response.url)
    return None, None


def detect_login_fields(form):
    inputs = form.select("input[name]")
    password = next((i["name"] for i in inputs if i.get("type", "").lower() == "password"), "password")
    candidates = ("login_id", "userid", "user_id", "username", "login", "staff_id", "id")
    user = next((n for n in candidates if any(i.get("name") == n for i in inputs)), None)
    if not user:
        text_inputs = [i for i in inputs if i.get("type", "text").lower() in ("text", "email")]
        user = text_inputs[0].get("name") if text_inputs else os.getenv("RSHIFT_ID_FIELD", "login_id")
    return user, password


def login_session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/128 Safari/537.36",
        "Accept-Language": "ja,en;q=0.8",
    })
    urls = [u for u in (LOGIN_URL, BASE_URL + "/", BASE_URL + "/staff/", BASE_URL + "/staffpage/", BASE_URL + "/login/") if u]
    response = None
    form = None
    post_url = None
    for url in dict.fromkeys(urls):
        try:
            r = s.get(url, timeout=30, allow_redirects=True)
            if r.status_code >= 400:
                continue
            f, action = find_login_form(r)
            if f is not None:
                response, form, post_url = r, f, action
                break
            if "ログアウト" in r.text or "シフト" in r.text:
                response = r
                break
        except requests.RequestException:
            continue
    if response is None:
        raise RuntimeError("R-Shiftのログイン画面を取得できませんでした")
    if form is not None:
        data = {}
        for inp in form.select("input[name]"):
            typ = inp.get("type", "").lower()
            if typ not in {"submit", "button", "image", "password"}:
                data[inp["name"]] = inp.get("value", "")
        user_field, password_field = detect_login_fields(form)
        data[user_field] = USER_ID
        data[password_field] = PASSWORD
        r = s.post(post_url, data=data, timeout=30, allow_redirects=True)
        r.raise_for_status()
        if BeautifulSoup(r.text, "html.parser").find("input", {"type": "password"}) and "ログアウト" not in r.text:
            raise RuntimeError("R-Shiftへのログインに失敗した可能性があります")
        response = r
    return s, response


def extract_staff_name(html):
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(["a", "span", "div", "p", "td", "th", "label"]):
        text = tag.get_text(" ", strip=True)
        if "パスワードを変更" in text and "ログアウト" in text:
            prefix = text.split("パスワードを変更", 1)[0].strip()
            if ">" in prefix:
                prefix = prefix.rsplit(">", 1)[-1].strip()
            if prefix and len(prefix) <= 40:
                return prefix
    raise RuntimeError("ログイン中の従業員名を取得できませんでした")


def fetch_staff_page():
    s, response = login_session()
    staff_name = extract_staff_name(response.text)
    targets = ([STAFF_PAGE_URL] if STAFF_PAGE_URL else []) + [response.url, BASE_URL + "/staffpage/", BASE_URL + "/staff/"]
    page = None
    for target in dict.fromkeys(targets):
        try:
            r = s.get(target, timeout=30, allow_redirects=True)
            if r.status_code < 400 and ("ログイン" not in r.text or "ログアウト" in r.text):
                page = r
                break
        except requests.RequestException:
            continue
    if page is None:
        raise RuntimeError("ログイン後のスタッフページを取得できませんでした")

    year, month = target_month()
    first = f"{year:04d}{month:02d}01"
    last = f"{year:04d}{month:02d}{monthrange(year, month)[1]:02d}"
    soup = BeautifulSoup(page.text, "html.parser")
    monthly_form = next((f for f in soup.find_all("form") if "/staffpage/monthly.php" in (f.get("action") or "")), None)
    if monthly_form is None:
        raise RuntimeError("R-Shift月間シフトフォームを見つけられませんでした")
    data = {}
    for inp in monthly_form.select("input[name]"):
        typ = inp.get("type", "").lower()
        if typ not in {"submit", "button", "image"}:
            data[inp["name"]] = inp.get("value", "")
    data["target_date_from"] = first
    data["target_date_to"] = last
    action = urljoin(page.url, monthly_form.get("action") or "/staffpage/monthly.php")
    r = s.post(action, data=data, timeout=30, allow_redirects=True)
    r.raise_for_status()
    if "ログイン" in r.text and "ログアウト" not in r.text:
        raise RuntimeError("対象月の月間シフトページ取得時にログインへ戻されました")
    print(f"R-Shift対象月: {year:04d}-{month:02d}")
    return r.text, year, month, staff_name


def normalize_shop_name(text):
    text = re.sub(r"\s+", " ", text.strip())
    if not text:
        return None
    parts = text.split(" ")
    if len(parts) % 2 == 0:
        half = len(parts) // 2
        if parts[:half] == parts[half:]:
            return " ".join(parts[:half])
    return text


def extract_help_shop(node):
    """R-Shiftの応援セルから応援先店舗名を取得する。セル内の複数表示要素を誤連結しない。"""
    known_names = (
        "ことぶき店", "六軒屋店", "味美店", "岩成台店",
        "大手店", "篠木店", "高蔵寺北店", "高蔵寺店",
        "春日井中央",
    )

    def canonical_from_text(value):
        value = normalize_shop_name(value or "")
        if not value:
            return None
        matches = [name for name in known_names if name in value]
        if len(matches) == 1:
            return matches[0]
        if value in known_names:
            return value
        return None

    # 店舗名専用要素・属性を優先する。
    for shop_node in node.select(".help_shop"):
        for attr in ("data-shop-name", "data-store-name", "title", "aria-label"):
            value = canonical_from_text(shop_node.get(attr, ""))
            if value:
                return value
        value = canonical_from_text(shop_node.get_text(" ", strip=True))
        if value:
            return value

    for attr in ("data-shop-name", "data-store-name", "data-help-shop", "title", "aria-label"):
        value = canonical_from_text(node.get(attr, ""))
        if value:
            return value

    # セル全体のテキストではなく、個々のテキストノードから単独店舗名を抽出する。
    for text_node in node.find_all(string=True):
        value = canonical_from_text(str(text_node))
        if value:
            return value

    text = node.get_text(" ", strip=True)
    text = TIME_RE.sub(" ", text)
    text = text.replace("応援", " ")
    return canonical_from_text(text)

def parse_staff_month(html, year, month, staff_name):
    soup = BeautifulSoup(html, "html.parser")
    table = soup.select_one("table.staffpage-monthly-table")
    if table is None:
        raise RuntimeError("月間シフト表を見つけられませんでした")
    target_row = None
    for row in table.find_all("tr"):
        cells = row.find_all(["td", "th"])
        if cells and staff_name in cells[0].get_text(" ", strip=True):
            target_row = row
            break
    if target_row is None:
        raise RuntimeError("ログイン中の従業員の月間シフト行を特定できませんでした")
    cells = target_row.find_all(["td", "th"])
    if len(cells) < 2:
        raise RuntimeError("従業員シフト行の構造を認識できませんでした")
    shift_cols = cells[1].select(".staff_row.shift_col")
    days = monthrange(year, month)[1]
    if len(shift_cols) < days:
        raise RuntimeError(f"月間シフト列数が不足しています: {len(shift_cols)} / {days}")

    shifts = []
    seen = set()
    for idx, node in enumerate(shift_cols[:days]):
        classes = set(node.get("class", []))
        if "holiday_shift" in classes or "working_shift" not in classes:
            continue
        d = date(year, month, idx + 1)

        times = TIME_RE.findall(node.get_text(" ", strip=True))
        if "help_shift" in classes:
            shop = extract_help_shop(node)
            summary = f"{shop}応援" if shop else "応援"
            # 応援勤務は登録時刻にかかわらず、09:00～21:00で固定登録する。
            shift = make_shift(d, ["09:00", "21:00"])
            if not shift:
                raise RuntimeError(f"応援勤務の固定時刻を設定できませんでした: {d.isoformat()} {shop or ''}")
            item = (shift[0], shift[1], summary, shop, True)
        else:
            if len(times) < 2:
                continue
            shift = make_shift(d, times[:2])
            if not shift:
                continue
            item = (shift[0], shift[1], "店舗勤務", NORMAL_WORKPLACE, False)

        key = (item[0], item[1], item[2], item[3])
        if key not in seen:
            seen.add(key)
            shifts.append(item)

    # 個別のシフト変更。対象日の既存勤務を除去してから指定内容に置き換える。
    manual_overrides = {
        date(2026, 11, 20): [("春日井中央応援", "春日井中央", "10:00", "20:00")],
        date(2026, 11, 22): [("ことぶき店応援", "ことぶき店", "10:00", "19:00")],
        date(2026, 11, 23): [("高蔵寺店応援", "高蔵寺店", "09:45", "21:00")],
        date(2026, 11, 29): [("高蔵寺店応援", "高蔵寺店", "09:45", "21:00")],
        # 12/26はことぶき店→六軒屋店の2店舗勤務。
        date(2026, 12, 26): [
            ("ことぶき店勤務", "ことぶき店", "10:00", "14:00"),
            ("六軒屋店勤務", "六軒屋店", "16:00", "21:00"),
        ],
    }
    for override_date, day_overrides in manual_overrides.items():
        if override_date.year == year and override_date.month == month:
            shifts = [item for item in shifts if item[0].date() != override_date]
            for summary, shop, start_time, end_time in day_overrides:
                shift = make_shift(override_date, [start_time, end_time])
                if not shift:
                    raise RuntimeError(f"個別変更シフトの時刻を設定できませんでした: {override_date.isoformat()} {shop}")
                shifts.append((shift[0], shift[1], summary, shop, True))

    return sorted(shifts, key=lambda item: item[0])


def geocode(query):
    """複数の住所検索サービスを順に試す。単一サービスの障害・無応答で同期全体を止めない。"""
    global LAST_GEOCODE_REQUEST
    if query in GEOCODE_CACHE:
        return GEOCODE_CACHE[query]

    headers = {"User-Agent": "r-shift-sync/1.2 (GitHub Actions)"}
    coords = None

    # 1) Nominatim。利用規約に従いリクエスト間隔を1秒以上空ける。
    try:
        wait = 1.05 - (time.monotonic() - LAST_GEOCODE_REQUEST)
        if wait > 0:
            time.sleep(wait)
        response = requests.get(
            NOMINATIM_URL,
            params={"q": query, "format": "json", "limit": 1, "countrycodes": "jp"},
            headers=headers,
            timeout=20,
        )
        LAST_GEOCODE_REQUEST = time.monotonic()
        response.raise_for_status()
        results = response.json()
        if results:
            coords = (float(results[0]["lon"]), float(results[0]["lat"]))
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        print(f"Nominatim検索失敗。次のサービスへ切替: {query} ({exc})")

    # 2) Photon。Nominatimが無応答・該当なしの場合の独立した代替サービス。
    if coords is None:
        try:
            photon = requests.get(
                "https://photon.komoot.io/api/",
                params={"q": query, "limit": 1, "lang": "ja"},
                headers=headers,
                timeout=20,
            )
            photon.raise_for_status()
            features = photon.json().get("features", [])
            if features:
                lon, lat = features[0]["geometry"]["coordinates"][:2]
                coords = (float(lon), float(lat))
        except (requests.RequestException, ValueError, KeyError, TypeError, IndexError) as exc:
            print(f"Photon検索失敗。次のサービスへ切替: {query} ({exc})")

    # 3) 国土地理院。住所検索専用の最終フォールバック。
    if coords is None:
        try:
            gsi = requests.get(
                "https://msearch.gsi.go.jp/address-search/AddressSearch",
                params={"q": query},
                headers=headers,
                timeout=20,
            )
            gsi.raise_for_status()
            gsi_results = gsi.json()
            if gsi_results:
                lon, lat = gsi_results[0]["geometry"]["coordinates"][:2]
                coords = (float(lon), float(lat))
        except (requests.RequestException, ValueError, KeyError, TypeError, IndexError) as exc:
            print(f"国土地理院検索失敗: {query} ({exc})")

    GEOCODE_CACHE[query] = coords
    if coords is None:
        print(f"住所検索結果なし: {query}")
    else:
        print(f"住所検索成功: {query} -> {coords[1]:.6f}, {coords[0]:.6f}")
    return coords


def get_shop_coordinates(shop):
    """店舗名から位置を取得する。既知店舗は住所を優先し、未知店舗は住所検索に失敗した時点で明示的に相談対象とする。"""
    known_addresses = {
        "岩成台店": "愛知県春日井市岩成台5丁目2番7",
        "六軒屋店": "〒486-0842 愛知県春日井市六軒屋町5丁目22",
        "味美店": "〒486-0955 愛知県春日井市二子町2丁目3-15",
        "ことぶき店": "〒486-0831 愛知県春日井市ことぶき町8-3",
        "大手店": "愛知県春日井市大手町3丁目21番地6",
        "篠木店": "愛知県春日井市篠木町七丁目45番地23",
        "高蔵寺店": "愛知県春日井市高蔵寺町1丁目46番地",
        "高蔵寺北店": "愛知県春日井市東神明町1丁目12番地4",
    }
    aliases = {
        "ことぶき店": [
            "スギ薬局 ことぶき店 〒486-0831 愛知県春日井市ことぶき町8-3",
            "愛知県春日井市ことぶき町8-3",
        ],
        "六軒屋店": [
            "スギ薬局 六軒屋店 〒486-0842 愛知県春日井市六軒屋町5丁目22",
            "愛知県春日井市六軒屋町5丁目22",
        ],
    }
    queries = []
    if shop in known_addresses:
        # 郵便番号記号や表記ゆれを除いた住所も検索し、住所検索サービス間の差を吸収する。
        address = known_addresses[shop]
        clean_address = re.sub(r"^〒?\d{3}-?\d{4}\s*", "", address)
        queries.extend([
            clean_address,
            clean_address.replace("丁目", "-").replace("番地", "-").replace(" ", ""),
            f"スギ薬局 {shop} {clean_address}",
            f"{shop} 愛知県春日井市",
        ])
    queries += aliases.get(shop, [])
    queries += [
        f"スギ薬局 {shop} 愛知県春日井市",
        f"スギ薬局 {shop} 愛知県",
        f"{shop} 愛知県春日井市",
        f"{shop} 愛知県",
    ]
    seen = set()
    for query in queries:
        if query in seen:
            continue
        seen.add(query)
        try:
            coords = geocode(query)
        except requests.RequestException as exc:
            print(f"店舗位置検索をスキップ: {query} ({exc})")
            continue
        if coords:
            return coords
    return None


def route_minutes(origin, destination):
    response = requests.get(
        f"https://router.project-osrm.org/route/v1/driving/{origin[0]},{origin[1]};{destination[0]},{destination[1]}",
        params={"overview": "false"},
        timeout=30,
    )
    response.raise_for_status()
    routes = response.json().get("routes", [])
    if not routes:
        return None
    return max(1, round(routes[0]["duration"] / 60))


def home_coordinates():
    """GitHub Secretsの緯度・経度を優先し、未設定時だけ住所へフォールバックする。"""
    if HOME_LAT and HOME_LON:
        try:
            lat = float(HOME_LAT)
            lon = float(HOME_LON)
        except ValueError as exc:
            raise RuntimeError("RSHIFT_HOME_LAT / RSHIFT_HOME_LON は数値で指定してください") from exc
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise RuntimeError("RSHIFT_HOME_LAT / RSHIFT_HOME_LON の範囲が不正です")
        return lon, lat

    if HOME_ADDRESS:
        origin = geocode(HOME_ADDRESS)
        if origin:
            return origin

    raise RuntimeError("RSHIFT_HOME_LAT / RSHIFT_HOME_LON が未設定で、RSHIFT_HOME_ADDRESSからも自宅位置を取得できませんでした")


def add_travel_events(cal, shifts):
    home = home_coordinates()
    unknown_shops = []
    previous_by_day = {}

    for start, end, summary, location, is_help in sorted(shifts, key=lambda item: item[0]):
        destination_name = location if is_help and location else NORMAL_WORKPLACE
        destination = get_shop_coordinates(destination_name)
        if not destination:
            unknown_shops.append(destination_name)
            continue

        # 同じ日に複数店舗へ出勤する場合、2店舗目以降は直前の勤務店舗を出発地にする。
        previous = previous_by_day.get(start.date())
        if previous and previous[0] <= start:
            origin_name, origin = previous[1], previous[2]
            travel_summary = "店舗間移動"
        else:
            origin_name, origin = "自宅", home
            travel_summary = "出勤移動"

        try:
            minutes = route_minutes(origin, destination)
        except requests.RequestException as exc:
            raise RuntimeError(f"{origin_name}から{destination_name}までの移動時間を取得できませんでした: {exc}") from exc
        if minutes is None:
            raise RuntimeError(f"{origin_name}から{destination_name}までのルートが見つからないため、移動時間を算出できませんでした")

        total_minutes = minutes + TRAVEL_BUFFER_MINUTES
        departure = start - timedelta(minutes=total_minutes)
        if previous and previous[0] <= start and departure < previous[0]:
            raise RuntimeError(
                f"{origin_name}から{destination_name}への移動時間（予備時間込み）が前の勤務終了時刻を超えます: "
                f"{start.date().isoformat()} {origin_name}終了 {previous[0].strftime('%H:%M')} / "
                f"{destination_name}開始 {start.strftime('%H:%M')}"
            )

        event = Event()
        uid_source = f"travel|{departure.isoformat()}|{start.isoformat()}|{origin_name}|{destination_name}|{minutes}|{TRAVEL_BUFFER_MINUTES}"
        event.add("uid", hashlib.sha256(uid_source.encode()).hexdigest() + "@r-shift-sync")
        event.add("summary", travel_summary)
        event.add("dtstart", departure)
        event.add("dtend", start)
        event.add("location", f"{origin_name} → {destination_name}")
        event.add("X-RSHIFT-ORIGIN", origin_name)
        event.add("X-RSHIFT-DESTINATION", destination_name)
        event.add("X-RSHIFT-TRAVEL-MINUTES", str(minutes))
        event.add("X-RSHIFT-TRAVEL-BUFFER-MINUTES", str(TRAVEL_BUFFER_MINUTES))
        event.add("X-APPLE-TRAVEL-ADVISORY-BEHAVIOR", "AUTOMATIC")
        event.add("dtstamp", datetime.now(timezone.utc))
        cal.add_component(event)

        previous_by_day[start.date()] = (end, destination_name, destination)

    if unknown_shops:
        shops = "、".join(dict.fromkeys(unknown_shops))
        raise RuntimeError(
            f"勤務先店舗の住所を特定できないため、移動時間を算出できませんでした: {shops}。"
            "店舗住所を教えていただければ登録します。"
        )


def build_calendar(shifts):
    cal = Calendar()
    cal.add("prodid", "-//r-shift-sync//JP")
    cal.add("version", "2.0")
    cal.add("calscale", "GREGORIAN")
    cal.add("X-WR-CALNAME", "R-Shift シフト")
    cal.add("X-WR-TIMEZONE", "Asia/Tokyo")

    for start, end, summary, location, is_help in shifts:
        event = Event()
        uid_source = f"{start.isoformat()}|{end.isoformat()}|{summary}|{location or ''}"
        event.add("uid", hashlib.sha256(uid_source.encode()).hexdigest() + "@r-shift-sync")
        event.add("summary", summary)
        event.add("dtstart", start)
        event.add("dtend", end)
        if location:
            event.add("location", location)
        event.add("dtstamp", datetime.now(timezone.utc))
        cal.add_component(event)

    add_travel_events(cal, shifts)
    return cal


def main():
    html, year, month, staff_name = fetch_staff_page()
    shifts = parse_staff_month(html, year, month, staff_name)
    if not shifts:
        raise RuntimeError("対象月の確定勤務シフトを0件取得しました")
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_bytes(build_calendar(shifts).to_ical())
    help_count = sum(1 for _, _, summary, _, is_help in shifts if is_help)
    print(f"{len(shifts)}件のシフト（うち応援{help_count}件）を {OUTPUT} に出力しました。")


if __name__ == "__main__":
    main()
