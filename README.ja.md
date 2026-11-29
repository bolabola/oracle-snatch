[中文](README.md) | [繁體中文](README.zh-TW.md) | [English](README.en.md) | **日本語** | [한국어](README.ko.md)

# oracle-snatch

![GitHub stars](https://img.shields.io/github/stars/lucasforster1108-boop/oracle-snatch) ![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)

Oracle Cloud の公式 API に無料の ARM インスタンス（VM.Standard.A1.Flex）の申請を繰り返し送り、在庫が放出されたタイミングで API が許可するまで粘る、小さな Python ループスクリプトです。

## なぜ作ったか

人気リージョンでは A1.Flex の容量不足が頻発します。このスクリプトは OCI API を使って一定間隔で容量を確認します。

2026 年 10 月、私はこのループの粗い版を東京リージョンで数日間走らせました。ログは「在庫なし」の繰り返しで、間隔を攻めすぎて 429 のレート制限も何回か食らいました。それでも最後に 4 コア / 24 GB のマシンを確保できました。今はセルフホストしているサービスの大部分がその上で動き、請求は今日まで 0 のままです。このリポジトリは、そのループを整理し、設定を全部ファイルに外出ししたものです。

その後、この話を X に投稿したところ、31,885 回表示され、470 件ブックマークされました。「在庫なし」に苦しめられているのは私だけではなかったようです。

## 何をするか

- Oracle 公式 API（Python の `oci` SDK）だけを使います。コンソールの自動操作やブラウザの模倣はしません。
- リージョン内のすべての可用性ドメイン（AD）を巡回し、1 ラウンドにつき各 AD 1 回ずつ試します。東京は AD が 1 つだけですが、AD の多いリージョンの方が当選率は上がります。
- 「在庫なし」は「まだその時ではない」として扱い、少し待って次の AD、次のラウンドへ進みます。
- 429 に当たったら長めにバックオフします（デフォルト 300 秒）。レート制限に突っ込み続けると、制限が長引くだけです。
- OCI がサービス制限やクォータエラーを返した場合に停止します。
- OCI が作成を受け付けた時点で OCID を `snatched.json` に保存し、Bark に通知します。パブリック IP は後で OCI コンソールから確認できます。
- `BARK_DEVICE_KEY` で通知を有効にできます。IPv6 対応サブネットでは `ASSIGN_IPV6_IP` も設定できます。
- `--dry-run` は設定、イメージ、現在の割り当てを確認します。

しないこと：アカウント登録、VCN の作成、API キーの生成はしませんし、存在しない在庫を生み出すこともできません。ただ疲れを知らずに、あなたの代わりに聞き続けるだけです。

## インストールと使い方

Oracle Cloud アカウントと、API キーを設定した OCI 設定ファイル（`~/.oci/config`）が必要です。OCI CLI や SDK を使ったことがある人なら、すでに持っているファイルです。

サブネットの OCID も必要です。コンソールで Networking -> Virtual Cloud Networks -> 対象の VCN -> Subnets から取得します。パブリック IP が欲しいなら（欲しいはずです）パブリックサブネットを選んでください。

```bash
git clone https://github.com/bolabola/oracle-snatch.git
cd oracle-snatch
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

cp config.example.env config.env
# config.env に SUBNET_ID、SSH_PUBLIC_KEY_FILE、BARK_DEVICE_KEY を設定
python3 snatch.py --dry-run
python3 snatch.py
```

## 長期間走らせる

- 専用アカウント、systemd、状態復旧の手順は[英語の説明](README.en.md)を参照してください。

## ハマったポイント

- 合計上限は `A1_PLAN=payg` で 4 OCPU / 24 GB、`A1_PLAN=free` で 2 OCPU / 12 GB です。作成前に当月の計測済み使用量を取得し、月末までの A1 使用量を見積もります。
- ブートボリュームも無料ブロックストレージ合計 200 GB に含まれます。小さなサーバーなら 50 GB で十分です。「どうせ無料だから」と 200 を使い切らず、残りは 2 台目に回した方が得です。
- 在庫の放出は不定期で、真夜中も多いです。ループの意味はここにあります。朝 4 時に起きているのはスクリプトで、あなたである必要はありません。
- リトライ間隔を数秒まで縮めないでください。早く確保できることはなく、429 を食らってしばらく何も取れなくなります。

## ファイル

- `snatch.py`：ロジック全部、1 ファイル
- `config.example.env`：全設定項目、コメント付き
- `oracle-snatch.service`：systemd サービスのサンプル

## ライセンス

MIT
