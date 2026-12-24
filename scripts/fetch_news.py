import html
import json
import os
import random
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from time import mktime
from urllib.parse import urljoin

import feedparser
import requests
import yaml
from bs4 import BeautifulSoup

try:
    from curl_cffi import requests as curl_requests
except ImportError:
    curl_requests = None

JST = timezone(timedelta(hours=9))
DATA_FILE = os.path.join("docs", "data", "news.json")
DEFAULT_STALE_DAYS = 60

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}

TEPCO_COMPANY_MAP = {
    "東京電力ホールディングス株式会社": "HD",
    "東京電力パワーグリッド株式会社": "PG",
    "東京電力エナジーパートナー株式会社": "EP",
    "東京電力フュエル&パワー株式会社": "FP",
    "東京電力フュエル＆パワー株式会社": "FP",
    "東京電力リニューアブルパワー株式会社": "RP",
}


def http_get(url, timeout=20):
    """通常GETを行い、403時はcurl_cffiの複数プロファイル(日本語ヘッダー付)でリトライ"""
    time.sleep(random.uniform(0.6, 1.5))
    res = requests.get(url, headers=HEADERS, timeout=timeout)

    if res.status_code == 403 and curl_requests is not None:
        ja_headers = {"Accept-Language": "ja,en-US;q=0.9,en;q=0.8"}
        for profile in ("chrome", "safari15_5"):
            time.sleep(random.uniform(1.0, 2.0))
            res = curl_requests.get(url, impersonate=profile, headers=ja_headers, timeout=timeout)
            if res.status_code != 403:
                break

    res.raise_for_status()

    head_text = res.content[:2048].decode("utf-8", errors="ignore")
    if any(kw in head_text for kw in ("403 Forbidden", "Access Denied", "一時的にアクセス")):
        raise PermissionError("WAF/IP制限によりブロック画面が返却されました")
    return res


def clean_html_text(text):
    if not text:
        return ""
    unescaped = html.unescape(str(text))
    if "<" in unescaped and ">" in unescaped:
        return BeautifulSoup(unescaped, "html.parser").get_text(" ", strip=True)
    return unescaped.strip()


def load_existing_news():
    if not os.path.exists(DATA_FILE):
        return []
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f).get("items", [])
    except Exception as e:
        print(f"既存データ読込エラー: {e}")
        return []


def parse_date_strict(date_str):
    """日付文字列を JST の datetime に変換。解釈できない場合は None を返す"""
    if not date_str:
        return None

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
        return None


def parse_date_str(date_str):
    return parse_date_strict(date_str) or datetime.now(JST)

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


def build_status(name, items, err, check_stale=True, stale_days=DEFAULT_STALE_DAYS):
    """level: 'ok' | 'warning' | 'error' の3段階でステータスを生成"""
    if err:
        return {"name": name, "level": "error", "ok": False, "count": 0, "message": err}

    if len(items) == 0:
        return {"name": name, "level": "error", "ok": False, "count": 0, "message": "0件（フィード空・構造変更の可能性）"}

    latest_dt = max(parse_date_str(item["date"]) for item in items)
    latest_str = latest_dt.strftime("%Y-%m-%d")
    age_days = (datetime.now(JST) - latest_dt).days

    if check_stale and age_days >= stale_days:
        return {
            "name": name,
            "level": "warning",
            "ok": True,
            "count": len(items),
            "message": f"更新停滞（最新: {latest_str} / {age_days}日前）"
        }

    return {
        "name": name,
        "level": "ok",
        "ok": True,
        "count": len(items),
        "message": f"OK（最新: {latest_str}）"
    }


def fetch_rss_feed(source_name, url, limit=30):
    items = []
    try:
        res = http_get(url, timeout=20)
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


