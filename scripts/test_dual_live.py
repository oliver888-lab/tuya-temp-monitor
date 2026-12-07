#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一鍵實測與初始化雙軌連線：
1. 從塗鴉雲端拉取並備份 localKey 到 data/state.json
2. 被動監聽目前 Wi-Fi 的 UDP 6666/6667/7000 廣播，自動尋找溫度計內網 IP 與協定版本
3. 分別實測第一軌 (塗鴉雲端) 與第二軌 (模擬塗鴉失效 -> 廠內 Wi-Fi TCP 6668 直連)
4. 切回「auto (自動雙軌)」並儲存狀態
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import local_server as ls  # noqa: E402


def main():
    print("=== [步驟 1] 從塗鴉雲端備份 localKey ===")
    sync_res = ls.sync_local_keys_from_cloud(force=True)
    print(json.dumps(sync_res, ensure_ascii=False, indent=2))

    print("\n=== [步驟 2] 監聽目前 Wi-Fi UDP 6666/6667/7000 廣播 (6 秒) ===")
    found = ls.run_lan_scan(timeout_sec=6.0)
    print("掃描到的塗鴉裝置:", json.dumps(found, ensure_ascii=False, indent=2))

    print("\n=== [步驟 3] 實測第一軌：塗鴉雲端 ===")
    ls.STATE["dualMode"] = "cloud"
    ls.poll_once()
    for s in ls.build_dual_summary()["sensors"]:
        st = ls.STATE["sensors"].get(s["id"], {})
        print(f"  {s['lineName']}-{s['name']}: source={s['source']}, latest={st.get('latest')}, cloudErr={s['cloudError']}")

    print("\n=== [步驟 4] 實測第二軌：模擬塗鴉失效 → 廠內 Wi-Fi (TCP 6668) 直連 ===")
    ls.STATE["dualMode"] = "lan"
    ls.poll_once()
    for s in ls.build_dual_summary()["sensors"]:
        st = ls.STATE["sensors"].get(s["id"], {})
        print(f"  {s['lineName']}-{s['name']}: source={s['source']}, latest={st.get('latest')}, ip={s['lanIp']}, ver={s['lanVersion']}, lanErr={s['lanError']}")

    print("\n=== [步驟 5] 切回自動雙軌模式 (auto) 並存檔 ===")
    ls.STATE["dualMode"] = "auto"
    ls.save_state()
    print("完成！目前狀態:", json.dumps(ls.build_dual_summary(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
