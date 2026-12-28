import time
from datetime import datetime, timezone
from urllib.parse import urljoin
import re
import os
import sys

import cloudscraper
from bs4 import BeautifulSoup
from discord_webhook import DiscordWebhook, DiscordEmbed

DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL")
IS_TEST_MODE = os.environ.get("TEST_MODE", "false").lower() == "true" or "--test" in sys.argv
TEST_URL = os.environ.get("TEST_URL", "").strip()

URL_FREESTEAM = "https://freesteam.games/category/free-games"
HISTORY_FILE = "posted_links.txt"

MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 5

# 同一款遊戲推播後，這麼多天內不會再推（不論來源）；超過就當作新的限免重新推播
REPOST_WINDOW_DAYS = 14
# 「遊戲身分」紀錄保留天數（要比上面的天數長）
SEEN_KEEP_DAYS = 60

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate",
    "Referer": "https://freesteam.games/",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "sec-ch-ua": '"Chromium";v="125", "Not.A/Brand";v="24", "Google Chrome";v="125"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

# 🛡️ 用 cloudscraper 取代 requests：能自動處理 Cloudflare 類型的防機器人挑戰頁面
SCRAPER = cloudscraper.create_scraper(
    browser={"browser": "chrome", "platform": "windows", "desktop": True}
)

BAD_HREF_KEYWORDS = ["galaxy", "login", "support", "privacy", "download", "/u/", "account", "cart", "order", "checkout"]
GENERIC_TEXT_KEYWORDS = ["點擊", "這裡", "商店頁面"]

# 文章內若出現「須使用美國VPN」之類的字樣，代表該 Epic 遊戲台灣區領不到，不要推播
US_VPN_PATTERN = re.compile(r"(美國|美區|美服|US)\s*VPN", re.IGNORECASE)

# 資料來源 API
EPIC_API_URL = (
    "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
    "?locale=zh-Hant&country=TW&allowCountries=TW"
)
GAMERPOWER_API_URL = "https://www.gamerpower.com/api/giveaways"
API_HEADERS = {
    "User-Agent": HEADERS["User-Agent"],
    "Accept": "application/json",
}


# ------------------------------------------------------------------
# 歷史紀錄
# ------------------------------------------------------------------

def load_history():
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            return set(line.strip() for line in f if line.strip())
    return set()


def save_history(history_set):
    cutoff = time.time() - SEEN_KEEP_DAYS * 86400
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        for entry in sorted(history_set):
            # 太舊的「遊戲身分」紀錄已經沒有用處，存檔時順便清掉，避免檔案越來越大
            if entry.startswith("seen:") and (parse_seen_time(entry) or cutoff) < cutoff:
                continue
            f.write(f"{entry}\n")


# ------------------------------------------------------------------
# 跨來源重複判斷：用「遊戲身分」+ 時間視窗
# 不管這款遊戲是從哪個來源推播的，REPOST_WINDOW_DAYS 天內都不會再推第二次；
# 超過這個天數再次限免，就視為新的活動重新推播。
# ------------------------------------------------------------------

def canonical_game_id(platform, link):
    """從商店網址取出遊戲身分（Steam App ID / Epic slug / GOG slug）。取不到回傳 None。"""
    link = link.split('?')[0].rstrip('/')
    if platform == "Steam":
        m = re.search(r"/app/(\d+)", link)
        return f"steam:{m.group(1)}" if m else None
    if platform == "Epic Games":
        m = re.search(r"/p/([^/]+)$", link)
        return f"epic:{m.group(1)}" if m else None
    if platform == "GOG":
        m = re.search(r"/game/([^/]+)$", link)
        return f"gog:{m.group(1)}" if m else None
    return None


def parse_seen_time(entry):
    try:
        return float(entry.rsplit("@", 1)[1])
    except (IndexError, ValueError):
        return None


def recently_posted(history, game_id):
    prefix = f"seen:{game_id}@"
    now = time.time()
    for entry in history:
        if entry.startswith(prefix):
            ts = parse_seen_time(entry)
            if ts is not None and now - ts < REPOST_WINDOW_DAYS * 86400:
                return True
    return False


def mark_posted(history, game_id):
    history.add(f"seen:{game_id}@{int(time.time())}")


# ------------------------------------------------------------------
# 共用的請求函式：帶重試機制 + 偵錯輸出
# ------------------------------------------------------------------