def fetch_generic_html(src):
    """sources.yaml の html_sources 設定からHTML一覧を取得する汎用関数"""
    name = src["name"]
    url = src["url"]
    limit = src.get("limit", 30)
    items = []
    try:
        res = http_get(url, timeout=20)
        soup = BeautifulSoup(res.content, "html.parser")

        rows = soup.select(src["row_selector"])
        if not rows:
            return [], f"行セレクタ({src['row_selector']})に一致する要素が見つかりません"

        seen_urls = set()
        sibling_tag = src.get("sibling_tag")

        for row in rows:
            date_el = row.select_one(src["date_selector"]) if src.get("date_selector") else row
            content_el = row.find_next_sibling(sibling_tag) if sibling_tag else row

            if not date_el or not content_el:
                continue

            # 日付が取れない行（「重要なお知らせ」等の固定行）をスキップ
            dt = parse_date_strict(date_el.get_text(strip=True))
            if dt is None:
                continue

            title_el = content_el.select_one(src["title_selector"])
            link_el = content_el.select_one(src["link_selector"])
            if not title_el or not link_el:
                continue

            raw_href = (link_el.get("href") or "").strip()
            if not raw_href or raw_href.startswith("javascript:"):
                continue

            full_url = urljoin(url, raw_href)

            if src.get("dedupe_by_date"):
                path_lower = urllib.parse.urlparse(full_url).path.lower()
                if not path_lower.endswith((".html", ".htm", ".pdf")):
                    sep = "-" if "#" in full_url else "#"
                    full_url = f"{full_url}{sep}{dt.strftime('%Y%m%d')}"

            if full_url in seen_urls:
                continue
            seen_urls.add(full_url)

            title = re.sub(r"\s+", " ", title_el.get_text()).strip()

            items.append({
                "source": name,
                "date": dt.isoformat(),
                "title": title,
                "url": full_url,
            })
            if len(items) >= limit:
                break

        return items, None
    except Exception as e:
        print(f"[{name}] HTML取得失敗: {e}")
        return [], str(e)


def chunk_list(lst, size):
    for i in range(0, len(lst), size):
        yield lst[i:i + size]


def fetch_google_news_grouped(keywords, group_size=5):
    all_items = []
    statuses = []
    for idx, group in enumerate(chunk_list(keywords, group_size), start=1):
        query = " OR ".join(f'"{k}"' for k in group)
        label = f"GNews({idx}: {', '.join(group[:2])}他)"
        url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=ja&gl=JP&ceid=JP:ja"

        items, err = fetch_rss_feed(label, url, limit=20)
        all_items.extend(items)
        statuses.append(build_status(label, items, err, stale_days=14))
        time.sleep(3)
    return all_items, statuses


def fetch_occto_json():
    items = []
    url = "https://www.occto.or.jp/_include/json/news-list.json"
    try:
        res = http_get(url, timeout=15)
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


def fetch_tepco(include_daily_report=False):
    """東京電力HD リリース・お知らせ一覧の取得"""
    url = "https://www.tepco.co.jp/press/"
    items = []
    try:
        res = http_get(url, timeout=20)
        soup = BeautifulSoup(res.content, "html.parser")

        wrappers = soup.select("#content-body .news-element-wrapper")
        if not wrappers:
            return [], "ニュースセクション(.news-element-wrapper)が見つかりません"

        seen_urls = set()
        for wrapper in wrappers:
            h2 = wrapper.select_one("h2")
            section_name = h2.get_text(strip=True) if h2 else ""

            if not include_daily_report and "定期更新" in section_name:
                continue

            for dt_tag in wrapper.select("dl dt"):
                dd_tag = dt_tag.find_next_sibling("dd")
                if not dd_tag:
                    continue
                a_tag = dd_tag.select_one("a[href]")
                if not a_tag:
                    continue

                raw_href = a_tag.get("href", "").strip()
                if not raw_href:
                    continue
                full_url = urljoin(url, raw_href)
                if full_url in seen_urls:
                    continue
                seen_urls.add(full_url)

                prefix_parts = []
                icon_p = a_tag.select_one("p.doc-add-icon")
                if icon_p:
                    comp_span = icon_p.select_one(".company-type01")
                    if comp_span:
                        comp_name = comp_span.get_text(strip=True)
                        prefix_parts.append(TEPCO_COMPANY_MAP.get(comp_name, comp_name))
                    label_span = icon_p.select_one(".icon-type01")
                    if label_span:
                        prefix_parts.append(label_span.get_text(strip=True))
                    icon_p.decompose()
                elif "一斉メール" in section_name:
                    prefix_parts.append("一斉メール")

                body_title = re.sub(r"\s+", " ", a_tag.get_text(" ", strip=True)).strip()
                title = f"[{'・'.join(prefix_parts)}] {body_title}" if prefix_parts else body_title

                dt = parse_date_str(dt_tag.get_text(strip=True))
                items.append({
                    "source": "東京電力",
                    "date": dt.isoformat(),
                    "title": title,
                    "url": full_url,
                })

        return items, None
    except Exception as e:
        print(f"[東京電力] 取得失敗: {e}")
        return [], str(e)


