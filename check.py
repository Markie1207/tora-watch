#!/usr/bin/env python3
"""
とらのあな 補貨監控（GitHub Actions 版）

每次巡察：讀 Google Sheet 的商品網址 → 判斷能不能買 → 只要有可以買的，就在 Discord @你 列出來
買到之後：到試算表刪掉那一列，或把「監控」改成 FALSE，就不會再通知
要 @ 誰：試算表「TAG」欄填 Discord 使用者 ID（多人用逗號或空白隔開）；空白 = 用預設的 DISCORD_MENTION

判斷：讀頁面內建的商品資料 availability
      InStock = 可以買（現貨、預約都算）；其他值（SoldOut、受付開始前…）= 不能買
      （沒有這筆資料時，改看主按鈕：購入/予約 = 可以買，再販希望 = 不能買）

新刊巡察：
  每次巡察也會讀 NEW_RELEASE_SEARCHES 裡的搜尋結果第一頁（最近有變動的排前面），
  某本「新上架而且可以買」或「從不能買變成可以買」（重新開放預約、補貨）就通知一次
  （每個搜尋頁第一次讀到時，只記住目前的狀態，不通知）

用法：
  python check.py watch   正式巡察（排程用）
  python check.py list    測試用，訊息標題不同，不改紀錄
  python check.py simulate  模擬新刊：把 SIMULATE_IDS 裡的商品當成「之前不能買」跑一次，不改紀錄
"""
import csv
import html as htmllib
import io
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

WEBHOOK = os.environ["DISCORD_WEBHOOK"].rstrip("/")
BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "")
DISCORD_API = "https://discord.com/api/v10"
CHECK_EMOJI = "%E2%9C%85"  # ✅
SHEET_WRITE_URL = os.environ.get("SHEET_WRITE_URL", "")
SHEET_WRITE_KEY = os.environ.get("SHEET_WRITE_KEY", "")
MENTION = os.environ.get("DISCORD_MENTION", "")
SHEET_CSV_URL = os.environ["SHEET_CSV_URL"]
STATE_PATH = Path(__file__).with_name("state.json")

ITEM_RE = re.compile(r"https?://ec\.toranoana\.jp/[\w-]+/ec/item/\d+/?")
AVAIL_RE = re.compile(r'"availability"\s*:\s*"https?://schema\.org/(\w+)"')
# 只有這些值算「可以買」；其他（SoldOut、OutOfStock、PreOrder、PreSale…）一律不能買
BUYABLE_AVAIL = {"InStock", "LimitedAvailability", "OnlineOnly"}
SALE_KIND_RE = re.compile(r'data-sale-kind="(\w+)"')
BUYABLE_KINDS = {"stock", "stockSet", "reserve", "order"}
SOLDOUT_MARK = "再入荷を通知する"
ENABLE_HEADERS = {"監控", "啟用", "enabled"}
TAG_HEADERS = {"tag", "通知", "標記", "@", "mention"}
OFF_VALUES = {"false", "0", "否", "n", "no", "off", "x", "已購買"}
# 新刊巡察：要看的搜尋結果網址（可自行增減）
COUPLING = "%E3%82%B9%E3%82%BF%E3%83%B3%E3%83%AA%E3%83%BC%C3%97Dr.XENO"  # スタンリー×Dr.XENO
NEW_RELEASE_TITLE = "スタンリー×Dr.XENO"
NEW_RELEASE_SEARCHES = [
    f"https://ec.toranoana.jp/joshi_r/ec/app/catalog/list/?coupling_facet={COUPLING}",  # 成年向け
    f"https://ecs.toranoana.jp/joshi/ec/app/catalog/list/?coupling_facet={COUPLING}",   # 全年齢
]
LIST_ITEM_RE = re.compile(r'href=["\']((?:https?://[\w.]+)?/[\w-]+/ec/item/(\d{12})/?)[?#"\']')
SEEN_LIMIT = 3000

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "ja",
}


