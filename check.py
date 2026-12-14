#!/usr/bin/env python3
"""
とらのあな 補貨監控（GitHub Actions 版）

每次巡察：讀 Google Sheet 的商品網址 → 判斷能不能買 → 只要有可以買的，就在 Discord @你 列出來
買到之後：到試算表刪掉那一列，或把「監控」改成 FALSE，就不會再通知
要 @ 誰：試算表「TAG」欄填 Discord 使用者 ID（多人用逗號或空白隔開）；空白 = 用預設的 DISCORD_MENTION

判斷：讀頁面內建的商品資料 availability
      InStock = 可以買（現貨、預約都算）；其他值（SoldOut、受付開始前…）= 不能買
      （沒有這筆資料時，改看主按鈕：購入/予約 = 可以買，再販希望 = 不能買）

用法：
  python check.py watch   正式巡察（排程用）
  python check.py list    測試用，訊息標題不同，不改紀錄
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
AVAIL_RE = re.compile(r'"availability"\s*:\s*"https?://schema\.org/(\w+)"')
# 只有這些值算「可以買」；其他（SoldOut、OutOfStock、PreOrder、PreSale…）一律不能買
BUYABLE_AVAIL = {"InStock", "LimitedAvailability", "OnlineOnly"}
SALE_KIND_RE = re.compile(r'data-sale-kind="(\w+)"')
BUYABLE_KINDS = {"stock", "stockSet", "reserve", "order"}
SOLDOUT_MARK = "再入荷を通知する"
ENABLE_HEADERS = {"監控", "啟用", "enabled"}
TAG_HEADERS = {"tag", "通知", "標記", "@", "mention"}
OFF_VALUES = {"false", "0", "否", "n", "no", "off", "x", "已購買"}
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
    title = m.group(1).split(" - ")[0].strip() if m else ""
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


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "watch"
    targets = load_targets()
    urls = list(targets)
    print(f"試算表監控中 {len(urls)} 件商品（模式：{mode}）")

    state = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {}
    buyable, unknown_alert = [], []

    for i, url in enumerate(urls):
        print(url)
        status, title = check(url)
        st = state.get(url, {})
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

    if buyable:
        send_list("🛒 とらのあな 可以買", buyable, footer)
    if unknown_alert:
        send_list("❓ 連續 3 次讀不到頁面，請手動看一下", unknown_alert)

    state = {u: s for u, s in state.items() if u in urls and s.get("unknown")}
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"可以買：{len(buyable)} 件（已通知）")


if __name__ == "__main__":
    main()
