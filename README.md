# Muse 微信 ClawBot 接入包（`muse-weixin-bridge`）

把单个 Meta Muse agent（云端电脑）接入个人微信的 **微信 ClawBot**（腾讯官方 iLink Bot HTTP 协议，对应开源插件 `@tencent-weixin/openclaw-weixin` v2.4.10）。

具备与 `muse-telegram-hub` 同等的私聊全套能力（去除群聊逻辑），且目录、锁、状态文件完全独立，可与 Telegram 值守在同一台 Muse 云端电脑上并行运行、互不冲突。

## 微信 ClawBot 规则与边界

在部署前先了解微信官方 ClawBot 的几条硬规则：

| 规则项 | 说明 |
| --- | --- |
| **仅支持私聊** | 微信 ClawBot 是一对一私聊入口，不支持拉群。 |
| **24 小时回复窗口** | 你给 ClawBot 发消息后，它只能在 **24 小时内** 回复你；回复必须原样携带该会话最新的 `context_token`（脚本自动管理），无法超时主动冷推送。 |
| **单端独占轮询** | 同一个 ClawBot `bot_token` **不要同时在两台设备**（如本机 OpenClaw + 云端 Muse）上轮询 `getupdates`，否则游标会互相顶掉。建议点击微信「连接新的 OpenClaw」扫码为 Muse 生成独立凭据，或停用旧端轮询。 |
| **Token 过期保护（`-14`）** | 若 token 失效或被重新扫码顶掉，服务端返回 `errcode = -14`；脚本会自动暂停 1 小时并通知你在 Muse 对话里重新扫码，不会死循环刷接口。 |
| **附件收发（AES-128-ECB 加密 CDN）** | **入站**支持图片、常见文件（Excel/PDF/Word/ZIP 等）、视频、语音（支持读取微信自带语音转文字 `voice_item.text` + 下载解密 `.silk`）及引用消息附件（含新版仅 `svr_id` 引用查表还原）；**出站**支持文字（自动过滤不兼容 Markdown）、图片、文件、视频。原生机器人语音气泡微信端支持不稳定，需发音频时通过 `send-file` 发送 `.mp3` / `.m4a` 文件即可直接播放。 |

## 仓库结构

| 文件 | 作用 |
| --- | --- |
| `connector/connector.yaml` & `connector/CONNECTOR.md` | Muse 自定义连接器 `custom.weixin-clawbot` 描述与说明。 |
| `connector/bin/wx.py` | iLink Bot 协议封装（`getupdates`、`sendmessage`、`getuploadurl`、`getconfig`、`sendtyping`、CDN 加密上传/解密下载、微信 Markdown 过滤），走 Muse `bearer_header` 动态凭据代理，token 不落盘。 |
| `connector/bin/wx_crypto.py` | AES-128-ECB + PKCS7 加解密与双格式 `aes_key` 解析；自动优先使用 `cryptography` / `pycryptodome` / `openssl` CLI，内置纯 Python 兜底，**零 pip 依赖**。 |
| `relay/fetch.py` | 单次补漏拉取（与 `poller.lock` 协同绝不双拉、跑完自动保活后台 `poller.py`）、附件自动下载解密、引用消息还原、脚本记账（`claims.json` + `handled.txt`）、**32K 双向大上下文**（默认 40 条 / 单条 1000 字 / 总计 32K，同批增量去重）与 14 天媒体自动清理。 |
| `relay/poller.py` | **独立常驻后台长轮询守护进程**（独占 `poller.lock`）：持续维持 35 秒 `getupdates` 长轮询，彻底解耦消息拉取与 Agent 回复/生图/切分片周期，消除「暂时无法连接 OpenClaw」断联；内置原地退避重试、`errcode=-14` 熔断、临界区保护优雅 `SIGTERM` 交接，并提供 `status` / `ensure` / `stop` 诊断子命令。 |
| `relay/watch.py` | 值守切片与确定性监督检查：`--check` 用真实 `flock(watch.lock)` 探活（0 秒心跳盲区）并顺手保活 `poller.py`；切片模式下 0.2 秒内拾取 `poller.py` 写入的新消息、记录精准派单时间戳（`dispatch_times.json`）、同班连续追问自动裁剪重复长上下文提速，并在 `poller.py` 不可用时自动降级为带原地重试的内联轮询。 |
| `relay/inbox.py` | 唯一结案入口：`reply`（自动带 `context_token` + 分段 + 记入双向历史）、`send-media`（发图/文件/视频并可选直接结案）、`close`、`skip`（主人消息拒绝 skip）、`list`、`stats`（同时统计首次/最终回复 P50/P90/max、三段耗时拆解与 `--slow-only` 慢轮定位，并写入可读流水 `turns.log`）、`history`（默认 80 条 / 64K 按需深查）。 |
| `relay/typing_keeper.py` | 后台保持微信「对方正在输入…」（自动调 `getconfig` 缓存 `typing_ticket`，结案后发 `status=2` 取消输入状态）。 |
| `relay/stuck_watchdog.py` | 默认 150 秒（可配 `watchdog_threshold_secs`）未结案时自动携带 `context_token` 发送一条 Muse 确认卡提醒。 |
| `relay/watch-task-weixin.md` | Muse 5 分钟定时任务值守指令模板（确定性 `watch.py --check` 入口、35 分钟无缝接班 / 50 分钟任期上限、身份与记忆只读加载、附件查看指引、24h 窗口说明）。 |
| `tools/wx_login.py` | 独立扫码登录工具（Python 3 标准库零依赖，完整支持 `need_verifycode` 配对码与 `scaned_but_redirect` 区域重定向），在自己电脑上跑一次即可拿到 `bot_token` 和 `ilink_user_id`。 |
| `tests/test_weixin_bridge.py` | 全离线本地测试（不联网、不依赖 Muse 运行时）。 |