def load_targets():
    r = requests.get(SHEET_CSV_URL, timeout=30)
    r.raise_for_status()
    if "text/html" in r.headers.get("Content-Type", ""):
        sys.exit("讀不到試算表：請把試算表共用設定改成「知道連結的任何人 → 檢視者」")
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    if not rows:
        return []
    header = [h.strip().lower() for h in rows[0]]
    enable_col = next((i for i, h in enumerate(header) if h in ENABLE_HEADERS), None)
    tag_col = next((i for i, h in enumerate(header) if h in TAG_HEADERS), None)

    targets = {}
    for row in rows[1:]:
        url = next((m.group(0) for c in row if (m := ITEM_RE.search(c))), None)
        if not url:
            continue
        if enable_col is not None and enable_col < len(row):
            if row[enable_col].strip().lower() in OFF_VALUES:
                continue
        url = url.split("?")[0].rstrip("/") + "/"
        tag = row[tag_col] if tag_col is not None and tag_col < len(row) else ""
        if url not in targets:
            targets[url] = to_mentions(tag) or MENTION
    return targets


def to_mentions(cell):
    """把「TAG」欄的內容轉成 Discord 的 @ 格式"""
    out = []
    for tok in re.split(r"[\s,，、;；/]+", cell.strip()):
        if not tok:
            continue
        if re.fullmatch(r"<@[!&]?\d+>", tok) or tok in ("@everyone", "@here"):
            out.append(tok)
        elif re.fullmatch(r"@?\d{15,21}", tok):
            out.append(f"<@{tok.lstrip('@')}>")
        elif re.fullmatch(r"&\d{15,21}", tok):
            out.append(f"<@{tok}>")
    return " ".join(dict.fromkeys(out))


def check(url):
    """回傳 (status, 商品名)；status = buyable / soldout / unknown"""
    try:
        r = requests.get(url, headers=HEADERS, cookies={"adflg": "0"}, timeout=30)
    except requests.RequestException as e:
        print(f"  連線失敗：{e}")
        return "unknown", ""
    m = re.search(r"<title>([^<]*)</title>", r.text)
    title = htmllib.unescape(m.group(1)).split(" - ")[0].strip() if m else ""
    if r.status_code != 200 or not title:
        print(f"  HTTP {r.status_code}｜{title}｜讀不到頁面")
        return "unknown", title

    m = AVAIL_RE.search(r.text)
    if m:
        avail = m.group(1)
        status = "buyable" if avail in BUYABLE_AVAIL else "soldout"
        note = "" if avail in BUYABLE_AVAIL | {"SoldOut", "OutOfStock"} else "（沒見過的值，先當不能買）"
        print(f"  HTTP 200｜{title}｜availability={avail} → {status}{note}")
        return status, title

    kinds = set(SALE_KIND_RE.findall(r.text))
    if kinds & BUYABLE_KINDS:
        status = "buyable"
    elif "resale" in kinds or SOLDOUT_MARK in r.text:
        status = "soldout"
    else:
        status = "unknown"
    print(f"  HTTP 200｜{title}｜sale-kind={sorted(kinds)} → {status}")
    return status, title


LIST_TAG_RE = re.compile(r'<[^>]+data-commodity-code="(\d{12})"[^>]*>')
LIST_BUYABLE_WORDS = ("在庫あり", "予約受付中", "残りわずか")
LIST_SOLDOUT_WORDS = ("在庫なし", "受付開始前", "再販希望", "販売終了")


def parse_list(html, host):
    """從搜尋結果頁解析每本的狀態，回傳 {商品編號: (網址, status)}"""
    links = []  # (位置, 編號, 網址)，照頁面順序、每本只取第一次出現
    seen = set()
    for m in LIST_ITEM_RE.finditer(html):
        href, pid = m.group(1), m.group(2)
        if pid in seen:
            continue
        seen.add(pid)
        url = (href if href.startswith("http") else host + href).split("?")[0].rstrip("/") + "/"
        links.append((m.start(), pid, url))

    kinds = {}  # 按鈕上的 data-sale-kind（最可靠）
    for m in LIST_TAG_RE.finditer(html):
        k = re.search(r'data-sale-kind="(\w+)"', m.group(0))
        if k:
            kinds.setdefault(m.group(1), set()).add(k.group(1))

    out = {}
    for i, (pos, pid, url) in enumerate(links):
        ks = kinds.get(pid, set())
        if ks & BUYABLE_KINDS:
            status = "buyable"
        elif "resale" in ks:
            status = "soldout"
        else:  # 備用：看這本區塊裡的文字
            end = links[i + 1][0] if i + 1 < len(links) else pos + 3000
            seg = html[pos:min(end, pos + 3000)]
            if any(w in seg for w in LIST_SOLDOUT_WORDS):
                status = "soldout"
            elif any(w in seg for w in LIST_BUYABLE_WORDS):
                status = "buyable"
            else:
                status = "unknown"
        out[pid] = (url, status)
    return out