def fetch_url(url, timeout=15, label=""):
    """
    統一的網頁請求函式。
    - 使用 cloudscraper 繞過基本的防機器人偵測
    - 失敗時自動重試（最多 MAX_RETRIES 次）
    - 印出狀態碼，方便未來排查「被擋下但沒有報錯」的狀況
    """
    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            res = SCRAPER.get(url, headers=HEADERS, timeout=timeout)
            print(f"   🌐 [{label}] 請求 {url} → 狀態碼 {res.status_code}（第 {attempt} 次嘗試）")
            if res.status_code == 200:
                return res
            last_error = f"狀態碼異常: {res.status_code}"
        except Exception as e:
            last_error = str(e)
            print(f"   ⚠️ [{label}] 第 {attempt} 次請求失敗: {e}")

        if attempt < MAX_RETRIES:
            time.sleep(RETRY_DELAY_SECONDS)

    print(f"   ❌ [{label}] 重試 {MAX_RETRIES} 次後仍失敗，最後錯誤: {last_error}")
    return None


# ------------------------------------------------------------------
# Steam 官方 API：一次呼叫同時拿「遊戲名稱」+「封面圖」，並用 cache 避免重複請求
# ------------------------------------------------------------------

def fetch_steam_app_details(app_id, cache):
    """
    透過 Steam 官方 appdetails API 取得遊戲名稱與封面圖。
    同一個 app_id 在同一篇文章處理過程中只會呼叫一次 API（用 cache 記住結果）。
    """
    if app_id in cache:
        return cache[app_id]

    result = None
    try:
        url = f"https://store.steampowered.com/api/appdetails?appids={app_id}&l=tchinese"
        res = SCRAPER.get(url, headers=HEADERS, timeout=8)
        if res.status_code == 200:
            data = res.json()
            app_data = data.get(str(app_id), {})
            if app_data.get("success"):
                d = app_data.get("data", {})
                name = (d.get("name") or "").strip()
                result = {
                    "name": name or None,
                    "header_image": d.get("header_image"),
                    "type": d.get("type"),
                }
    except Exception as e:
        print(f"   ⚠️ 從 Steam API 抓取 App ID {app_id} 資料失敗: {e}")

    cache[app_id] = result
    return result


def check_image_exists(img_url):
    try:
        response = SCRAPER.head(img_url, headers=HEADERS, timeout=5)
        return response.status_code == 200
    except Exception as e:
        print(f"   ⚠️ 檢查圖片是否存在失敗 ({img_url}): {e}")
        return False


def get_valid_steam_image(app_id, cache):
    """
    優先使用 Steam 官方 API 回傳的 header_image（最準確、不會被擋）。
    抓不到才退回 Akamai 的固定網址規則當備援。
    """
    details = fetch_steam_app_details(app_id, cache)
    if details and details.get("header_image"):
        return details["header_image"]

    fallback_urls = [
        f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{app_id}/header.jpg",
        f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{app_id}/library_600x900.jpg",
    ]
    for img_url in fallback_urls:
        if check_image_exists(img_url):
            return img_url

    return None


def resolve_app_id_name(app_id, cache):
    """純數字 App ID 的名稱解析：呼叫 Steam API，抓不到則用預設文字。"""
    print(f"   🔍 正在向 Steam API 查詢 App ID [{app_id}] 的真實遊戲名稱...")
    details = fetch_steam_app_details(app_id, cache)
    if details and details.get("name"):
        return details["name"]
    return f"Steam 限免遊戲 ({app_id})"


# ------------------------------------------------------------------
# 從文章頁面解析商店連結
# ------------------------------------------------------------------

def determine_game_name(raw_text, href, platform, cache):
    """依序嘗試：連結文字本身 → 連結文字是純數字 ID → 網址 slug → 網址 slug 是純數字 ID → 預設文字"""
    clean_name = " ".join(raw_text.split())

    is_placeholder = (
        not clean_name
        or len(clean_name) <= 1
        or clean_name.isdigit()
        or "http" in clean_name
        or any(kw in clean_name for kw in GENERIC_TEXT_KEYWORDS)
    )
    if not is_placeholder:
        return clean_name

    # 連結文字本身就是純數字 App ID
    if clean_name.isdigit() and platform == "Steam":
        return resolve_app_id_name(clean_name, cache)

    # 退而求其次：用網址最後一段當名稱
    try:
        slug = href.rstrip('/').split('/')[-1]
    except Exception as e:
        print(f"   ⚠️ 無法從網址取得 slug ({href}): {e}")
        return f"{platform} 遊戲"

    # 網址 slug 也是純數字（網址只到 /app/1234567，沒有名稱後綴）
    if slug.isdigit() and platform == "Steam":
        return resolve_app_id_name(slug, cache)

    return slug.replace('-', ' ').replace('_', ' ').title()


