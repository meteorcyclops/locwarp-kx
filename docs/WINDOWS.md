# LocWarp 客製版：Windows 使用說明

這個版本把 macOS 客製版的功能帶到 Windows：經 Wi-Fi 對 iPhone 送 GPS、路線循環，以及實驗性的經 Wi-Fi 換花助手。

## 和 macOS 版一致的部分

- Wi-Fi 與 USB 的 iOS 17+ 通道都走 pymobiledevice3 的 userspace 通道，每支 iPhone 一個獨立 Wi-Fi worker（與 macOS 同一套程式與防護）。Windows 上的內部 relay 改用 loopback TCP，不需要 wintun 驅動。
- 地圖、瞬移、路線、書籤、導航、手機網頁控制、系統診斷。

## 換花助手（Windows，實驗性）

- 文字辨識改用 Windows 內建 OCR（Windows.Media.Ocr），在換花程序內執行，輸出格式與 macOS 的 Swift/Vision helper 相同（`scripts/petal_ocr_windows.py`）。需要 Windows 的「中文（繁體）」光學字元辨識：設定 → 時間與語言 → 語言 → 新增「中文（繁體，台灣）」，選用功能勾「光學字元辨識」。缺少時換花面板會提示 `ocr_language_missing`。
- Windows OCR 不提供逐行信心分數，結果一律記為 1.0；數字徽章等仍需符合原本的精確格式，但 macOS 會因低信心拒絕的讀值在 Windows 不會被拒絕。
- 點按與截圖沿用 Wi-Fi worker 的同一條通道：macOS 是 0700 目錄內的 unix socket，Windows 改為只聽 127.0.0.1 的兩個 TCP relay，每條連線必須先送出 worker 隨機產生的 32 bytes token（`core/loopback_relay.py`）。token 只經由子程序環境變數傳給換花程序，不出現在指令列或公開狀態。
- 目前只支援經 Wi-Fi worker 換花；Windows 的 USB 換花（macOS 用系統 remoted 通道）尚未支援。
- 手機上的換花控制程式（WebDriverAgent runner）要自行用 Xcode 建置與簽章，免費帳號每 7 天到期；Windows 版沒有一鍵重簽（面板會顯示 `mac_required`）。
- 換花助手目前只認一支指定的 iPhone，UDID 與控制程式 bundle ID 寫在程式常數裡，使用前要改成自己的（見 README「客製版說明」）。

## Windows 版目前沒有的功能

- 找大菇。
- GPS 螢幕監看（需 macOS 螢幕擷取）。
- 步數編輯器／換花控制程式一鍵重簽（需 Xcode）。

## 安裝與第一次連線

1. 安裝 Microsoft Store 的「Apple Devices」（建議；或桌面版 iTunes，擇一，見 README「Windows 需求」）。
2. 從 GitHub Actions「Windows build」下載 `LocWarp-Windows-<commit>` artifact，解壓後執行安裝檔。安裝檔未簽章，Windows SmartScreen 會提示，選「其他資訊 → 仍要執行」。程式啟動會要求系統管理員權限（沿用原版設定，供手機網頁的防火牆規則使用）。
3. 第一次用 USB 線接 iPhone、解鎖並信任這台電腦。
4. USB 插著時，到「連線 → 進階工具（IP、配對、DDI）」按「重新配對」，手機跳出信任就按「信任」。這會建立 Wi-Fi 需要的 RemotePairing 配對記錄。
5. iPhone 與電腦在同一個網段後，**拔掉 USB**，再按手機卡片的「切換成 Wi-Fi」或用「進階手動工具」連線。
6. 用 Wi-Fi 時，把 iPhone「自動鎖定」設為「永不」；螢幕熄滅會讓 Wi-Fi 通道中斷。

### 實機常見狀況