def new_release_buyable(state, simulate_ids=None):
    """讀搜尋結果第一頁（最近有變動的排前面），
    某本「新出現而且可以買」或「從不能買變成可以買」就回傳（通知一次）。
    每個搜尋網址第一次讀到時，只記住目前的狀態，不通知。"""
    known = state.get("_list_status", {})
    seeded = set(state.get("_seeded_lists", []))
    candidates = {}  # 商品編號 → 網址（同一本出現在多個列表只算一次）
    for search in NEW_RELEASE_SEARCHES:
        host = re.match(r"https?://[\w.]+", search).group(0)
        try:
            r = requests.get(search, headers=HEADERS, cookies={"adflg": "0"}, timeout=30)
        except Exception as e:
            print(f"新刊搜尋失敗：{search}｜{e}")
            continue
        items = parse_list(r.text, host) if r.status_code == 200 else {}
        counts = {k: sum(1 for _, st in items.values() if st == k) for k in ("buyable", "soldout", "unknown")}
        print(f"新刊搜尋：HTTP {r.status_code}｜{len(items)} 本 {counts}｜{search}")
        if not items:
            continue
        first = search not in seeded and simulate_ids is None
        if first:
            print("  第一次讀這個搜尋：只記住目前的狀態，不通知")
            seeded.add(search)
        for pid, (url, status) in items.items():
            prev = known.get(pid)
            if simulate_ids is not None:  # 模擬：只看指定的本，假裝它們之前不能買
                if pid not in simulate_ids:
                    continue
                print(f"  模擬 {pid}：列表狀態 = {status}")
                prev = known.get(pid, "soldout")
            if status == "unknown":
                continue
            if not first and status == "buyable" and prev != "buyable":
                if pid not in candidates:
                    print(f"  {pid}：{prev or '新出現'} → 可以買")
                    candidates[pid] = url
            known[pid] = status
    state["_list_status"] = dict(sorted(known.items())[-SEEN_LIMIT:])
    state["_seeded_lists"] = sorted(seeded)

    ready = []
    for url in candidates.values():  # 點進商品頁再確認一次，順便拿商品名
        status, title = check(url)
        if status == "buyable":
            ready.append((title or url, url, ""))  # 新刊不 @ 人
        time.sleep(2)
    return ready


def send(text):
    r = requests.post(WEBHOOK, json={"content": text}, timeout=15)
    if r.status_code >= 300:
        print(f"Discord 失敗：{r.status_code} {r.text}")


def send_list(title, items, footer=""):
    """items = [(商品名, 網址, 要@的人)]"""
    msg = f"{title}（{len(items)} 件）"
    for i, (name, url, who) in enumerate(items, 1):
        line = f"{i}. **{name}** {who}".rstrip() + f"\n<{url}>"
        if len(msg) + len(line) + 1 > 1800:
            send(msg)
            msg = "（續）"
        msg += "\n" + line
    if footer:
        msg += "\n" + footer
    send(msg)


# ------------------------------------------------------------ ✅ 已購買標記
def bot(method, path, **kw):
    if not BOT_TOKEN:
        return None
    try:
        r = requests.request(method, f"{DISCORD_API}{path}", timeout=15, headers={
            "Authorization": f"Bot {BOT_TOKEN}",
            "User-Agent": "DiscordBot (https://github.com/Markie1207/tora-watch, 1.0)"}, **kw)
    except requests.RequestException as e:
        print(f"Bot 連線失敗：{e}")
        return None
    if r.status_code >= 300:
        print(f"Bot {method} {path} 失敗：{r.status_code} {r.text[:200]}")
        return None
    return r.json() if r.content else {}