def classify_store_url(url):
    """依網址判斷商店平台，不是遊戲商店網址則回傳 None。"""
    lower = url.lower()
    if "store.steampowered.com/app/" in lower:
        return "Steam"
    if "epicgames.com" in lower and "/p/" in lower:
        return "Epic Games"
    if "gog.com" in lower and "/game/" in lower:
        return "GOG"
    return None


def resolve_redirect_link(open_url, max_hops=5):
    """
    追蹤站內轉址（freesteam.games/open/xxxx）到真正的商店網址。
    只讀取 Location 標頭、不載入商店頁面本身，避免被商店的防機器人擋下。
    失敗時回傳 None。
    """
    current = open_url
    try:
        for _ in range(max_hops):
            res = SCRAPER.get(current, headers=HEADERS, timeout=10, allow_redirects=False)
            location = res.headers.get("Location")
            if not location:
                break
            current = urljoin(current, location)
            if classify_store_url(current):
                return current.split('?')[0].rstrip('/')
    except Exception as e:
        print(f"   ⚠️ 追蹤轉址失敗 ({open_url}): {e}")
    return None


def extract_all_store_links_and_pure_images(page_url):
    found_stores = []
    widget_steam_urls = []
    all_game_urls_in_article = set()
    freesteam_main_image = None
    steam_app_cache = {}

    time.sleep(0.5)
    res = fetch_url(page_url, timeout=10, label="文章頁面")
    if res is None:
        return [], [], None, steam_app_cache

    try:
        inner_soup = BeautifulSoup(res.text, 'html.parser')

        og_img = inner_soup.select_one('meta[property="og:image"]')
        if og_img and og_img.get('content'):
            freesteam_main_image = og_img['content'].split('?')[0].strip()

        content_area = inner_soup.select_one('.entry-content') or inner_soup

        # 從 iframe（Steam 官方小工具）抓 App ID
        for iframe in content_area.find_all('iframe', src=True):
            src = iframe['src']
            if "store.steampowered.com/widget/" in src:
                try:
                    app_id = src.split('/widget/')[1].split('/')[0]
                    widget_url = f"https://store.steampowered.com/app/{app_id}"
                    if widget_url not in widget_steam_urls:
                        widget_steam_urls.append(widget_url)
                except Exception as e:
                    print(f"   ⚠️ 解析 iframe App ID 失敗: {e}")

        # 從文字中抓「#123456」這種格式的 App ID，但要求附近文字提及 Steam，避免誤判成其他編號
        page_text = content_area.get_text()
        for match in re.finditer(r'#\s*(\d{5,7})', page_text):
            context = page_text[max(0, match.start() - 30): match.end() + 30]
            if "steam" in context.lower():
                app_id = match.group(1)
                widget_url = f"https://store.steampowered.com/app/{app_id}"
                if widget_url not in widget_steam_urls:
                    widget_steam_urls.append(widget_url)

        for tag in content_area.find_all('a', href=True):
            href = tag['href'].split('?')[0].rstrip('/')
            raw_text = tag.get_text().strip()
            lower_href = href.lower()

            if any(bad in lower_href for bad in BAD_HREF_KEYWORDS):
                continue

            platform = None
            if "store.steampowered.com/app/" in href:
                if "agecheck" not in href:
                    platform = "Steam"
            elif "epicgames.com" in href:
                if href in ["https://store.epicgames.com", "https://www.epicgames.com", "https://store.epicgames.com/en-US"]:
                    continue
                platform = "Epic Games"
            elif "gog.com" in href:
                if href != "https://www.gog.com":
                    platform = "GOG"

            if not platform:
                continue

            all_game_urls_in_article.add(href)
            clean_name = determine_game_name(raw_text, href, platform, steam_app_cache)

            if not any(item['link'] == href for item in found_stores):
                found_stores.append({
                    "link": href,
                    "name": clean_name,
                    "platform": platform,
                })

        # Steam 小工具有時只以純網址出現（沒有 iframe），補抓 App ID
        for m in re.finditer(r'store\.steampowered\.com/widget/(\d+)', str(content_area)):
            widget_url = f"https://store.steampowered.com/app/{m.group(1)}"
            if widget_url not in widget_steam_urls:
                widget_steam_urls.append(widget_url)

        # 🔗 文章沒有直接商店網址時，嘗試追蹤站內轉址（freesteam.games/open/xxxx）
        if not found_stores:
            title_tag = inner_soup.select_one('h1.entry-title, h1')
            article_title = title_tag.get_text() if title_tag else ""
            title_lower = article_title.lower()
            title_platform = (
                "Epic Games" if "epic" in title_lower
                else "GOG" if "gog" in title_lower
                else "Steam" if "steam" in title_lower
                else None
            )
            for tag in content_area.find_all('a', href=True):
                open_href = tag['href'].split('?')[0].rstrip('/')
                if "freesteam.games/open/" not in open_href:
                    continue
                if any(s in open_href for s in ("/open/facebook", "/open/twitter", "/open/instagram", "/open/telegram")):
                    continue

                real_url = resolve_redirect_link(open_href)
                if real_url:
                    link, platform = real_url, classify_store_url(real_url)
                    print(f"   🔗 轉址解析成功: {open_href} → {link}")
                elif title_platform in ("Epic Games", "GOG"):
                    # 追不到真正網址時，直接用轉址連結（點進去一樣會導到商店）
                    link, platform = open_href, title_platform
                    print(f"   🔗 轉址無法解析，改用轉址連結本身: {open_href}")
                else:
                    continue

                raw_text = tag.get_text().strip()
                name = determine_game_name(raw_text, link, platform, steam_app_cache)
                if not any(item['link'] == link for item in found_stores):
                    found_stores.append({"link": link, "name": name, "platform": platform})
                    all_game_urls_in_article.add(link)

        had_no_direct_links = not found_stores

        # 🚫 需要美國 VPN 才能領取的 Epic 遊戲：直接移除，不推播
        needs_us_vpn = bool(US_VPN_PATTERN.search(page_text))
        if needs_us_vpn:
            before = len(found_stores)
            found_stores = [item for item in found_stores if item["platform"] != "Epic Games"]
            if len(found_stores) < before:
                print("   🚫 文章註明須使用美國 VPN，已略過 Epic 連結。")

        # 🔧 備援：文章沒有給任何直接商店網址（只有站內轉址 /open/xxx），
        # 但內嵌了 Steam 小工具時，用小工具的 App ID 組出 Steam 連結。
        # 只對標題有「Steam」的文章啟用（Epic 文章也常嵌 Steam 小工具，不能誤抓）。
        title_tag = inner_soup.select_one('h1.entry-title, h1')
        article_title = title_tag.get_text() if title_tag else ""
        if had_no_direct_links and not needs_us_vpn and widget_steam_urls and "steam" in article_title.lower():
            for widget_url in widget_steam_urls:
                app_id = widget_url.split('/app/')[1].split('/')[0]
                name = resolve_app_id_name(app_id, steam_app_cache)
                found_stores.append({
                    "link": widget_url,
                    "name": name,
                    "platform": "Steam",
                })
            print(f"   🔧 文章無直接商店網址，已用 Steam 小工具補上 {len(widget_steam_urls)} 個連結。")

    except Exception as e:
        print(f"   ⚠️ 解析文章頁面失敗 ({page_url}): {e}")

    if not widget_steam_urls:
        widget_steam_urls = [x for x in all_game_urls_in_article if "store.steampowered.com" in x]

    print(f"   📦 本篇文章抓到 {len(found_stores)} 個商店連結。")
    return found_stores, widget_steam_urls, freesteam_main_image, steam_app_cache


