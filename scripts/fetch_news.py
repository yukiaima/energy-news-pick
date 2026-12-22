import html
import json
import os
import re
import time
import urllib.parse
from curl_cffi import requests as curl_requests  # 先頭のimportに追加
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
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


def clean_html_text(text):
    """タイトルなどに混入したHTMLタグや文字実体参照を除去してプレーンテキストにする"""
    if not text:
        return ""
    unescaped = html.unescape(str(text))
    if "<" in unescaped and ">" in unescaped:
        return BeautifulSoup(unescaped, "html.parser").get_text(" ", strip=True)
    return unescaped.strip()


def load_existing_news():
    """既存の news.json から記事リストを読み込む"""
    if not os.path.exists(DATA_FILE):
        return []
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f).get("items", [])
    except Exception as e:
        print(f"既存データ読込エラー: {e}")
        return []


def parse_date_str(date_str):
    """日本語日付・ISO8601・RFC2822形式などを JST の datetime に正規化"""
    if not date_str:
        return datetime.now(JST)

    m = re.search(r"(\d{4})[年./-](\d{1,2})[月./-](\d{1,2})", date_str)
    if m:
        y, mo, d = map(int, m.groups())
        return datetime(y, mo, d, 0, 0, tzinfo=JST)

    try:
        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        return dt.astimezone(JST)
    except Exception:
        pass

    try:
        dt = parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        return dt.astimezone(JST)
    except Exception:
        return datetime.now(JST)

def fetch_rss_feed(source_name, url, limit=30):
    """RSS 2.0 / RSS 1.0(RDF) / Atom 共通取得関数。(items, error_message) を返す"""
    items = []
    try:
        res = requests.get(url, headers=HEADERS, timeout=20)
        # 403だった場合のみ、Chromeの通信指紋を模倣してリトライ
        if res.status_code == 403:
            res = curl_requests.get(url, impersonate="chrome", timeout=20)
        res.raise_for_status()
        feed = feedparser.parse(res.content)

        if getattr(feed, "bozo", False) and not feed.entries:
            return [], f"XMLパースエラー: {feed.bozo_exception}"

        for entry in feed.entries[:limit]:
            if hasattr(entry, "published_parsed") and entry.published_parsed:
                dt = datetime.fromtimestamp(mktime(entry.published_parsed), tz=timezone.utc).astimezone(JST)
            elif hasattr(entry, "updated_parsed") and entry.updated_parsed:
                dt = datetime.fromtimestamp(mktime(entry.updated_parsed), tz=timezone.utc).astimezone(JST)
            else:
                dt = parse_date_str(entry.get("published", "") or entry.get("updated", ""))

            raw_title = entry.get("title", "")
            title = clean_html_text(raw_title)

            # linkが空で、title内の<a>タグにhrefがある場合へのフォールバック
            link = entry.get("link", "").strip()
            if not link and "<a" in html.unescape(raw_title):
                a_tag = BeautifulSoup(html.unescape(raw_title), "html.parser").find("a")
                if a_tag and a_tag.get("href"):
                    link = a_tag["href"].strip()

            items.append({
                "source": source_name,
                "date": dt.isoformat(),
                "title": title,
                "url": link,
            })
        return items, None
    except Exception as e:
        print(f"[{source_name}] RSS取得失敗: {e}")
        return [], str(e)


def chunk_list(lst, size):
    for i in range(0, len(lst), size):
        yield lst[i:i + size]


def fetch_google_news_grouped(keywords, group_size=5):
    """キーワードを OR で束ねてリクエスト回数を削減し、レート制限を回避する"""
    all_items = []
    statuses = []
    for idx, group in enumerate(chunk_list(keywords, group_size), start=1):
        query = " OR ".join(f'"{k}"' for k in group)
        label = f"GNews({idx}: {', '.join(group[:2])}他)"
        url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=ja&gl=JP&ceid=JP:ja"

        items, err = fetch_rss_feed(label, url, limit=20)
        all_items.extend(items)
        statuses.append({
            "name": label,
            "ok": err is None and len(items) > 0,
            "count": len(items),
            "message": err if err else ("0件" if len(items) == 0 else "OK")
        })
        time.sleep(3)
    return all_items, statuses


def fetch_occto_json():
    """電力広域的運営推進機関（JSON取得）"""
    items = []
    url = "https://www.occto.or.jp/_include/json/news-list.json"
    try:
        res = requests.get(url, headers=HEADERS, timeout=15)
        res.raise_for_status()
        for entry in res.json()[:30]:
            link = entry.get("url", "")
            full_url = link if link.startswith("http") else "https://www.occto.or.jp" + link
            dt = parse_date_str(entry.get("published_date", ""))
            items.append({
                "source": "広域機関",
                "date": dt.isoformat(),
                "title": clean_html_text(entry.get("title", "")),
                "url": full_url,
            })
        return items, None
    except Exception as e:
        print(f"[広域機関] 取得失敗: {e}")
        return [], str(e)


def main():
    with open("sources.yaml", "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    fetched = []
    statuses = []

    # 1. Google ニュース検索（keywordsが空リストならスキップ）
    keywords = config.get("keywords") or []
    if keywords:
        g_items, g_statuses = fetch_google_news_grouped(keywords, group_size=5)
        fetched.extend(g_items)
        statuses.extend(g_statuses)

    # 2. RSS サイト一括取得
    for src in (config.get("rss_sources") or []):
        items, err = fetch_rss_feed(src["name"], src["url"])
        fetched.extend(items)
        statuses.append({
            "name": src["name"],
            "ok": err is None and len(items) > 0,
            "count": len(items),
            "message": err if err else ("0件（フィード空）" if len(items) == 0 else "OK")
        })

    # 3. 個別 JSON / HTMLスクレイピングサイト
    custom_fetchers = [
        ("広域機関", fetch_occto_json),
    ]
    for name, func in custom_fetchers:
        items, err = func()
        fetched.extend(items)
        statuses.append({
            "name": name,
            "ok": err is None and len(items) > 0,
            "count": len(items),
            "message": err if err else ("0件（HTML構造変更の可能性）" if len(items) == 0 else "OK")
        })

    # 4. 既存データとマージし、重複排除＆直近31日以内のみ保持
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
            item["title"] = clean_html_text(item.get("title", ""))
            by_url[url] = item

    merged = sorted(by_url.values(), key=lambda x: x["date"], reverse=True)

    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    payload = {
        "updated_at": datetime.now(JST).strftime("%Y/%m/%d %H:%M"),
        "source_statuses": statuses,
        "items": merged
    }
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(f"完了: 合計 {len(merged)} 件を保存しました。")


if __name__ == "__main__":
    main()
