# 成型產線溫控物聯網監控系統 — Tech Package（技術規格與部署包）

> **專案定位**：鞋廠成型產線（3 條線 × 3 工段 = 9 個感測點）低成本、零授權費、雲端＋廠內雙軌備援之即時溫控監控系統。  
> **核心特點**：兩週落地實測上線、零外部前端 CDN 依賴（內建 Canvas 2D 圖表引擎）、純 Python 3 零套件局域網直連（支援 Tuya v3.3/3.4/3.5）、現場實測驗證對比報告、預留 Wi-Fi RFID 刷卡切換鞋型溫度標準介面。

---

## 1. 系統總覽與雙軌架構（Dual-Track Architecture）

```
                   ┌───────────────────────────────────────────────┐
                   │        現場設備層（成型產線 A1 / A2 / A3）       │
                   │  • SNT957W-TDE Wi-Fi 外置探頭溫度計 × 9        │
                   │  • 榮士 IC-19FT-HTTP Wi-Fi TTS 語音讀卡機（選配）│
                   └──────────────┬──────────────────┬─────────────┘
                                  │                  │
               【第一軌：雲端主線】 │                  │ 【第二軌：廠內備援】
            (跨廠區/手機隨時看)    │                  │ (塗鴉過期/斷外網仍可跑)
                                  ▼                  ▼
                  ┌────────────────────┐    ┌───────────────────────┐
                  │ 塗鴉新加坡 IoT 雲端 │    │ 廠內 Wi-Fi 區網直連    │
                  │ openapi-sg.iotbing │    │ UDP 6666/6667/7000 掃描│
                  └─────────┬──────────┘    │ TCP 6668 (AES-ECB/GCM)│
                            │               └───────────┬───────────┘
                            ▼                           ▼
                  ┌────────────────────┐    ┌───────────────────────┐
                  │ Netlify Serverless │    │ local_server.py       │
                  │ • poll.mjs (1分排程)│◄──►│ • 自動備份 localKey    │
                  │ • Netlify Blobs    │自動│ • 雲端失效自動切廠內   │
                  │ • readings/preset  │補洞│ • 零外部套件 (Python3) │
                  └─────────┬──────────┘    └───────────┬───────────┘
                            │                           │
                            └─────────────┬─────────────┘
                                          ▼
                   ┌───────────────────────────────────────────────┐
                   │        單頁即時監控網頁（public/index.html）    │
                   │  • 內建 Canvas 2D 圖表引擎（完全免外部 CDN）     │
                   │  • 45~55°C 紅虛線 + 休息時段淺灰標註            │
                   │  • 異常提示列、日曆查 90 天歷史、鞋型配方、對比報告│
                   └───────────────────────────────────────────────┘
```

---

## 2. 現場製程規則與實測驗證（Field Validation）

| 規則項目 | 規格設定 | 說明 |
|---|---|---|
| **產線配置** | 3 線 × 3 點（入楦前烘箱、過膠、活化） | 定義於 `devices.json`，增減感測點不改程式碼 |
| **記錄時段** | 每日 `07:00 ~ 19:00`（UTC+7） | 夜間停機不浪費儲存空間，資料保留 **90 天** |
| **警示時段** | `07:30 ~ 11:20`、`12:30 ~ 18:30` | 午休與早晚暖機/收工時段自動排除低溫誤報，圖表標記極淺灰底 `(休息)` |
| **標準上下限** | 預設 `45.0 ~ 55.0 °C`（Y 軸固定 `20 ~ 65°C`） | 可依各產線目前生產「鞋型」動態修改或由 RFID 刷卡切換 |
| **推播防轟炸** | **嚴格 30 分鐘冷卻**，僅超出上下限觸發 | 避免溫度在 45°C 邊界來回跳動時重複洗版通知 |
| **實測驗證結論** | **`爐內溫度計 − 約 3～4 °C ≈ 大底實測溫度`** | 依 11/25～11/26 現場 EXERGEN/OPTEX 紅外線實測（53 筆有效樣本）；內建於網頁右上角「📊 對比報告」 |

---

## 3. 硬體清單（BOM）與通訊規格

| 設備 | 建議型號 / 規格 | 通訊方式 | 備註 |
|---|---|---|---|
| **烘箱外置探頭溫度計** | `SNT957W-TDE`（CBU Wi-Fi 模組，外接金屬探頭） | 2.4GHz Wi-Fi（塗鴉雲端 + 本地 TCP 6668 v3.3） | 資料點 `va_temperature` (DP `1`)，倍率 `÷ 10` |
| **Wi-Fi RFID 鞋型讀卡機** | 榮士 `IC-19FT-HTTP`（13.56MHz IC 卡 + TTS 語音） | 2.4GHz Wi-Fi HTTP POST/GET | 刷卡直連 `/api/preset?line=line2`，支援語音播報新鞋型 |
| **鞋型卡** | 13.56MHz M1 / F08 IC 白卡 | 非接觸感應 0~8cm | 貼上鞋型照片，出廠自帶唯一 UID，免寫卡 |
| **網路環境建議** | 企業 AP 獨立 2.4GHz IoT SSID（固定密碼） | WPA2-PSK，關閉 Client Isolation | 避免訪客/外網定期換密碼造成全部感測器重配網 |

---

## 4. 專案檔案結構