def send_item(text):
    """用 Webhook 發一則訊息，回傳 (訊息ID, 頻道ID)"""
    r = requests.post(WEBHOOK + "?wait=true", json={"content": text}, timeout=15)
    time.sleep(0.6)  # 避免 Discord 限流
    if r.status_code >= 300:
        print(f"Discord 失敗：{r.status_code} {r.text}")
        return None
    m = r.json()
    return [m["id"], m["channel_id"]]


def mark_false(urls):
    """呼叫試算表裡的 Apps Script，把這些商品的「監控」改成 FALSE；成功回傳 True"""
    if not (SHEET_WRITE_URL and urls):
        return False
    try:
        r = requests.post(SHEET_WRITE_URL, json={"key": SHEET_WRITE_KEY, "urls": urls}, timeout=30)
        print(f"試算表改 FALSE：HTTP {r.status_code}｜{r.text[:200]}")
        return r.status_code == 200 and json.loads(r.text).get("ok") is True
    except Exception as e:
        print(f"試算表改 FALSE 失敗：{e}")
        return False


def channel_id(state):
    """從 Webhook 查出它發訊息的頻道 ID（不需要額外設定）"""
    if not state.get("_channel_id"):
        try:
            state["_channel_id"] = requests.get(WEBHOOK, timeout=15).json()["channel_id"]
        except Exception as e:
            print(f"查不到頻道 ID：{e}")
    return state.get("_channel_id")


def collect_new_urls(state):
    """讀頻道裡上次之後的新訊息，找出有人貼的商品網址 → 回傳 [(網址, 貼的人ID, 訊息ID)]"""
    cid = channel_id(state)
    if not (BOT_TOKEN and cid):
        return []
    last = state.get("_last_msg_id")
    if not last:  # 第一次：只記住目前最新一則，不處理以前的訊息
        msgs = bot("GET", f"/channels/{cid}/messages", params={"limit": 1}) or []
        if msgs:
            state["_last_msg_id"] = msgs[0]["id"]
        return []
    msgs = bot("GET", f"/channels/{cid}/messages", params={"after": last, "limit": 100}) or []
    msgs.sort(key=lambda m: int(m["id"]))
    if msgs:
        state["_last_msg_id"] = msgs[-1]["id"]
    found = []
    for m in msgs:
        if m.get("webhook_id") or m.get("author", {}).get("bot"):
            continue
        content = m.get("content", "")
        if not content and not m.get("embeds"):
            print("讀到空白訊息：請確認 Bot 已開啟 Message Content Intent")
        for u in ITEM_RE.findall(content):
            url = u.split("?")[0].rstrip("/") + "/"
            found.append((url, m["author"]["id"], m["id"]))
    return found


def add_to_sheet(found, state, targets):
    """把貼上的網址加進試算表，成功的在原訊息按 📥"""
    if not (found and SHEET_WRITE_URL):
        return
    items = [{"url": u, "tag": a} for u, a, _ in found]
    try:
        r = requests.post(SHEET_WRITE_URL, json={"key": SHEET_WRITE_KEY, "action": "add", "items": items}, timeout=30)
        print(f"試算表新增：HTTP {r.status_code}｜{r.text[:200]}")
        ok = r.status_code == 200 and json.loads(r.text).get("ok") is True
    except Exception as e:
        print(f"試算表新增失敗：{e}")
        return
    if not ok:
        return
    cid = state.get("_channel_id")
    for url, author, mid in found:
        targets.setdefault(url, f"<@{author}>")  # 這一輪就一起檢查
        bot("PUT", f"/channels/{cid}/messages/{mid}/reactions/%F0%9F%93%A5/@me")  # 📥


