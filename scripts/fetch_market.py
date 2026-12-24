import csv
import io
import json
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import requests

try:
    from curl_cffi import requests as curl_requests
except ImportError:
    curl_requests = None

JST = timezone(timedelta(hours=9))
DATA_FILE = os.path.join("docs", "data", "market.json")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/plain,text/csv,*/*",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
    "Referer": "https://www.jepx.jp/electricpower/market-data/spot/",
}


def http_get_text(url, timeout=30):
    res = requests.get(url, headers=HEADERS, timeout=timeout)
    if res.status_code == 403 and curl_requests is not None:
        res = curl_requests.get(
            url,
            impersonate="chrome",
            headers={"Referer": HEADERS["Referer"], "Accept-Language": HEADERS["Accept-Language"]},
            timeout=timeout,
        )
    res.raise_for_status()

    # 文字コード判別（UTF-8-SIG / CP932）
    for enc in ("utf-8-sig", "cp932"):
        try:
            return res.content.decode(enc)
        except UnicodeDecodeError:
            continue
    return res.content.decode("utf-8", errors="replace")


def to_float(val):
    if val is None:
        return None
    s = str(val).strip().replace(",", "")
    if s == "":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def slot_to_label(slot_num):
    """時刻コード 1..48 を '00:00'..'23:30' に変換"""
    minutes = (slot_num - 1) * 30
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def get_jepx_latest_fy():
    """JEPXの最新年度を取得（失敗時は現在日付から算出）"""
    try:
        txt = http_get_text("https://www.jepx.jp/js/get_graph_year.php?dir=spot_summary", timeout=15)
        parts = [p.strip() for p in txt.split(",") if p.strip().isdigit()]
        if parts:
            return int(parts[0])
    except Exception as e:
        print(f"JEPX年度取得フォールバック: {e}")

    now = datetime.now(JST)
    return now.year - 1 if now.month < 4 else now.year


def parse_jepx_spot_csv(csv_text):
    """JEPXスポットCSVを日付ごとのdictにパース"""
    by_date = defaultdict(dict)
    reader = csv.reader(io.StringIO(csv_text))
    next(reader, None)  # ヘッダ行をスキップ

    for row in reader:
        if len(row) < 15:
            continue
        raw_date = row[0].strip()
        m = re.match(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})", raw_date)
        if not m:
            continue
        date_key = f"{int(m.group(1)):04d}/{int(m.group(2)):02d}/{int(m.group(3)):02d}"

        try:
            slot = int(row[1].strip())
        except ValueError:
            continue

        by_date[date_key][slot] = {
            "volume": to_float(row[4]),
            "system": to_float(row[5]),
            "hokkaido": to_float(row[6]),
            "tohoku": to_float(row[7]),
            "tokyo": to_float(row[8]),
            "chubu": to_float(row[9]),
            "hokuriku": to_float(row[10]),
            "kansai": to_float(row[11]),
            "chugoku": to_float(row[12]),
            "shikoku": to_float(row[13]),
            "kyushu": to_float(row[14]),
        }
    return by_date


def avg(nums):
    valid = [n for n in nums if n is not None]
    return round(sum(valid) / len(valid), 2) if valid else None


def fetch_jepx_spot(trend_days=30):
    latest_fy = get_jepx_latest_fy()
    by_date = defaultdict(dict)

    # 最新年度CSVを取得し、30日分に満たなければ前年度も取得
    for fy in (latest_fy, latest_fy - 1):
        url = f"https://www.jepx.jp/js/csv_read.php?dir=spot_summary&file=spot_summary_{fy}.csv"
        try:
            csv_text = http_get_text(url, timeout=30)
            parsed = parse_jepx_spot_csv(csv_text)
            for d, slots in parsed.items():
                by_date[d].update(slots)
        except Exception as e:
            print(f"[JEPX {fy}年度] 取得失敗: {e}")
        if len(by_date) >= trend_days:
            break

    if not by_date:
        raise RuntimeError("JEPXスポットデータを1件も取得できませんでした")

    sorted_dates = sorted(by_date.keys())
    latest_date = sorted_dates[-1]
    prev_date = sorted_dates[-2] if len(sorted_dates) >= 2 else None

    def extract_48(d_key):
        if not d_key:
            return None
        slots_dict = by_date[d_key]
        keys = ["system", "hokkaido", "tohoku", "tokyo", "chubu", "hokuriku", "kansai", "chugoku", "shikoku", "kyushu", "volume"]
        res = {"date": d_key, "labels": [slot_to_label(s) for s in range(1, 49)]}
        for k in keys:
            res[k] = [slots_dict.get(s, {}).get(k) for s in range(1, 49)]
        return res

    latest_48 = extract_48(latest_date)
    prev_48 = extract_48(prev_date)

    # KPIサマリー（最新日と前日比較）
    sys_vals = [v for v in latest_48["system"] if v is not None]
    prev_sys_avg = avg(prev_48["system"]) if prev_48 else None
    latest_sys_avg = avg(sys_vals)
    diff_sys = round(latest_sys_avg - prev_sys_avg, 2) if (latest_sys_avg is not None and prev_sys_avg is not None) else None

    vol_vals = [v for v in latest_48["volume"] if v is not None]
    total_vol_mwh = round(sum(vol_vals) / 1000, 1) if vol_vals else None  # kWh -> MWh換算

    # 直近30日の日平均トレンド
    recent_dates = sorted_dates[-trend_days:]
    daily_trend = {
        "dates": [d[5:] for d in recent_dates],  # MM/DD 表記
        "full_dates": recent_dates,
        "system": [],
        "tokyo": [],
        "kansai": [],
        "max_system": [],
        "min_system": [],
    }
    for d in recent_dates:
        s_map = by_date[d]
        sys_day = [s_map[s]["system"] for s in sorted(s_map) if s_map[s]["system"] is not None]
        tok_day = [s_map[s]["tokyo"] for s in sorted(s_map) if s_map[s]["tokyo"] is not None]
        kan_day = [s_map[s]["kansai"] for s in sorted(s_map) if s_map[s]["kansai"] is not None]
        daily_trend["system"].append(avg(sys_day))
        daily_trend["tokyo"].append(avg(tok_day))
        daily_trend["kansai"].append(avg(kan_day))
        daily_trend["max_system"].append(round(max(sys_day), 2) if sys_day else None)
        daily_trend["min_system"].append(round(min(sys_day), 2) if sys_day else None)

    return {
        "ok": True,
        "latest_date": latest_date,
        "prev_date": prev_date,
        "summary": {
            "system_avg": latest_sys_avg,
            "system_diff": diff_sys,
            "system_max": round(max(sys_vals), 2) if sys_vals else None,
            "system_min": round(min(sys_vals), 2) if sys_vals else None,
            "tokyo_avg": avg(latest_48["tokyo"]),
            "kansai_avg": avg(latest_48["kansai"]),
            "hokkaido_avg": avg(latest_48["hokkaido"]),
            "kyushu_avg": avg(latest_48["kyushu"]),
            "total_volume_mwh": total_vol_mwh,
        },
        "intraday_latest": latest_48,
        "intraday_prev": prev_48,
        "daily_trend": daily_trend,
    }


def main():
    payload = {
        "updated_at": datetime.now(JST).strftime("%Y/%m/%d %H:%M"),
        "jepx_spot": None,
        "errors": [],
    }

    try:
        payload["jepx_spot"] = fetch_jepx_spot(trend_days=30)
        print(f"JEPXスポット取得成功: 最新受渡日 {payload['jepx_spot']['latest_date']}")
    except Exception as e:
        print(f"JEPXスポット取得失敗: {e}")
        payload["errors"].append({"source": "JEPXスポット", "message": str(e)})

    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(f"完了: {DATA_FILE} を保存しました。")


if __name__ == "__main__":
    main()