- **USB 一直連線逾時、手機也不跳「信任」**：確認裝的是 Apple Devices（或新版 iTunes）。舊版 Apple Mobile Device Support 搭配 Windows Update 的新版 Apple USB 驅動會連不上。
- **USB 插著時切不到 Wi-Fi（`usb_preferred`）**：這是刻意的設計，USB 連著時不讓 Wi-Fi 接管同一支手機；先拔線再切換。
- **自動探索找不到手機**（網路設定檔為「公用」或有第三方防火牆時常見）：用 Bonjour 查出手機的 RemotePairing 埠，再在「進階手動工具」填 IP 與 Port 後按 Start WiFi Tunnel：

  ```powershell
  dns-sd -B _remotepairing._tcp
  dns-sd -L "<上一步看到的 Instance Name>" _remotepairing._tcp local
  ```

  手機重開或換網路後，IP 與埠會變。
- **iPhone 重開機後送 GPS 失敗**：Developer Disk Image 需要重新掛載。USB 接著時可在「進階工具」按「掛載 DDI」；本機需要有 `~\.pymobiledevice3\Xcode_iOS_DDI_Personalized` 快取。

## 在 Windows 上繼續開發

以下在 PowerShell 執行。

1. 取得程式碼：

   ```powershell
   git config --global core.autocrlf false
   git clone https://github.com/meteorcyclops/locwarp-kx.git locwarp
   cd locwarp
   ```

   第一行關掉 Windows 預設的 CRLF 換行轉換：部分前端測試比對原始碼文字的 `\n`，CRLF 會讓它們失敗（CI 也這樣設定）。若不想改全域設定，可在 clone 後於 repo 內執行 `git config core.autocrlf false` 再重新 checkout。

2. 後端環境（Python 3.13，需支援 TLS-PSK；Windows 會自動多裝 winrt OCR 套件）：

   ```powershell
   py -3.13 -m venv .venv
   .venv\Scripts\python -m pip install -r backend\requirements.txt "pyinstaller==6.21.0"
   ```

   `requirements.txt` 鎖定 `srptools==1.0.1`：2.0.0 會讓 Wi-Fi「重新配對」永遠失敗（`tests/test_srptools_pairing_compat.py`）。

3. 前端環境（Node 24.14.1）：

   ```powershell
   cd frontend
   npm ci
   cd ..
   ```

4. 繁體中文 OCR：設定 → 時間與語言 → 語言 → 新增「中文（繁體，台灣）」→ 勾「光學字元辨識」。用系統管理員 PowerShell 也可：

   ```powershell
   Add-WindowsCapability -Online -Name "Language.OCR~~~zh-TW~0.0.1.0"
   ```

5. 測試（隔離資料與 log，不碰正式 `~\.locwarp`）：

   ```powershell
   $t = Join-Path $env:TEMP ("locwarp-tests-" + [guid]::NewGuid())
   cd backend
   $env:LOCWARP_DATA_DIR = "$t\data"; $env:LOCWARP_LOG_DIR = "$t\logs"; $env:PYTHONUTF8 = "1"
   ..\.venv\Scripts\python -m unittest discover -s tests -p "test_petal_ocr_windows.py" -v
   ..\.venv\Scripts\python -m unittest discover -s tests
   cd ..\frontend
   npm test
   npm run build
   ```

   `test_petal_ocr_windows.py` 的 `RealWindowsOcrTests` 會實際用 Windows OCR 讀中文與數字，並印出 `OCR matrix` 各辨識策略的結果；設 `$env:LOCWARP_REQUIRE_WINDOWS_OCR = "1"` 時缺 OCR 會直接失敗而不是 skip。部分測試依賴作者本機的私有測試資料，不存在時會自動 skip。

6. 打包：推到 `main` 由 GitHub Actions 建置（見下方「建置」），或在本機依 workflow 步驟執行 PyInstaller 與 `npx electron-builder --win nsis --x64 --publish never`。

7. 不要在文件、測試或 log 寫入 token、裝置識別碼、座標或私人截圖。

## 建置

- `.github/workflows/windows-build.yml`：推到 `main` 或手動觸發。流程為 Python 3.13（檢查 TLS-PSK）→ 安裝繁體中文 OCR → 後端全測試（含真實中文 OCR） → PyInstaller → 凍結 worker self-test（含打包後 Windows OCR 可用）→ 前端測試與建置 → NSIS 安裝檔 artifact（保留 14 天）。
- 舊的 `build-installer.bat` 是原版流程，沒有上述版本鎖定與測試，請改用 workflow。
