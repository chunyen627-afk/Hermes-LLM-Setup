# RTX 5080 本機 AI 控制台備份

2026-12-12 的 Windows 單卡版本。此目錄獨立於同一倉庫的其他主機。保留模式切換、開機檢查、顯存保護、記憶體警告紀錄、挖礦監看及 35B 啟動程式。這份公開備份需要搭配本機的引擎與私人設定才能還原。

## 操作模式

| 模式 | 35B | 挖礦 |
|---|---|---|
| 日常 | 開，Hermes 優先 | 開 |
| 小型遊戲 | 關 | 開，讓出 GPU 排程優先權 |
| 大型遊戲／設計 | 關 | 關 |
| AI 專用 | 開 | 關 |
| 挖礦專用 | 關 | 開 |
| 省電靜音 | 關 | 關，並切換 Windows 省電方案 |

正常開機時，既有的 PearlAutoStart 排程延遲啟動，登入後的控制台等礦工就緒才載入模型。上次異常關機或無法判定開機狀態時，兩個入口都會暫停自動啟動。「全部停止」會留下持續停止標記。模型結束後不會自行恢復挖礦。手動啟動挖礦需要當次確認。

## 還原順序

1. 先備份目標機的設定。保持 `ai-console-local` 和 `Pearl-mining` 同層。使用含 Tkinter 的 Windows Python 環境，安裝 `requirements-console.txt` 的控制台相依套件。公開版改用控制台所在 Python 環境執行模型啟動器。
2. 在控制台資料夾複製四份 `*.example.json`，檔名移除 `.example`。填入 Basalt 專用 Python、引擎資料夾及模型檔的絕對路徑。此版對應 Basalt v0.7.2、Qwen4 35B A3B Q5、DFlash2、65,536 上下文、低推理與 8,192 輸出上限。`model.json` 只保留舊埠檢查需要的欄位。
3. 在已初始化的 Hermes 設定合併 `hermes-route.example.yaml` 的本機欄位，保留其他供應商與認證。埠號和模型 ID 要與控制台相同。啟動參數以 `run_model.py` 為準，專家快取 10 GiB，RAM 預留 4 GiB，VRAM 預留參數 2,560 MiB。顯存使用率達 95% 且模型待命滿 10 秒時可卸載，下一次請求再載入。此參數無法保證其他程式使用後的可用顯存。
4. 另行還原經此機驗證的挖礦環境，包含 `.venv`、pywin32、NVML、`logs`、`runtime`、`config.local.json` 和本機授權工具。SRBMiner 路徑改為該資料夾下的 `runtime/SRBMiner-MULTI.exe`。使用前核對機型、散熱與功耗設定，並將 `miner.example.json` 複製成 `miner.json`。勿直接套用其他主機的參數。
5. 在控制台目錄執行 `python -m unittest test_console` 驗證模擬切換。手動開啟 `console.py` 核對路徑與實際服務後，再視需要還原開機排程及登入捷徑。前者使用 `Pearl-mining/boot_start.ps1`，後者使用 `pythonw.exe` 執行 `console.py --login`。本目錄不會自行註冊排程。

相簿控制腳本和遠端監控分頁由本機另行提供。公開版使用回環位址及相簿預設埠，需依環境調整。完整私人版另存本機。這裡不含權重、執行檔、個人資料、金鑰、錢包、工作階段、捷徑、排程匯出檔、資料庫或日誌。