def fetch_enecho():
    """資源エネルギー庁 お知らせ（新着情報・ニュースリリース・イベント）の取得"""
    url = "https://www.enecho.meti.go.jp/notice/index.html"
    items = []
    try:
        res = http_get(url, timeout=20)
        soup = BeautifulSoup(res.content, "html.parser")

        dls = soup.select("#main dl.dlist")
        if not dls:
            return [], "お知らせリスト(dl.dlist)が見つかりません"

        seen_keys = set()
        for dl in dls:
            # このdlが属するセクション名（新着情報 / ニュースリリース / イベント）を取得
            inner = dl.find_parent("div", class_="inner")
            h2 = inner.select_one("h2") if inner else None
            section = h2.get_text(strip=True) if h2 else ""

            current_dt = datetime.now(JST)
            # dt と dd を出現順に走査し、1つのdtに複数のddが続く構造に対応
            for el in dl.find_all(["dt", "dd"]):
                if el.name == "dt":
                    current_dt = parse_date_str(el.get_text(strip=True))
                elif el.name == "dd":
                    a_tag = el.select_one("a[href]")
                    if not a_tag:
                        continue
                    raw_href = a_tag.get("href", "").strip()
                    if not raw_href:
                        continue

                    full_url = urljoin(url, raw_href)

                    # 「公募結果を更新しました」等、同一URLの別日更新を区別するため #YYYYMMDD を付与
                    if raw_href.endswith("/") and "#" not in full_url:
                        full_url = f"{full_url}#{current_dt.strftime('%Y%m%d')}"

                    if full_url in seen_keys:
                        continue
                    seen_keys.add(full_url)

                    # <span class="tag3/tag4"> やトピック画像のラベルを抽出
                    tag_el = el.select_one("span[class^='tag']")
                    topic_img = el.select_one("img.topic_icn")
                    if tag_el:
                        label = tag_el.get_text(strip=True)
                    elif topic_img and topic_img.get("alt"):
                        label = topic_img["alt"].strip()
                    elif section == "ニュースリリース":
                        label = "リリース"
                    else:
                        label = ""

                    body_title = re.sub(r"\s+", " ", a_tag.get_text()).strip()
                    title = f"[{label}] {body_title}" if label else body_title

                    items.append({
                        "source": "エネ庁",
                        "date": current_dt.isoformat(),
                        "title": title,
                        "url": full_url,
                    })

        return items, None
    except Exception as e:
        print(f"[エネ庁] 取得失敗: {e}")
        return [], str(e)


def fetch_egc(limit=30):
    """電力・ガス取引監視等委員会 ニュースリリースの取得"""
    url = "https://www.egc.meti.go.jp/info/public/index.html"
    items = []
    try:
        res = http_get(url, timeout=20)
        soup = BeautifulSoup(res.content, "html.parser")

        lis = soup.select("#release ul.lnkLst li")
        if not lis:
            return [], "ニュースリスト(#release ul.lnkLst li)が見つかりません"

        seen_urls = set()
        for li in lis:
            a_tag = li.select_one("a[href]")
            if not a_tag:
                continue

            raw_href = a_tag.get("href", "").strip()
            if not raw_href:
                continue
            full_url = urljoin(url, raw_href)
            if full_url in seen_urls:
                continue
            seen_urls.add(full_url)

            title = re.sub(r"\s+", " ", a_tag.get_text()).strip()

            # タイトル内の日付と混同しないよう、li末尾の日付表記（最後に出現する年月日）を優先取得
            li_text = li.get_text(" ", strip=True)
            date_matches = re.findall(r"\d{4}年\d{1,2}月\d{1,2}日", li_text)
            if not date_matches:
                continue
            dt = parse_date_str(date_matches[-1])

            items.append({
                "source": "監視等委",
                "date": dt.isoformat(),
                "title": title,
                "url": full_url,
            })
            if len(items) >= limit:
                break

        return items, None
    except Exception as e:
        print(f"[監視等委] 取得失敗: {e}")
        return [], str(e)
        