```text
tuya-temp-monitor/
├── TECH_PACKAGE.md            # 本文件（系統架構、BOM、API 與部署總覽）
├── PROJECT_BRIEF.md           # 專案背景與階段進度
├── HANDOFF.md                 # 詳細維運與交接紀錄
├── NETLIFY.md                 # Netlify 雲端部署步驟與環境變數表
├── devices.json               # 3 條產線 × 3 個感測點設定檔（填入 Device ID 即可）
├── .env.example               # 環境變數範本（正式金鑰放 .env，嚴禁入版控）
├── public/
│   └── index.html             # 單頁前端：內建零依賴 Canvas 圖表、對比報告、日曆查詢、鞋型/雙軌設定
├── local_server.py            # 本機雙軌伺服器（Python 3 零套件）：雲端主線 + 廠內 Wi-Fi 備援 + 自動補洞
├── server.js                  # Node.js 18+ 本機伺服器（零套件原版）
├── lib/
│   ├── tuya_lan.py            # 純 Python AES-128 (ECB/GCM) + UDP 掃描 + TCP 6668 (v3.3/3.4/3.5)
│   ├── tuya.js                # 塗鴉 OpenAPI 簽名、批次查詢、點放警報控制
│   ├── aggregate.js           # 每分鐘彙整、異常判斷、7 天降採樣
│   ├── config.js / store.js / mock.js
├── netlify/
│   ├── lib/cloud.mjs          # Netlify Blobs 儲存、工廠時段與異常規則
│   └── functions/
│       ├── poll.mjs           # 每分鐘排程取樣 + 嚴格 30 分鐘冷卻警報
│       ├── readings.mjs       # 溫度曲線 API（今日 / 昨日 / 本週 / 指定日期）
│       ├── preset.mjs         # 鞋型標準管理 + RFID 刷卡切換與 TTS 回應
│       ├── alarm.mjs          # 手動觸發/靜音 API
│       ├── probe.mjs          # 連線檢測與 localKey 匯出（需 ADMIN_KEY）
│       └── health.mjs         # 健康檢查
├── scripts/
│   ├── test_dual_live.py      # 雙軌實測腳本（備份 localKey + 掃描 LAN + 雙軌驗證）
│   ├── sync_from_netlify.py   # 從 Netlify 補拉歷史紀錄至本機
│   └── probe.js               # Node 版連線檢測
└── test/
    ├── test_tuya_lan.py       # Python 單元測試（NIST AES-ECB/GCM、v3.3/3.4/3.5、自動切換）
    └── aggregate.test.js      # Node 單元測試（彙整與異常規則）
```

---

## 5. API 介面速查

| 端點 | 方法 | 用途 |
|---|---|---|
| `/api/readings?range=today\|yesterday\|week` | GET | 取得溫度曲線、產線鞋型、上下限與異常清單 |
| `/api/readings?date=YYYY-MM-DD&line=line1` | GET | 查詢過去 90 天內指定日期的 `07:00~19:00` 曲線 |
| `/api/preset` | GET / POST | 設定產線鞋型與溫度上下限；接收榮士 RFID 刷卡卡號並回傳中文 TTS 語音 |
| `/api/alarm?sensor=line1-s3&action=beep\|mute` | GET | 遠端測試警報或強制靜音並進入 30 分鐘冷卻 |
| `/api/probe?key=<ADMIN_KEY>` | GET | 驗證塗鴉連線、溫度代碼、在線狀態與匯出 `localKey` |
| `/api/health` | GET | 系統與各感測點健康狀態檢查 |
| `/api/dual` *(僅 `local_server.py`)* | GET / POST | 雙軌模式切換（`auto`/`lan`/`cloud`）、備份 `localKey`、UDP 掃描廠內溫度計 |

---

## 6. 快速啟動與驗證

### A. 雲端部署（Netlify — 無需自備伺服器）
詳見 `NETLIFY.md`：
1. 推送至私有 GitHub repo，於 Netlify 匯入（`netlify.toml` 已配好）。
2. 設定環境變數：`TUYA_ACCESS_ID`、`TUYA_ACCESS_SECRET`、`TUYA_BASE_URL=https://openapi-sg.iotbing.com`、`ADMIN_KEY`。
3. 開啟 `/api/probe?key=<ADMIN_KEY>` 驗證連線與數值。

### B. 廠內雙軌主機（Windows / Mac — 僅需 Python 3，免裝套件）
```bash
cp .env.example .env           # 填入塗鴉金鑰（若全走廠內直連可改於網頁填入 localKey）
python3 test/test_tuya_lan.py  # 執行 5 項離線加密與雙軌切換單元測試
python3 local_server.py        # 啟動雙軌伺服器：http://localhost:3000
```
- **雙機熱備援建議**：可同時裝於 IE 電腦與現場電腦並錯開啟動，搭配自動補洞機制（啟動、休眠喚醒、每 10 分鐘自動從雲端補齊缺點），確保紀錄 100% 連續。

---

## 7. 安全與交接注意事項
- **本 Tech Package 不含任何真實密鑰**：`.env`、`data/state.json` 均已排除，交付或公開展示前無外洩風險。
- **塗鴉 IoT Core 試用期**：每 6 個月可於塗鴉開發者平台申請免費延期；已透過雙軌版預先備份 `localKey`，即使未來不再使用塗鴉雲端，廠內 Wi-Fi 直連依然永久免費運作。
