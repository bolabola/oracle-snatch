[中文](README.md) | **繁體中文** | [English](README.en.md) | [日本語](README.ja.md) | [한국어](README.ko.md)

# oracle-snatch

![GitHub stars](https://img.shields.io/github/stars/lucasforster1108-boop/oracle-snatch) ![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)

一個小的 Python 迴圈指令碼：不停用甲骨文雲的官方介面申請免費 ARM 例項（VM.Standard.A1.Flex），直到哪次趕上放貨、介面點頭為止。

## 為什麼寫這個

熱門區域的 A1.Flex 經常顯示「Out of host capacity」。指令碼會透過 OCI API 定期檢查容量。

2026 年 10 月我用一個粗糙版本在東京區域跑了好幾天。日誌翻來覆去就是「沒貨」，中間還因為我把間隔設得太密、吃過幾次 429 限流。最後搶到了那臺 4 核 24 GB 的機器，我現在自託管的大部分服務都跑在它上面，到今天賬單還是 0。這個倉庫就是那個迴圈的整理版，配置都抽了出來。

後來我把這段經歷發到 X 上，帖子有 31,885 次瀏覽、470 人收藏——看來被「沒貨」折磨的人遠不止我一個。

## 它做什麼

- 只用甲骨文官方 API（Python 的 `oci` SDK），不搞控制檯自動化、不模擬瀏覽器。
- 輪詢你所在區域的每一個可用域（AD），每輪每個 AD 嘗試一次。東京只有一個 AD，多 AD 的區域中籤率會好一些。
- 「沒貨」就當「還沒到時候」：歇一會兒，下一個 AD，下一輪。
- 遇到 429 限流就長退避（預設 300 秒）。硬頂著 429 往前衝，只會讓限流賴著不走。
- OCI 回報服務限制或配額錯誤時會停止。
- OCI 接受建立請求後立即儲存執行個體 OCID 到 `snatched.json`，然後嘗試發送 Bark。可稍後到 OCI 控制台查詢公網 IP。
- 設定 `BARK_DEVICE_KEY` 啟用通知。支援 IPv6 的子網可用 `ASSIGN_IPV6_IP` 配置 IPv6。
- `--dry-run` 檢查設定、映像和目前配置量，無須建立執行個體。

它不做的事：不幫你註冊賬號、不建 VCN、不生成 API 金鑰，更變不出不存在的貨。它只是替你不知疲倦地問。

## 安裝與使用

需要一個甲骨文雲賬號，以及 OCI 的配置檔案（`~/.oci/config`，裡面配好 API 金鑰）。用過 OCI CLI 或 SDK 的人都有這個檔案。

還需要一個子網 OCID：控制檯裡 Networking -> Virtual Cloud Networks -> 你的 VCN -> Subnets。想要公網 IP 就選公有子網（你肯定想要）。

```bash
git clone https://github.com/bolabola/oracle-snatch.git
cd oracle-snatch
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

cp config.example.env config.env
# 編輯 config.env，設定 SUBNET_ID、SSH_PUBLIC_KEY_FILE 和 BARK_DEVICE_KEY
python3 snatch.py --dry-run
python3 snatch.py
```

## 長期執行

- 有關專用帳號、systemd 和狀態恢復，請參閱[主要部署說明](README.md)。

## 踩過的坑

- `A1_PLAN=payg` 的總上限為 4 OCPU / 24 GB，`A1_PLAN=free` 的總上限為 2 OCPU / 12 GB。請在 OCI Cost Analysis 查閱當月計費用量。
- 啟動盤也算在 200 GB 免費塊儲存總量裡。50 GB 對小伺服器足夠了，別因為「反正免費」預設拉滿 200，剩下的額度留給第二臺更划算。
- 放貨時間沒規律，經常在半夜。迴圈的意義就在這：凌晨 4 點它醒著，你不用。
- 別把重試間隔改成幾秒。你不會更快搶到，只會吃 429，然後接下來一陣子什麼都搶不到。

## 檔案

- `snatch.py`：全部邏輯，一個檔案
- `config.example.env`：所有配置項，帶註釋
- `oracle-snatch.service`：systemd 服務示例

## 授權

MIT