def collect_checks(state):
    """讀上一輪提醒上的 ✅，打勾的記成已購買（訊息保留）；沒打勾的舊提醒刪掉"""
    purchased = set(state.get("_purchased", []))
    newly = []
    for url, (mid, cid) in state.get("_reminders", {}).items():
        users = bot("GET", f"/channels/{cid}/messages/{mid}/reactions/{CHECK_EMOJI}", params={"limit": 100})
        if users and any(not u.get("bot") for u in users):
            if url not in purchased:
                purchased.add(url)
                newly.append(url)
            continue  # 按了 ✅ 的訊息保留，當作購買紀錄
        try:
            requests.delete(f"{WEBHOOK}/messages/{mid}", timeout=15)
            time.sleep(0.6)
        except requests.RequestException:
            pass
    state["_reminders"] = {}
    state["_purchased"] = sorted(purchased)
    return newly


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "watch"
    if mode == "simulate":
        ids = set(re.findall(r"\d{12}", os.environ.get("SIMULATE_IDS", "")))
        print(f"模擬新刊：{sorted(ids)}")
        items = new_release_buyable({}, simulate_ids=ids)
        if items:
            send_list(f"🧪 模擬：{NEW_RELEASE_TITLE} 剛更新・可以買", items)
        else:
            send(f"🧪 模擬：指定的 {len(ids)} 本目前都不能買（或不在列表第一頁）")
        return
    targets = load_targets()
    state = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {}

    if mode == "watch":
        newly = collect_checks(state)
        if newly:
            print(f"✅ 已購買：{newly}")
            if mark_false(newly):
                # 試算表已改成 FALSE，以後以試算表為準，不另外記
                state["_purchased"] = [u for u in state["_purchased"] if u not in newly]
                for u in newly:
                    targets.pop(u, None)  # 這一輪先跳過（CSV 可能還沒更新）
        add_to_sheet(collect_new_urls(state), state, targets)
        purchased = set(state["_purchased"]) & set(targets)  # 從試算表刪掉的就不再記
        state["_purchased"] = sorted(purchased)
        for u in purchased:
            targets.pop(u, None)

    urls = list(targets)
    print(f"試算表監控中 {len(urls)} 件商品（模式：{mode}）")
    buyable, unknown_alert = [], []

    for i, url in enumerate(urls):
        print(url)
        status, title = check(url)
        st = state.get(url, {})
        if title:
            st["title"] = title
        if status == "buyable":
            buyable.append((title or url, url, targets[url]))
        if status == "unknown":
            st["unknown"] = st.get("unknown", 0) + 1
            if st["unknown"] == 3:
                unknown_alert.append((title or url, url, MENTION))
        else:
            st["unknown"] = 0
        state[url] = st
        if i < len(urls) - 1:
            time.sleep(2)

    footer = "買到了就到試算表刪掉那一列（或把「監控」改成 FALSE），就不會再通知"
    if mode == "list":
        if buyable:
            send_list("🧪 測試：目前可以買的商品", buyable, footer)
        else:
            send(f"{MENTION} 🧪 測試：{len(urls)} 件商品目前都不能買".strip())
        print(f"可以買：{len(buyable)} 件")
        return

    reminders = {}
    for name, url, who in buyable:
        hint = "買到了就對這則訊息加上 ✅ 表情" if BOT_TOKEN else footer
        sent = send_item(f"🛒 可以買｜**{name}** {who}".rstrip() + f"\n<{url}>\n{hint}")
        if sent:
            reminders[url] = sent
    state["_reminders"] = reminders

    try:
        new_items = new_release_buyable(state)
    except Exception as e:  # 新刊巡察出錯不影響補貨通知
        print(f"新刊巡察出錯：{e!r}")
        new_items = []
    if new_items:
        send_list(f"🆕 {NEW_RELEASE_TITLE} 剛更新・可以買", new_items,
                  "想追蹤補貨就把網址貼到試算表")

    if unknown_alert:
        send_list("❓ 連續 3 次讀不到頁面，請手動看一下", unknown_alert)

    for old in ("_seen_new", "_seeded_searches", "_pending_new"):  # 舊版留下的紀錄
        state.pop(old, None)
    state = {u: s for u, s in state.items()
             if u.startswith("_") or (u in urls and (s.get("unknown") or u in reminders))}
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"可以買：{len(buyable)} 件（已通知）")


if __name__ == "__main__":
    main()