def fetch_fepc():
    """電気事業連合会（プレスリリース・会長会見・お知らせ）のJSON取得"""
    base_url = "https://www.fepc.or.jp"
    json_urls = [
        "https://www.fepc.or.jp/pr/news/oshirase/index.json",
        "https://www.fepc.or.jp/pr/news/sonota/index.json",
    ]
    items = []
    seen_urls = set()

    try:
        for json_url in json_urls:
            res = http_get(json_url, timeout=20)
            entries = json.loads(res.content.decode("utf-8-sig"))

            for entry in entries[:30]:
                if not isinstance(entry, dict):
                    continue

                raw_link = (entry.get("href") or "").strip()
                raw_title = (entry.get("title") or "").strip()
                raw_date = (entry.get("date") or "").strip()
                category = (entry.get("category") or "").strip()
                item_id = (entry.get("id") or "").strip()

                if not raw_link or not raw_title:
                    continue

                full_url = urljoin(base_url, raw_link)

                # Enelogトップページ(/enelog/)等の使い回しURL対策：idをフラグメントに付与
                path_lower = urllib.parse.urlparse(full_url).path.lower()
                if item_id and not path_lower.endswith((".html", ".htm", ".pdf")) and "#" not in full_url:
                    full_url = f"{full_url}#{item_id}"

                if full_url in seen_urls:
                    continue
                seen_urls.add(full_url)

                dt = parse_date_str(raw_date)
                clean_title = clean_html_text(raw_title)
                title = f"[{category}] {clean_title}" if category else clean_title

                items.append({
                    "source": "電事連",
                    "date": dt.isoformat(),
                    "title": title,
                    "url": full_url,
                })

        items.sort(key=lambda x: x["date"], reverse=True)
        return items, None
    except Exception as e:
        print(f"[電事連] 取得失敗: {e}")
        return [], str(e)
        
SAIBU_AREA_MAP = [
    ('"hd"', "HD"),
    ('"fukukita"', "西部ガス"),
    ('"kumamoto"', "熊本"),
    ('"nagasaki"', "長崎"),
    ('"sasebo"', "佐世保"),
]


def fetch_saibugas(limit=30):
    """西部ガスホールディングス プレスリリースXMLの取得"""
    base_url = "https://hd.saibugas.co.jp"
    xml_url = "https://hd.saibugas.co.jp/resource/include/pressrelease.xml"
    items = []
    try:
        res = http_get(xml_url, timeout=20)
        # Shift-JIS(cp932) / UTF-8 を自動判別してデコード
        enc = res.apparent_encoding or "utf-8"
        if enc.lower() in ("shift_jis", "shift-jis", "sjis", "windows-31j"):
            enc = "cp932"
        xml_text = res.content.decode(enc, errors="replace")

        soup = BeautifulSoup(xml_text, "html.parser")
        releases = soup.find_all("release")
        if not releases:
            return [], "記事要素(<release>)が見つかりません"

        seen_urls = set()
        for rel in releases:
            url_tag = rel.find("url")
            title_tag = rel.find("title")
            date_tag = rel.find("date")
            area_tag = rel.find("area")

            raw_link = url_tag.get_text(strip=True) if url_tag else ""
            raw_title = title_tag.get_text(strip=True) if title_tag else ""
            raw_date = date_tag.get_text(strip=True) if date_tag else ""
            area_text = area_tag.get_text(strip=True) if area_tag else ""

            if not raw_link or not raw_title:
                continue

            dt = parse_date_strict(raw_date)
            if dt is None:
                continue

            full_url = urljoin(base_url, raw_link)
            if full_url in seen_urls:
                continue
            seen_urls.add(full_url)

            # 対象会社ラベルを付与（例: [HD・西部ガス]）
            labels = [label for key, label in SAIBU_AREA_MAP if key in area_text]
            clean_title = clean_html_text(raw_title)
            title = f"[{'・'.join(labels)}] {clean_title}" if labels else clean_title

            items.append({
                "source": "西部ガス",
                "date": dt.isoformat(),
                "title": title,
                "url": full_url,
            })

        # XML内の並び順に依存しないよう、日付降順ソートして上位limit件を返す
        items.sort(key=lambda x: x["date"], reverse=True)
        return items[:limit], None
    except Exception as e:
        print(f"[西部ガス] 取得失敗: {e}")
        return [], str(e)