# ------------------------------------------------------------------
# 主要資料來源：Epic 官方 API + GamerPower API（Steam / GOG）
# 每個來源都回傳 (items, ok)；ok=False 代表這個來源本次失敗，會在 log 提醒，由 freesteam 補上。
# item 格式：{"key", "title", "store_items", "covers", "end_ts", "is_dlc"}
# ------------------------------------------------------------------

def api_get_json(url, label, timeout=15):
    """
    請求 JSON API。回傳 (狀態碼, 資料)。
    網路錯誤 / 5xx / 429 會重試；其他狀態碼直接回傳，由呼叫端判斷。
    """
    last = (None, None)
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            res = SCRAPER.get(url, headers=API_HEADERS, timeout=timeout)
            print(f"   🌐 [{label}] 狀態碼 {res.status_code}（第 {attempt} 次嘗試）")
            if res.status_code < 500 and res.status_code != 429:
                try:
                    return res.status_code, res.json()
                except ValueError:
                    return res.status_code, None
            last = (res.status_code, None)
        except Exception as e:
            print(f"   ⚠️ [{label}] 第 {attempt} 次請求失敗: {e}")
        if attempt < MAX_RETRIES:
            time.sleep(RETRY_DELAY_SECONDS)
    return last


def parse_iso_time(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def epic_slug(element):
    """依序嘗試 productSlug → catalogNs/offerMappings 的 pageSlug → urlSlug。"""
    slug = element.get("productSlug")
    if isinstance(slug, str) and slug:
        return re.sub(r"/home$", "", slug)

    for source in (
        (element.get("catalogNs") or {}).get("mappings"),
        element.get("offerMappings"),
    ):
        for m in source or []:
            if m.get("pageType") == "productHome" and m.get("pageSlug"):
                return re.sub(r"/home$", "", m["pageSlug"])

    slug = element.get("urlSlug")
    if isinstance(slug, str) and slug:
        return slug
    return None


def fetch_epic_free_games(cache):
    """Epic 官方限免 API：只取「現在正在免費」的項目（折扣 100%，且目前時間在活動期間內）。"""
    status, data = api_get_json(EPIC_API_URL, "Epic API")
    if status != 200 or not isinstance(data, dict):
        print(f"❌ Epic API 失敗（狀態碼 {status}）")
        return [], False

    try:
        elements = data["data"]["Catalog"]["searchStore"]["elements"]
    except (KeyError, TypeError):
        print("❌ Epic API 回傳格式不符預期。")
        return [], False

    now = datetime.now(timezone.utc)
    items = []
    for el in elements:
        title = (el.get("title") or "").strip()
        if not title or "mystery game" in title.lower():
            continue  # 假期促銷的「神秘遊戲」預告，沒有真實商店頁面

        active_end = None
        for block in (el.get("promotions") or {}).get("promotionalOffers") or []:
            for offer in block.get("promotionalOffers") or []:
                try:
                    start = parse_iso_time(offer["startDate"])
                    end = parse_iso_time(offer["endDate"])
                except (KeyError, ValueError):
                    continue
                percent = (offer.get("discountSetting") or {}).get("discountPercentage")
                if percent == 0 and start <= now < end:  # Epic 的 0 代表「折扣後 0 元」
                    active_end = end
        if not active_end:
            continue

        slug = epic_slug(el)
        if not slug:
            print(f"   ⚠️ Epic 項目找不到網址 slug，略過: {title}")
            continue

        cover = None
        images = {img.get("type"): img.get("url") for img in el.get("keyImages") or []}
        for kind in ("OfferImageWide", "DieselStoreFrontWide", "Thumbnail"):
            if images.get(kind):
                cover = images[kind]
                break

        is_dlc = el.get("offerType") in ("DLC", "ADD_ON")
        items.append({
            "key": f"epic:{slug}:{active_end.strftime('%Y%m%d%H%M')}",
            "title": f"Epic 商店限時免費領取《{title}》",
            "store_items": [{
                "link": f"https://store.epicgames.com/zh-Hant/p/{slug}",
                "name": title,
                "platform": "Epic Games",
            }],
            "covers": [cover] if cover else [],
            "end_ts": int(active_end.timestamp()),
            "is_dlc": is_dlc,
        })

    print(f"   📦 Epic API：目前免費 {len(items)} 款。")
    return items, True


def clean_gamerpower_title(title):
    title = re.sub(r"\s*\((Steam|GOG|Epic Games|Epic)\)", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s*Giveaway\s*$", "", title, flags=re.IGNORECASE)
    return title.strip()


def fetch_gamerpower_items(cache):
    """
    GamerPower API：取 Steam、GOG 的限免遊戲。
    只接受「轉址後確實是商店頁面」的項目，排除需要完成任務才送序號的活動。
    """
    items = []
    ok = True
    skipped_unresolved = 0
    candidates = 0

    for api_platform, label in (("steam", "Steam"), ("gog", "GOG")):
        url = f"{GAMERPOWER_API_URL}?platform={api_platform}&type=game&sort-by=date"
        status, data = api_get_json(url, f"GamerPower {label}")

        if status in (201, 404):
            print(f"   📦 GamerPower {label}：目前沒有進行中的限免。")
            continue
        if status != 200 or not isinstance(data, list):
            print(f"❌ GamerPower {label} 失敗（狀態碼 {status}）")
            ok = False
            continue

        for g in data:
            if g.get("status") != "Active":
                continue
            candidates += 1

            real_url = resolve_redirect_link(g.get("open_giveaway_url", ""))
            time.sleep(0.5)
            if not real_url or classify_store_url(real_url) != label:
                skipped_unresolved += 1
                print(f"   ⏭️ 略過（非商店直領或無法解析）: {g.get('title')}")
                continue

            name = clean_gamerpower_title(g.get("title", ""))
            covers = []
            is_dlc = bool(re.search(r"\bDLC\b", g.get("title", ""), re.IGNORECASE))

            if label == "Steam":
                m = re.search(r"/app/(\d+)", real_url)
                if not m:
                    continue
                app_id = m.group(1)
                real_url = f"https://store.steampowered.com/app/{app_id}"
                details = fetch_steam_app_details(app_id, cache)
                if details:
                    name = details.get("name") or name
                    if details.get("header_image"):
                        covers.append(details["header_image"])
                    if details.get("type") == "dlc":
                        is_dlc = True
                key = f"steam:{app_id}:{g.get('id')}"
                store_label = "Steam"
            else:
                key = f"gog:{g.get('id')}"
                store_label = "GOG"

            if not covers:
                for field in ("image", "thumbnail"):
                    if g.get(field):
                        covers.append(g[field])
                        break

            items.append({
                "key": key,
                "title": f"{store_label} 商店限時免費領取《{name}》",
                "store_items": [{"link": real_url, "name": name, "platform": label}],
                "covers": covers,
                "end_ts": None,
                "is_dlc": is_dlc,
            })

    # 有候選項目但全部無法解析轉址，多半是被擋下而不是真的沒有 → 視為失敗，讓 log 提醒並由 freesteam 補上
    if candidates and skipped_unresolved == candidates and not items:
        print("⚠️ GamerPower 的所有項目都無法解析轉址，視為此來源失敗。")
        ok = False

    print(f"   📦 GamerPower：Steam / GOG 共 {len(items)} 款可推播。")
    return items, ok


def run_api_sources(history, ignore_history=False):
    """
    依序處理各 API 來源並推播。回傳 (成功的平台集合, 推播數量)。
    成功的平台集合僅用於 log 提醒；跨來源的重複由「遊戲身分」判斷擋掉。
    """
    cache = {}
    ok_platforms = set()
    posted = 0

    sources = (
        ("Epic API", fetch_epic_free_games, {"Epic Games"}),
        ("GamerPower", fetch_gamerpower_items, {"Steam", "GOG"}),
    )
    for label, fetch_fn, platforms in sources:
        print(f"🔎 查詢來源：{label}")
        try:
            items, ok = fetch_fn(cache)
        except Exception as e:
            print(f"❌ {label} 發生未預期的錯誤: {e}")
            items, ok = [], False

        if ok:
            ok_platforms |= platforms

        for item in items:
            game_ids = [
                gid for gid in (canonical_game_id(s["platform"], s["link"]) for s in item["store_items"]) if gid
            ]
            if not ignore_history:
                if item["key"] in history:
                    print(f"   Skip: {item['title'][:30]}...")
                    continue
                if game_ids and all(recently_posted(history, gid) for gid in game_ids):
                    print(f"   Skip（{REPOST_WINDOW_DAYS} 天內已從其他來源推播過）: {item['title'][:30]}...")
                    history.add(item["key"])
                    continue

            title = f"【僅 DLC】{item['title']}" if item["is_dlc"] else item["title"]
            print(f"   New: {title[:40]}...")
            sent = send_to_discord_clean_images(
                title, item["store_items"], [], None, cache,
                covers=item["covers"], end_ts=item["end_ts"],
            )
            if sent:
                posted += 1
                if not ignore_history:
                    history.add(item["key"])
                    for gid in game_ids:
                        mark_posted(history, gid)

    return ok_platforms, posted


# ------------------------------------------------------------------
# 發送到 Discord
# ------------------------------------------------------------------

def send_to_discord_clean_images(title, store_items, widget_steam_urls, freesteam_main_image, steam_app_cache,
                                 covers=None, end_ts=None):
    """發送成功回傳 True。covers 有給的話直接使用，不再另外推算封面。"""
    if not store_items:
        return False
    if not DISCORD_WEBHOOK_URL:
        print("   ⚠️ 沒有設定 DISCORD_WEBHOOK_URL，略過發送。")
        return False

    webhook = DiscordWebhook(url=DISCORD_WEBHOOK_URL)

    links_str = "".join(item["link"] for item in store_items).lower()
    card_color = "00c0ff" if "steam" in links_str else "1a1a1a" if "epic" in links_str else "f1c40f"

    collected_covers = list(covers or [])
    for widget_url in ([] if collected_covers else widget_steam_urls):
        try:
            app_id = widget_url.split('/app/')[1].split('/')[0]
            valid_img = get_valid_steam_image(app_id, steam_app_cache)
            if valid_img and valid_img not in collected_covers:
                collected_covers.append(valid_img)
        except Exception as e:
            print(f"   ⚠️ 取得封面圖失敗 ({widget_url}): {e}")

    if not collected_covers and freesteam_main_image and check_image_exists(freesteam_main_image):
        collected_covers.append(freesteam_main_image)

    processed_lines = []
    skip_next = False
    for i in range(len(store_items)):
        if skip_next:
            skip_next = False
            continue

        current = store_items[i]
        platform_label = f"[{current['platform']}] "

        if i + 1 < len(store_items) and store_items[i + 1]["name"] == "遊戲本體":
            next_item = store_items[i + 1]
            processed_lines.append(
                f"{platform_label}[{current['name']}]({current['link']}) ([遊戲本體]({next_item['link']}))"
            )
            skip_next = True
        else:
            processed_lines.append(f"{platform_label}[{current['name']}]({current['link']})")

    links_text = "\n".join(processed_lines) + "\n"

    main_embed = DiscordEmbed(title=title, color=card_color)
    main_embed.add_embed_field(name="🎁 領取網址", value=links_text, inline=False)
    if end_ts:
        main_embed.add_embed_field(name="⏰ 截止時間", value=f"<t:{end_ts}:F>（<t:{end_ts}:R>）", inline=False)
    if collected_covers:
        main_embed.set_image(url=collected_covers[0])
    main_embed.set_timestamp()
    webhook.add_embed(main_embed)

    for extra_img in collected_covers[1:4]:
        sub_embed = DiscordEmbed(color=card_color)
        sub_embed.set_image(url=extra_img)
        webhook.add_embed(sub_embed)

    try:
        response = webhook.execute()
        status = getattr(response, "status_code", 200)
        if isinstance(status, int) and status >= 400:
            print(f"❌ Discord 發送失敗，狀態碼 {status}")
            return False
        print("   🎉 Discord 發送成功！")
        return True
    except Exception as e:
        print(f"❌ Discord 發送失敗: {e}")
        return False


# ------------------------------------------------------------------
# 補充來源：freesteam.games 文章解析（每次執行都會檢查）
# ------------------------------------------------------------------

def process_article(article_url, title, exclude_platforms=frozenset(), history=None):
    """
    解析一篇文章並發送到 Discord。回傳 True 代表有推播。
    exclude_platforms：已由 API 處理過的平台，這裡直接略過，避免重複推播。
    history：有給的話，會跳過近期已推播過的遊戲，並在推播後記錄遊戲身分。
    """
    print(f"   解析文章: {title[:30]}...")
    store_items, widget_urls, main_img, steam_app_cache = extract_all_store_links_and_pure_images(article_url)
    store_items = [item for item in store_items if item["platform"] not in exclude_platforms]

    if history is not None:
        fresh = []
        for item in store_items:
            gid = canonical_game_id(item["platform"], item["link"])
            if gid and recently_posted(history, gid):
                print(f"   Skip（{REPOST_WINDOW_DAYS} 天內已推播過）: {item['name']}")
                continue
            fresh.append(item)
        store_items = fresh

    if not store_items:
        print("   ⚠️ 無有效商店連結（或都已推播過）。")
        return False

    # 標題含 DLC 的文章：在標題前加註「僅 DLC」，提醒本體不一定免費
    if re.search(r"\bDLC\b", title, re.IGNORECASE):
        title = f"【僅 DLC】{title}"

    sent = send_to_discord_clean_images(title, store_items, widget_urls, main_img, steam_app_cache)
    if sent and history is not None:
        for item in store_items:
            gid = canonical_game_id(item["platform"], item["link"])
            if gid:
                mark_posted(history, gid)
    return bool(sent)


# ------------------------------------------------------------------
# 主流程
# ------------------------------------------------------------------

def run_test_mode():
    print(f"⚠️ 【強制指定測試網址】正在解析: {TEST_URL}")
    res = fetch_url(TEST_URL, timeout=10, label="測試網址")
    if res is None:
        print("   ❌ 無法連線到測試網址。")
        return

    try:
        soup = BeautifulSoup(res.text, 'html.parser')
        title_tag = soup.select_one('h1.entry-title, h1')
        title = title_tag.text.strip() if title_tag else "測試限免遊戲"
        process_article(TEST_URL, title)
    except Exception as e:
        print(f"   ❌ 測試執行發生異常: {e}")


def run_freesteam_fallback(history, exclude_platforms):
    """
    解析 freesteam.games 的限免文章，補上 API 沒收錄的項目。
    exclude_platforms 是 API 已經成功處理的平台，會被排除以免重複推播。
    不負責存檔，由呼叫端統一 save_history。
    """
    print("🔎 查詢來源：freesteam.games（補充）")
    count = 0
    response = fetch_url(URL_FREESTEAM, timeout=15, label="限免列表頁")
    if response is None:
        print("❌ 無法取得 freesteam 限免列表頁。")
        return 0

    try:
        soup = BeautifulSoup(response.text, 'html.parser')
        articles = soup.find_all('article')
        print(f"   📰 列表頁共抓到 {len(articles)} 篇文章區塊。")

        if not articles:
            # 抓到 0 篇文章通常代表被防機器人機制擋下，印出前 300 字方便排查
            print("   ⚠️ 抓不到任何 <article> 標籤，可能被網站擋下。頁面內容片段：")
            print("   " + response.text[:300].replace("\n", " "))

        for article in reversed(articles[:5]):
            tag = article.select_one('.entry-title a, h2 a, h3 a')
            if not tag:
                continue

            article_url = tag['href'].strip()
            title = tag.text.strip()

            if article_url in history:
                print(f"   Skip: {title[:20]}...")
                continue

            print(f"   New Article: {title[:20]}...")
            if process_article(article_url, title, exclude_platforms, history):
                count += 1
            history.add(article_url)

    except Exception as e:
        print(f"❌ freesteam 流程發生異常: {e}")

    return count


def run_scheduled_mode():
    history = load_history()
    print(f"📋 載入歷史紀錄，目前已記憶了 {len(history)} 筆。")

    # 1) 主要來源：官方 API（Epic 官方限免、GamerPower 的 Steam / GOG）
    ok_platforms, posted = run_api_sources(history)
    all_platforms = {"Epic Games", "Steam", "GOG"}
    failed = all_platforms - ok_platforms
    if failed:
        print(f"⚠️ 以下平台的 API 來源本次失敗：{', '.join(sorted(failed))}（freesteam 會補上）。")

    # 2) 補充來源：freesteam 每次都檢查。
    #    API 沒收錄的項目（例如開發商自己調成 100% 折扣的 Epic 遊戲）靠它補上；
    #    API 已經推播過的遊戲，會由「遊戲身分」的重複判斷擋掉。
    posted += run_freesteam_fallback(history, exclude_platforms=frozenset())

    save_history(history)
    print(f"   自動排程處理完畢，共推播了 {posted} 則全新限免！")


def main():
    print("🚀 限免推播程式啟動（Epic 官方 API + GamerPower + freesteam 補充）...")

    if IS_TEST_MODE and TEST_URL:
        run_test_mode()
    elif IS_TEST_MODE:
        print("⚠️ 【測試模式】忽略歷史紀錄，目前所有限免都會推播，且不會寫入歷史。")
        _, posted = run_api_sources(set(), ignore_history=True)
        print(f"   測試推播 {posted} 則。")
    else:
        run_scheduled_mode()

    print("\n🎉 全數流程執行完畢！")


if __name__ == "__main__":
    main()
