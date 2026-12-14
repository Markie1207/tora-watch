#!/usr/bin/env python3
"""
とらのあな 補貨監控（GitHub Actions 版）
讀 Google Sheet 的商品網址 → 判斷能不能買 → Discord @你，列出可以買的商品名＋網址

判斷：讀頁面內建的商品資料 availability
      InStock = 可以買（現貨、預約都算）；SoldOut = 不能買
      （沒有這筆資料時，改看主按鈕：購入/予約 = 可以買，再販希望 = 不能買）

用法：
  python check.py watch   正式巡察：只通知「這次新變成可以買」的商品（排程用）
  python check.py list    測試：列出目前所有可以買的商品（不看之前是否通知過）
"""
import csv
import io
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

WEBHOOK = os.environ["DISCORD_WEBHOOK"]
MENTION = os.environ.get("DISCORD_MENTION", "")
SHEET_CSV_URL = os.environ["SHEET_CSV_URL"]
STATE_PATH = Path(__file__).with_name("state.json")

ITEM_RE = re.compile(r"https?://ec\.toranoana\.jp/[\w-]+/ec/item/\d+/?")
SOLDOUT_MARK = "再入荷を通知する"
AVAIL_RE = re.compile(r'"availability"\s*:\s*"https?://schema\.org/(\w+)"')
NOT_BUYABLE = {"SoldOut", "OutOfStock", "Discontinued"}
SALE_KIND_RE = re.compile(r'data-sale-kind="(\w+)"')
BUYABLE_KINDS = {"stock", "stockSet", "reserve", "order"}
ENABLE_HEADERS = {"監控", "啟用", "enabled"}
TRUE_VALUES = {"true", "1", "是", "y", "yes", "v", "✓", "○", "on"}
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

    urls = []
    for row in rows[1:]:
        url = next((m.group(0) for c in row if (m := ITEM_RE.search(c))), None)
        if not url:
            continue
        if enable_col is not None and enable_col < len(row):
            v = row[enable_col].strip().lower()
            if v and v not in TRUE_VALUES:
                continue
        url = url.split("?")[0].rstrip("/") + "/"
        if url not in urls:
            urls.append(url)
    return urls


def check(url):
    """回傳 (status, 商品名)；status = buyable / soldout / unknown"""
    try:
        r = requests.get(url, headers=HEADERS, cookies={"adflg": "0"}, timeout=30)
    except requests.RequestException as e:
        print(f"  連線失敗：{e}")
        return "unknown", ""
    m = re.search(r"<title>([^<]*)</title>", r.text)
    title = m.group(1).split(" - ")[0].strip() if m else ""
    if r.status_code != 200 or not title:
        print(f"  HTTP {r.status_code}｜{title}｜讀不到頁面")
        return "unknown", title

    # 1. 頁面內建的結構化資料（最可靠）：InStock = 可以買（現貨、預約都是），SoldOut = 不能買
    m = AVAIL_RE.search(r.text)
    if m:
        avail = m.group(1)
        status = "soldout" if avail in NOT_BUYABLE else "buyable"
        print(f"  HTTP 200｜{title}｜availability={avail} → {status}")
        return status, title

    # 2. 備用：看主按鈕種類（stock/reserve/order = 可以買，resale = 再販希望 = 不能買）
    kinds = set(SALE_KIND_RE.findall(r.text))
    if kinds & BUYABLE_KINDS:
        status = "buyable"
    elif "resale" in kinds or SOLDOUT_MARK in r.text:
        status = "soldout"
    else:
        status = "unknown"
    print(f"  HTTP 200｜{title}｜sale-kind={sorted(kinds)} → {status}")
    return status, title


def send(text):
    r = requests.post(WEBHOOK, json={"content": text}, timeout=15)
    if r.status_code >= 300:
        print(f"Discord 失敗：{r.status_code} {r.text}")


def send_list(title, items):
    msg = f"{MENTION} {title}（{len(items)} 件）".strip()
    for i, (name, url) in enumerate(items, 1):
        line = f"{i}. **{name}**\n<{url}>"
        if len(msg) + len(line) + 1 > 1900:
            send(msg)
            msg = "（續）"
        msg += "\n" + line
    send(msg)


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "watch"
    urls = load_targets()
    print(f"試算表共 {len(urls)} 件商品（模式：{mode}）")

    state = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {}
    buyable_now, newly_buyable, unknown_alert = [], [], []

    for i, url in enumerate(urls):
        print(url)
        status, title = check(url)
        name = title or url
        st = state.get(url, {})
        if status == "buyable":
            buyable_now.append((name, url))
            if st.get("status") != "buyable":
                newly_buyable.append((name, url))
        if status == "unknown":
            st["unknown"] = st.get("unknown", 0) + 1
            if st["unknown"] == 3:
                unknown_alert.append((name, url))
        else:
            st["unknown"] = 0
            st["status"] = status
        state[url] = st
        if i < len(urls) - 1:
            time.sleep(2)

    if mode == "list":
        if buyable_now:
            send_list("🧪 測試：目前可以買的商品", buyable_now)
        else:
            send(f"{MENTION} 🧪 測試：{len(urls)} 件商品目前都不能買".strip())
    else:
        if newly_buyable:
            send_list("🛒 とらのあな 可以買了", newly_buyable)
        if unknown_alert:
            send_list("❓ 連續 3 次讀不到頁面，請手動看一下", unknown_alert)
        state = {u: s for u, s in state.items() if u in urls}
        STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"可以買：{len(buyable_now)} 件｜新變成可以買：{len(newly_buyable)} 件")


if __name__ == "__main__":
    main()
