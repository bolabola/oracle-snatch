**中文** | [繁體中文](README.zh-TW.md) | [English](README.en.md) | [日本語](README.ja.md) | [한국어](README.ko.md)

# oracle-snatch

![GitHub stars](https://img.shields.io/github/stars/lucasforster1108-boop/oracle-snatch) ![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)

一个小的 Python 循环脚本：不停用甲骨文云的官方接口申请免费 ARM 实例（VM.Standard.A1.Flex），直到哪次赶上放货、接口点头为止。

## 为什么写这个

热门区域的 A1.Flex 经常显示「Out of host capacity」。这个脚本会通过 OCI API 定期检查容量。

2026 年 10 月我用一个粗糙版本在东京区域跑了好几天。日志翻来覆去就是「没货」，中间还因为我把间隔设得太密、吃过几次 429 限流。最后抢到了那台 4 核 24 GB 的机器，我现在自托管的大部分服务都跑在它上面，到今天账单还是 0。这个仓库就是那个循环的整理版，配置都抽了出来。

后来我把这段经历发到 X 上，帖子有 31,885 次浏览、470 人收藏——看来被「没货」折磨的人远不止我一个。

## 它做什么

- 只用甲骨文官方 API（Python 的 `oci` SDK），不搞控制台自动化、不模拟浏览器。
- 轮询你所在区域的每一个可用域（AD），每轮每个 AD 尝试一次。东京只有一个 AD，多 AD 的区域中签率会好一些。
- 「没货」就当「还没到时候」：歇一会儿，下一个 AD，下一轮。
- OCI 的读取检查和创建请求遇到 429 时默认等待 300 秒。读取检查遇到暂时的网络或服务故障也会有限重试。
- 检查实例配额和当前分配量。OCI 拒绝配额不足的请求时，脚本会停止。
- OCI 接受创建请求后，立即把实例 OCID 写进 `snatched.json`，并尝试发送 Bark。通知可能显示 `PROVISIONING`，此时可以在控制台查看进度和公网 IP。
- 设置 `BARK_DEVICE_KEY` 启用通知。IPv6 子网仍可通过 `ASSIGN_IPV6_IP` 分配 IPv6 地址。
- `--dry-run` 会检查配置、镜像、当前分配量和预计的本月 A1 用量。

它不做的事：不帮你注册账号、不建 VCN、不生成 API 密钥，更变不出不存在的货。它只是替你不知疲倦地问。

## 安装与使用

需要一个甲骨文云账号，以及 OCI 的配置文件（`~/.oci/config`，里面配好 API 密钥）。用过 OCI CLI 或 SDK 的人都有这个文件。

还需要一个子网 OCID：控制台里 Networking -> Virtual Cloud Networks -> 你的 VCN -> Subnets。想要公网 IP 就选公有子网（你肯定想要）。

```bash
git clone https://github.com/bolabola/oracle-snatch.git
cd oracle-snatch
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

cp config.example.env config.env
# 编辑 config.env：设置 SUBNET_ID、SSH_PUBLIC_KEY_FILE 和 BARK_DEVICE_KEY
python3 snatch.py --dry-run
python3 snatch.py
```

## 长期运行与安全设置

使用 CPython 3.11 到 3.14。手动运行时保留同一个状态文件，并只运行一份脚本。若日志提示创建结果不明，先看 OCI Audit 和 Instances。确认原请求未创建实例后，备份原状态文件，并使用新的 `STATE_FILE` 或在保留已有实例记录的前提下把 `pending` 设为 `null`。如果已有实例，保留状态再重跑，脚本会按标签核对。Bark 遇到临时错误最多再试三次，分别等待 5、15、30 秒。如果仍然失败，保留通知并返回退出码 `2`。OCI 读取重试耗尽会返回 `75`。systemd 示例会在这两种情况下等待 120 秒后重启，并限制两小时内最多启动四次。已记录的实例会继续计入目标。

systemd 示例使用专用 Linux 用户 `oracle-snatch` 和 journald。把代码和虚拟环境放在 `/opt/oracle-snatch`，由管理员持有。先创建专用系统用户，在 `/etc/oracle-snatch` 中放置配置、公钥和 OCI 签名密钥。配置与密钥可用 `root:oracle-snatch` 和 `0640`，目录可用 `0750`。在 `config.env` 和 OCI 配置的 `key_file` 中填写绝对路径。

```bash
sudo install -m 0644 oracle-snatch.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now oracle-snatch
sudo journalctl -u oracle-snatch -f
```

## 踩过的坑

- `A1_PLAN=payg` 对应 4 OCPU / 24 GB，`A1_PLAN=free` 对应 2 OCPU / 12 GB。多台实例共享额度。已有配置在 PAYG 账户上继续使用 4C24G 时，需要补上 `A1_PLAN=payg`。
- 脚本检查当前 A1 和存储分配量，读取本月已计量的 A1 用量，并按现有和计划实例持续运行到月底估算用量。PAYG 的月度额度是 3,000 OCPU 小时和 18,000 GB·小时。OCI 计量可能延迟 48 小时，最近停掉或删除的实例可能尚未出现在报表中。这项检查用于降低超额风险。
- 为脚本创建专用的低权限 OCI API 用户。实例创建及其所需网络、镜像和卷权限限制在目标 compartment 与所需资源，另给用户组 `Allow group OracleSnatch to read resource-availability in tenancy` 和 `Allow group OracleSnatch to read usage-report in tenancy`，供脚本查询账户级分配量和月度用量。[Oracle 用量 API 权限](https://docs.oracle.com/en-us/iaas/Content/Billing/Concepts/costanalysisoverview.htm)
- 启动盘也算在 200 GB 免费块存储总量里。50 GB 对小服务器足够了，别因为「反正免费」默认拉满 200，剩下的额度留给第二台更划算。
- 放货时间没规律，经常在半夜。循环的意义就在这：凌晨 4 点它醒着，你不用。
- 别把重试间隔改成几秒。你不会更快抢到，只会吃 429，然后接下来一阵子什么都抢不到。

## 文件

- `snatch.py`：全部逻辑，一个文件
- `config.example.env`：所有配置项，带注释
- `oracle-snatch.service`：systemd 服务示例

## 授权

MIT