## 部署步骤

### 第 1 步：在本机电脑扫码获取 ClawBot 凭据

1. 如果你本机还在跑其他轮询同一个 ClawBot 的程序（例如 OpenClaw 里的旧微信账号），先停掉旧连接或准备在微信里点「**连接新的 OpenClaw**」。
2. 在本机终端运行扫码脚本（不要把输出发在聊天里）：

```bash
python3 tools/wx_login.py
```

3. 用手机微信扫描二维码（若手机显示 4 位配对数字，按终端提示输入即可），确认连接后会打印：
   - `ilink_bot_id`
   - `ilink_user_id`（你的个人微信 iLink ID，形如 `xxx@im.wechat`，用于写入白名单）
   - `base_url`（通常为 `https://ilinkai.weixin.qq.com`）
   - `bot_token`（**只填进第 2 步 Muse 生成的安全页面，绝不发在聊天里**）

### 第 2 步：在 Muse 对话里部署连接器与定时任务

把下面部署指令（替换 `{{…}}`）发给你的 Muse：

```text
请帮我部署微信 ClawBot 连接器，让我可以在微信私聊里和你收发消息、图片、文件和视频。
仓库地址：https://github.com/mf19880118/muse-weixin-bridge （只读拉取，绝对不要往里 push，也不要把任何身份、记忆或 local.json 写进仓库）。

我的微信 ilink_user_id：{{你的ilink_user_id}}
接入地址 base_url：{{扫码返回的base_url，默认 https://ilinkai.weixin.qq.com}}
称呼：你是「{{称呼}}」，叫我「{{主人称呼}}」。

步骤：
1. 登记凭据：provider "weixin-clawbot"，auth_scheme "api_key"，placement "bearer_header"，api_hosts ["ilinkai.weixin.qq.com"]（如果上面 base_url 的域名不是 ilinkai.weixin.qq.com，把那个域名也加进 api_hosts）。把生成的安全页面链接给我，我去填 bot_token，不要让我把 token 发在聊天里。
2. 放文件（与现有 Telegram 目录完全独立，不要动 telegram-relay）：
   - connector/ 下的 connector.yaml、CONNECTOR.md、bin/wx.py、bin/wx_crypto.py 放到 ~/workspace/custom-connectors/custom.weixin-clawbot/（保持 bin/ 子目录）；
   - relay/ 下的 fetch.py、poller.py、watch.py、inbox.py、typing_keeper.py、stuck_watchdog.py 放到 ~/workspace/weixin-relay/。
3. 在 ~/workspace/weixin-relay/ 建 local.json：
   {"owner_ids": ["{{你的ilink_user_id}}"], "base_url": "{{base_url}}", "bot_name": "{{称呼}}"}
4. 我填完安全页凭据后，运行 python3 ~/workspace/custom-connectors/custom.weixin-clawbot/bin/wx.py ping，确认 ok 为 true 且 stale_token 为 false；然后运行 python3 ~/workspace/weixin-relay/poller.py ensure && python3 ~/workspace/weixin-relay/poller.py status 确认后台长轮询已在线。
5. 用仓库的 relay/watch-task-weixin.md 建一个每 5 分钟运行的定时任务（例如命名为「微信 ClawBot 值守」），把 {{ASSISTANT_NAME}} 换成「{{称呼}}」，{{OWNER_NAME}} 换成「{{主人称呼}}」。
6. 全部完成后告诉我，我在微信给你发一条消息验收。
```

### 第 3 步：微信验收

1. 在微信 ClawBot 对话里发一句文字，确认收到回复且带人设记忆。
2. 发一张图片和一份 `.xlsx` / `.pdf` 文件，确认能自动下载解密并读出内容。
3. 发一条语音，确认能读出内容；发一条引用旧消息的提问，确认能还原引用上下文。
4. 让她用 `inbox.py send-media` 给你回发一张图片或一个测试文件，确认手机微信能正常打开。