def fetch_gnews_from_gas():
    """GAS Webアプリ経由でGoogleニュースJSONを取得する"""
    gas_url = os.environ.get("GNEWS_GAS_URL", "").strip()
    if not gas_url:
        return [], []

    try:
        res = http_get(gas_url, timeout=30)
        data = res.json()
        raw_items = data.get("items", [])

        items = []
        for entry in raw_items:
            url = (entry.get("url") or "").strip()
            title = clean_html_text(entry.get("title", ""))
            source = (entry.get("source") or "GNews").strip()
            dt = parse_date_str(entry.get("date", ""))
            if not url or not title:
                continue
            items.append({
                "source": source,
                "date": dt.isoformat(),
                "title": title,
                "url": url,
            })

        # GAS側の実行結果ステータスを監視パネル用に統合
        gas_statuses = []
        for s in data.get("statuses", []):
            if s.get("ok"):
                gas_statuses.append({
                    "name": s["name"],
                    "level": "ok",
                    "ok": True,
                    "count": s.get("count", 0),
                    "message": "OK (via GAS)"
                })
            else:
                gas_statuses.append({
                    "name": s["name"],
                    "level": "error",
                    "ok": False,
                    "count": 0,
                    "message": s.get("message", "GAS取得エラー")
                })

        if not gas_statuses:
            gas_statuses.append(build_status("GNews(GAS連携)", items, None))

        return items, gas_statuses
    except Exception as e:
        print(f"[GNews(GAS)] 取得失敗: {e}")
        return [], [build_status("GNews(GAS連携)", [], str(e))]

def main():
    with open("sources.yaml", "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    fetched = []
    statuses = []

    # 1. Google ニュース検索
    keywords = config.get("keywords") or []
    if keywords:
        g_items, g_statuses = fetch_google_news_grouped(keywords, group_size=5)
        fetched.extend(g_items)
        statuses.extend(g_statuses)

    # 2. RSS サイト一括取得
    for src in (config.get("rss_sources") or []):
        items, err = fetch_rss_feed(src["name"], src["url"])
        fetched.extend(items)
        statuses.append(
            build_status(
                name=src["name"],
                items=items,
                err=err,
                check_stale=src.get("check_stale", True),
                stale_days=src.get("stale_days", DEFAULT_STALE_DAYS),
            )
        )

    # 3. 汎用 HTML スクレイピングサイト一括取得
    for src in (config.get("html_sources") or []):
        items, err = fetch_generic_html(src)
        fetched.extend(items)
        statuses.append(
            build_status(
                name=src["name"],
                items=items,
                err=err,
                check_stale=src.get("check_stale", True),
                stale_days=src.get("stale_days", DEFAULT_STALE_DAYS),
            )
        )

    # 4. 個別 JSON / 特殊構造サイト
    custom_fetchers = [
        ("エネ庁", fetch_enecho, DEFAULT_STALE_DAYS),
        ("監視等委", fetch_egc, DEFAULT_STALE_DAYS),
        ("広域機関", fetch_occto_json, DEFAULT_STALE_DAYS),
        ("電事連", fetch_fepc, DEFAULT_STALE_DAYS),
        ("東京電力", fetch_tepco, DEFAULT_STALE_DAYS),
        ("西部ガス", fetch_saibugas, DEFAULT_STALE_DAYS),
    ]
    for name, func, stale_days in custom_fetchers:
        items, err = func()
        fetched.extend(items)
        statuses.append(build_status(name, items, err, stale_days=stale_days))

    # Googleニュース（GAS連携）
    g_gas_items, g_gas_statuses = fetch_gnews_from_gas()
    fetched.extend(g_gas_items)
    statuses.extend(g_gas_statuses)
    
    # 5. マージ＆直近31日保持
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
