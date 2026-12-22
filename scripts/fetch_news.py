import json
import os
import re
import urllib.parse
from datetime import datetime, timedelta, timezone
from time import mktime

import feedparser
import requests
import yaml
from bs4 import BeautifulSoup

JST = timezone(timedelta(hours=9))
DATA_FILE = os.path.join("docs", "data", "news.json")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}


def load_existing_news():
    """既存の news.json を読み込み、過去データを保持する"""
    if not os.path.exists(DATA_FILE):
        return []
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            payload = json.load(f)
            return payload.get("items", [])
    except Exception as e:
        print(f"既存データ読込エラー: {e}")
        return []


def parse_date_str(date_str):
    """日本語日付や各種日付文字列を JST の datetime に正規化"""
    if not date_str:
        return datetime.now(JST)

    # 例: 2026年12月21日 / 2026.12.21 / 2026/12/21
    m = re.search(r"(\d{4})[年./-](\d{1,2})[月./-](\d{1,2})", date_str)
    if m:
        y, mo, d = map(int, m.groups())
        return datetime(y, mo, d, 0, 0, tzinfo=JST)

    try:
        return datetime.fromisoformat(date_str.replace("Z", "+00:00")).astimezone(JST)
    except Exception:
        return datetime.now(JST)


def fetch_rss_feed(source_name, url, limit=30):
    """RSS 2.0 / RSS 1.0 / Atom 共通取得関数"""
    items = []
    try:
        res = requests.get(url, headers=HEADERS, timeout=15)
        res.raise_for_status()
        feed = feedparser.parse(res.content)

        for entry in feed.entries[:limit]:
            # 日付のパース
            if hasattr(entry, "published_parsed") and entry.published_parsed:
                dt = datetime.fromtimestamp(mktime(entry.published_parsed), tz=timezone.utc).astimezone(JST)
            elif hasattr(entry, "updated_parsed") and entry.updated_parsed:
                dt = datetime.fromtimestamp(mktime(entry.updated_parsed), tz=timezone.utc).astimezone(JST)
            else:
                dt = parse_date_str(entry.get("published", "") or entry.get("updated", ""))

            items.append({
                "source": source_name,
                "date": dt.isoformat(),
                "title": entry.get("title", "").strip(),
                "url": entry.get("link", "").strip(),
            })
    except Exception as e:
        print(f"[{source_name}] RSS取得失敗: {e}")
    return items


def fetch_google_news(keyword):
    """Googleニュース検索（RSS共通関数を再利用）"""
    encoded = urllib.parse.quote(keyword)
    url = f"https://news.google.com/rss/search?q={encoded}&hl=ja&gl=JP&ceid=JP:ja"
    return fetch_rss_feed(f"GNews:{keyword}", url, limit=10)


def fetch_occto_json():
    """広域機関（JSON取得の例）"""
    items = []
    url = "https://www.occto.or.jp/_include/json/news-list.json"
    try:
        res = requests.get(url, headers=HEADERS, timeout=15)
        res.raise_for_status()
        data = res.json()
        for entry in data[:30]:
            link = entry.get("url", "")
            full_url = link if link.startswith("http") else "https://www.occto.or.jp" + link
            dt = parse_date_str(entry.get("published_date", ""))
            items.append({
                "source": "広域機関",
                "date": dt.isoformat(),
                "title": entry.get("title", "").strip(),
                "url": full_url,
            })
    except Exception as e:
        print(f"[広域機関] 取得失敗: {e}")
    return items


# ▼ 今後、HTMLスクレイピングが必要な電力・ガス各社はこのような関数で追加していく
def fetch_html_example(source_name, url, selector):
    """HTMLスクレイピングの汎用雛形（サイト構造に合わせて個別関数にしてもOK）"""
    items = []
    try:
        res = requests.get(url, headers=HEADERS, timeout=15)
        res.encoding = res.apparent_encoding
        soup = BeautifulSoup(res.text, "html.parser")
        for el in soup.select(selector):
            # ここに各サイトに合わせた日付・タイトル・リンク抽出処理を書く
            pass
    except Exception as e:
        print(f"[{source_name}] 取得失敗: {e}")
    return items


def main():
    with open("sources.yaml", "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    fetched = []

    # 1. Google ニュース
    for kw in config.get("keywords", []):
        fetched.extend(fetch_google_news(kw))

    # 2. RSS サイト一括取得
    for src in config.get("rss_sources", []):
        fetched.extend(fetch_rss_feed(src["name"], src["url"]))

    # 3. 個別JSON / スクレイピングサイト
    fetched.extend(fetch_occto_json())

    # 4. 既存データとマージし、重複排除＆直近31日以内のみ残す
    threshold = datetime.now(JST) - timedelta(days=31)
    existing = load_existing_news()

    by_url = {}
    for item in existing + fetched:
        url = item.get("url")
        if not url:
            continue
        dt = parse_date_str(item.get("date"))
        if dt < threshold:
            continue
        if url not in by_url:
            item["date"] = dt.isoformat()
            by_url[url] = item

    # 日付降順でソート
    merged = sorted(by_url.values(), key=lambda x: x["date"], reverse=True)

    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    payload = {
        "updated_at": datetime.now(JST).strftime("%Y/%m/%d %H:%M"),
        "items": merged
    }
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(f"完了: 合計 {len(merged)} 件を保存しました。")


if __name__ == "__main__":
    main()
