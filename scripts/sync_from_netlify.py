#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
從 Netlify 雲端 (https://sgv-temp-morniter.netlify.app) 拉取歷史溫度紀錄，
並合併補齊到本機 data/state.json (不覆蓋本機已有的設定與 localKey)。
"""
import datetime
import json
import os
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_FILE = os.path.join(ROOT, "data", "state.json")
BASE_URL = "https://sgv-temp-morniter.netlify.app"


def fetch_day(date_str):
    url = f"{BASE_URL}/api/readings?date={date_str}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main():
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
    else:
        state = {}
    state.setdefault("days", {})

    # 拉取從 2026-11-19 上線日到今天 (UTC+7) 的全部歷史紀錄
    tz = datetime.timezone(datetime.timedelta(hours=7))
    today = datetime.datetime.now(tz).date()
    start = datetime.date(2026, 11, 19)
    cur = start
    total_added = 0
    days_with_data = 0

    while cur <= today:
        ds = cur.strftime("%Y-%m-%d")
        try:
            data = fetch_day(ds)
        except Exception as err:
            print(f"{ds}: 略過 ({err})")
            cur += datetime.timedelta(days=1)
            continue

        day_added = 0
        for line in data.get("lines", []):
            for s in line.get("sensors", []):
                sid = s["id"]
                pts = s.get("points") or []
                if not pts:
                    continue
                for p in pts:
                    # 依 UTC 日期分桶，與 local_server.py 一致
                    utc_day = datetime.datetime.fromtimestamp(p[0] / 1000, tz=datetime.timezone.utc).strftime("%Y-%m-%d")
                    bucket = state["days"].setdefault(utc_day, {})
                    rows = bucket.setdefault(sid, [])
                    # 用 dict 依時間戳去重合併 (若已有相同分鐘則保留較完整的點)
                    by_t = {r[0]: r for r in rows}
                    if p[0] not in by_t:
                        by_t[p[0]] = [p[0], p[1], p[2], p[3], p[4]]
                        day_added += 1
                    bucket[sid] = sorted(by_t.values(), key=lambda x: x[0])
        if day_added:
            days_with_data += 1
            total_added += day_added
            print(f"{ds}: 補回 {day_added} 筆點位")
        cur += datetime.timedelta(days=1)

    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)
    print(f"=== 同步完成！共補回 {days_with_data} 天、{total_added} 筆歷史溫度點 ===")


if __name__ == "__main__":
    main()
