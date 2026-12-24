import csv
import io
import json
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

try:
    from curl_cffi import requests as curl_requests
except ImportError:
    curl_requests = None

JST = timezone(timedelta(hours=9))
DATA_FILE = os.path.join("docs", "data", "market.json")

AREA_KEYS = [
    "hokkaido", "tohoku", "tokyo", "chubu", "hokuriku",
    "kansai", "chugoku", "shikoku", "kyushu"
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,text/plain,text/csv,*/*",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}


def http_get_text(url, referer=None, timeout=30):
    headers = dict(HEADERS)
    if referer:
        headers["Referer"] = referer

    res = requests.get(url, headers=headers, timeout=timeout)
    if res.status_code == 403 and curl_requests is not None:
        c_headers = {"Accept-Language": HEADERS["Accept-Language"]}
        if referer:
            c_headers["Referer"] = referer
        res = curl_requests.get(url, impersonate="chrome", headers=c_headers, timeout=timeout)
    res.raise_for_status()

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
    minutes = (slot_num - 1) * 30
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def avg(nums):
    valid = [n for n in nums if n is not None]
    return round(sum(valid) / len(valid), 2) if valid else None


# ==========================================
# 1. JEPX スポット市場
# ==========================================
def get_jepx_latest_fy():
    try:
        txt = http_get_text(
            "https://www.jepx.jp/js/get_graph_year.php?dir=spot_summary",
            referer="https://www.jepx.jp/electricpower/market-data/spot/",
            timeout=15,
        )
        parts = [p.strip() for p in txt.split(",") if p.strip().isdigit()]
        if parts:
            return int(parts[0])
    except Exception as e:
        print(f"JEPX年度取得フォールバック: {e}")

    now = datetime.now(JST)
    return now.year - 1 if now.month < 4 else now.year


def parse_jepx_spot_csv(csv_text):
    by_date = defaultdict(dict)
    reader = csv.reader(io.StringIO(csv_text))
    next(reader, None)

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


def fetch_jepx_spot(trend_days=30):
    latest_fy = get_jepx_latest_fy()
    by_date = defaultdict(dict)
    referer = "https://www.jepx.jp/electricpower/market-data/spot/"

    for fy in (latest_fy, latest_fy - 1):
        url = f"https://www.jepx.jp/js/csv_read.php?dir=spot_summary&file=spot_summary_{fy}.csv"
        try:
            csv_text = http_get_text(url, referer=referer, timeout=30)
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
        keys = ["system"] + AREA_KEYS + ["volume"]
        res = {"date": d_key, "labels": [slot_to_label(s) for s in range(1, 49)]}
        for k in keys:
            res[k] = [slots_dict.get(s, {}).get(k) for s in range(1, 49)]
        return res

    latest_48 = extract_48(latest_date)
    prev_48 = extract_48(prev_date)

    sys_vals = [v for v in latest_48["system"] if v is not None]
    prev_sys_avg = avg(prev_48["system"]) if prev_48 else None
    latest_sys_avg = avg(sys_vals)
    diff_sys = round(latest_sys_avg - prev_sys_avg, 2) if (latest_sys_avg is not None and prev_sys_avg is not None) else None

    vol_vals = [v for v in latest_48["volume"] if v is not None]
    total_vol_mwh = round(sum(vol_vals) / 1000, 1) if vol_vals else None

    recent_dates = sorted_dates[-trend_days:]
    daily_trend = {
        "dates": [d[5:] for d in recent_dates],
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

    result = {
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
    return result, by_date


# ==========================================
# 2. インバランス料金単価
# ==========================================
def get_imbalance_csv_urls():
    base_url = "https://www.imbalanceprices-cs.jp/"
    urls = []
    try:
        html_text = http_get_text(base_url, referer=base_url, timeout=20)
        soup = BeautifulSoup(html_text, "html.parser")
        for sel in ("#priceThisMonth a", "#priceLastMonth a"):
            a = soup.select_one(sel)
            if a and a.get("href"):
                full = urljoin(base_url, a["href"].strip())
                if full not in urls:
                    urls.append(full)
    except Exception as e:
        print(f"[インバランス] トップページ解析失敗（日付フォールバック使用）: {e}")

    if not urls:
        now = datetime.now(JST)
        first_day = now.replace(day=1)
        prev_month = first_day - timedelta(days=1)
        for dt in (now, prev_month):
            urls.append(f"{base_url}public/price/{dt:%Y}/{dt:%m}/{dt:%Y%m}_imbalance-price_01.csv")

    return urls


def parse_imbalance_csv(csv_text):
    """D行をパースし、1つでも有効な価格数値がある日付だけ格納"""
    by_date = defaultdict(dict)
    reader = csv.reader(io.StringIO(csv_text))

    for row in reader:
        if not row or row[0].strip() != "D" or len(row) < 41:
            continue

        raw_date = row[1].strip()
        if not re.match(r"^\d{8}$", raw_date):
            continue
        date_key = f"{raw_date[:4]}/{raw_date[4:6]}/{raw_date[6:8]}"

        try:
            slot = int(row[2].strip())
        except ValueError:
            continue

        surplus = {}
        shortage = {}
        has_valid_value = False

        for idx, area in enumerate(AREA_KEYS):
            val_sur = to_float(row[5 + idx * 2])
            val_sho = to_float(row[23 + idx * 2])
            if val_sur is not None or val_sho is not None:
                has_valid_value = True
            surplus[area] = val_sur
            shortage[area] = val_sho

        if has_valid_value:
            by_date[date_key][slot] = {"surplus": surplus, "shortage": shortage}

    return by_date


def fetch_imbalance(jepx_by_date=None, trend_days=30):
    base_url = "https://www.imbalanceprices-cs.jp/"
    csv_urls = get_imbalance_csv_urls()
    by_date = defaultdict(dict)

    for csv_url in csv_urls:
        try:
            csv_text = http_get_text(csv_url, referer=base_url, timeout=30)
            parsed = parse_imbalance_csv(csv_text)
            for d, slots in parsed.items():
                by_date[d].update(slots)
        except Exception as e:
            print(f"[インバランス CSV] 取得失敗({csv_url}): {e}")

    if not by_date:
        raise RuntimeError("インバランス料金データを1件も取得できませんでした")

    sorted_dates = sorted(by_date.keys())
    latest_date = sorted_dates[-1]
    prev_date = sorted_dates[-2] if len(sorted_dates) >= 2 else None

    latest_slots = by_date[latest_date]
    prev_slots = by_date[prev_date] if prev_date else {}

    # 最新日の48コマ（全9エリア：余剰・不足）＋ 同日のJEPXスポット比較用データ
    surplus_48 = {}
    shortage_48 = {}
    jepx_same_day = {}
    summary_by_area = {}

    for area in AREA_KEYS:
        sur_list = [latest_slots.get(s, {}).get("surplus", {}).get(area) for s in range(1, 49)]
        sho_list = [latest_slots.get(s, {}).get("shortage", {}).get(area) for s in range(1, 49)]
        surplus_48[area] = sur_list
        shortage_48[area] = sho_list

        if jepx_by_date and latest_date in jepx_by_date:
            jepx_same_day[area] = [jepx_by_date[latest_date].get(s, {}).get(area) for s in range(1, 49)]
        else:
            jepx_same_day[area] = [None] * 48

        prev_sur = [prev_slots.get(s, {}).get("surplus", {}).get(area) for s in range(1, 49)]
        prev_sho = [prev_slots.get(s, {}).get("shortage", {}).get(area) for s in range(1, 49)]

        cur_sur_avg = avg(sur_list)
        cur_sho_avg = avg(sho_list)
        prev_sur_avg = avg(prev_sur)
        prev_sho_avg = avg(prev_sho)

        valid_sho = [v for v in sho_list if v is not None]
        valid_sur = [v for v in sur_list if v is not None]

        summary_by_area[area] = {
            "surplus_avg": cur_sur_avg,
            "surplus_diff": round(cur_sur_avg - prev_sur_avg, 2) if (cur_sur_avg is not None and prev_sur_avg is not None) else None,
            "shortage_avg": cur_sho_avg,
            "shortage_diff": round(cur_sho_avg - prev_sho_avg, 2) if (cur_sho_avg is not None and prev_sho_avg is not None) else None,
            "max": round(max(valid_sho + valid_sur), 2) if (valid_sho or valid_sur) else None,
            "min": round(min(valid_sho + valid_sur), 2) if (valid_sho or valid_sur) else None,
            "jepx_avg": avg(jepx_same_day[area]),
        }

    # 直近30日の日平均トレンド（全9エリア）
    recent_dates = sorted_dates[-trend_days:]
    trend_surplus = {area: [] for area in AREA_KEYS}
    trend_shortage = {area: [] for area in AREA_KEYS}

    for d in recent_dates:
        s_map = by_date[d]
        for area in AREA_KEYS:
            sur_vals = [s_map[s]["surplus"][area] for s in sorted(s_map) if s_map[s]["surplus"][area] is not None]
            sho_vals = [s_map[s]["shortage"][area] for s in sorted(s_map) if s_map[s]["shortage"][area] is not None]
            trend_surplus[area].append(avg(sur_vals))
            trend_shortage[area].append(avg(sho_vals))

    return {
        "ok": True,
        "latest_date": latest_date,
        "prev_date": prev_date,
        "summary_by_area": summary_by_area,
        "intraday_latest": {
            "date": latest_date,
            "labels": [slot_to_label(s) for s in range(1, 49)],
            "surplus": surplus_48,
            "shortage": shortage_48,
            "jepx_same_day": jepx_same_day,
        },
        "daily_trend": {
            "dates": [d[5:] for d in recent_dates],
            "full_dates": recent_dates,
            "surplus": trend_surplus,
            "shortage": trend_shortage,
        },
    }


def main():
    payload = {
        "updated_at": datetime.now(JST).strftime("%Y/%m/%d %H:%M"),
        "jepx_spot": None,
        "imbalance": None,
        "errors": [],
    }

    jepx_by_date = None
    try:
        jepx_res, jepx_by_date = fetch_jepx_spot(trend_days=30)
        payload["jepx_spot"] = jepx_res
        print(f"JEPXスポット取得成功: 最新受渡日 {jepx_res['latest_date']}")
    except Exception as e:
        print(f"JEPXスポット取得失敗: {e}")
        payload["errors"].append({"source": "JEPXスポット", "message": str(e)})

    try:
        imb_res = fetch_imbalance(jepx_by_date=jepx_by_date, trend_days=30)
        payload["imbalance"] = imb_res
        print(f"インバランス取得成功: 最新日 {imb_res['latest_date']}")
    except Exception as e:
        print(f"インバランス取得失敗: {e}")
        payload["errors"].append({"source": "インバランス料金", "message": str(e)})

    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(f"完了: {DATA_FILE} を保存しました。")


if __name__ == "__main__":
    main()