## 可选配置（`~/workspace/weixin-relay/local.json`）

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `owner_ids` | `[]`（强烈建议填） | 允许对话的 `ilink_user_id` 白名单，非白名单静默丢弃到 `dropped.log`。 |
| `base_url` | `https://ilinkai.weixin.qq.com` | 扫码返回的区域 API 基址。 |
| `cdn_base_url` | `https://novac2c.cdn.weixin.qq.com/c2c` | 媒体 CDN 基址（服务端下发 `full_url` 时优先用 `full_url`）。 |
| `context_messages` | `40` | 新班首条派单最多附带的上下文条数。 |
| `context_item_chars` | `1000` | 单条上下文截断字符数。 |
| `context_max_chars` | `32768` | 新班首条派单上下文总字符预算（32K）。 |
| `followup_context_messages` | `6` | 同一值守班次内连续追问时精简附带的最近上下文条数（省去重复灌入 32K 历史，降首字耗时；设 `0` 可关闭）。 |
| `followup_context_max_chars` | `4096` | 同班连续追问时的上下文字符上限（4K）。 |
| `slow_turn_secs` | `180` | 每轮总耗时告警阈值（秒）；超过会在 `turns.log` 标 `[SLOW>180s]` 并在 `inbox.py stats` 单独列出。 |
| `watchdog_threshold_secs` | `150` | `stuck_watchdog.py` 自动发送确认卡提醒的等待秒数。 |
| `auto_download_media` | `true` | 是否自动下载并解密入站附件。 |
| `media_max_bytes` | `52428800`（50 MB） | 自动下载单文件大小上限（微信 CDN 最大支持 100 MB）。 |
| `media_retain_days` | `14` | 已下载附件自动保留天数，`0` 为关闭清理。 |
| `handover_secs` | `2100`（35 分钟） | `watch.py --check` 触发接班的现任年龄阈值（配合约 50 分钟任期上限留足重叠）。 |
| `poller_stale_secs` | `90` | 后台 `poller.py` 超过该秒数无成功轮询时判定为僵死并自动重启。 |
| `poller_max_secs` | `7200`（2 小时） | 单个 `poller.py` 进程最大运行寿命，到期自动优雅重启防长进程老化。 |

## 排查断联与状态检查

若在 Muse 主对话里需要核查微信值守状态或立即恢复在线，无需等待下一轮定时任务：

```bash
python3 ~/workspace/weixin-relay/poller.py status             # 查看 poller/watcher 持锁、心跳、报错与待处理数
python3 ~/workspace/weixin-relay/poller.py ensure             # 立即拉起/重启后台长轮询并保持在线
tail -n 30 ~/workspace/weixin-relay/poller.log                # 查看近期长轮询事件与错误退避记录
python3 ~/workspace/weixin-relay/inbox.py stats --last 30     # 查看首次/最终回复耗时 P50/P90/max 与分段拆解
python3 ~/workspace/weixin-relay/inbox.py stats --slow-only   # 只看超过 180 秒的慢回复明细
tail -n 30 ~/workspace/weixin-relay/turns.log                 # 查看人类可读的每轮回复耗时流水
```

## 哪些验证过，哪些没有

- **已验证**：全部协议请求头（`AuthorizationType` / `Bearer` / `X-WECHAT-UIN` / `iLink-App-Id` / `iLink-App-ClientVersion`）、AES-128-ECB 加解密（含 NIST FIPS-197 标准向量、OpenSSL 交叉校验与双格式 `aes_key` 解析）、CDN 加密上传与解密下载、微信 Markdown 过滤、`getupdates` 游标与去重、`context_token` 持久化与 24h 提示、`errcode=-14` 熔断、引用消息（内联 + `svr_id` 查表还原）、32K 双向上下文与同批去重、`inbox.py` 全部子命令（`reply`/`send-media`/`close`/`skip`/`list`/`stats`/`history`）、`poller.py` 独立后台长轮询（单实例锁、原地退避重试、`-14` 熔断、优雅 `SIGTERM` 交接）、`watch.py` 后台解耦队列拾取 / `--check` 真实 `flock` 探活 / 内联降级重试、`fetch.py` 与 `poller.lock` 互斥防双拉、`wx_login.py` 扫码状态机。运行 `python3 tests/test_weixin_bridge.py` 全部通过（离线桩测试，不联网）。
- **没有验证**：依赖 Muse 运行时的部分（`credentials.request_api_access` 对 `ilinkai.weixin.qq.com` 的 `bearer_header` 代理替换、Muse 长时间闲置时平台对云机休眠/后台进程生命周期的实际策略，以及 Muse 云机直连 `novac2c.cdn.weixin.qq.com` 的出站网络连通性），需在部署后通过 `wx.py ping`、`poller.py status` 及收发图片/文件实测确认。
