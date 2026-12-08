# 待支付查单轮询与 webhook 唤醒

## 架构

```text
create-order（待支付）
  → Grok Bot 电脑（box）nohup 启动 engine/scripts/mcd-pay-poll.py
      → 循环 MCP query-order（仅 orderId）
      → 已付 / 失败终态 / 超过支付截止时间 → POST webhook（失败重试；非 2xx 最终 exit 3）
  → 常驻例程「麦当劳支付完成唤醒」(automation-1796708688819)
      → query-order 核验 → WakeParent → 🍔本地生活写 paid / history / 取餐码
```

不再使用「短命 Grok Bot 定时例程每 5 分钟扫单」：查单与节流由 box 上的后台 Python 进程负责，webhook 例程只在状态变化时唤醒父会话。

| 组件 | 职责 |
|------|------|
| `mcd-pay-poll.py` | box 后台轮询、`query-order`、终态判定、POST webhook（含重试与文件锁） |
| 支付完成唤醒例程 | 接收 webhook，二次查单，通知用户 |
| 本仓库 | 脚本与约定文档；**不含**密钥、真实订单 |

## 查单实现（box）

默认：**Streamable HTTP 直连** `https://mcp.mcd.cn`（`POST /`，`Authorization: Bearer <token>`），脚本内完成 MCP `initialize` + `tools/call`（`query-order`，参数仅 `orderId`）。与官方 open.mcd.cn 文档一致，不注入额外 MCP 头。

凭据（二选一，**禁止写入仓库或聊天**）：

| 变量 | 说明 |
|------|------|
| `MCD_AUTH_TOKEN` | Bearer token 明文 |
| `MCD_TOKEN_PATH` | token 文件路径；box 上常见为 `/home/box/.config/mcp-secrets/mcd_token` |

可选：**STDIO 外挂**。设置 `MCD_MCP_CMD`（如 `/home/box/.local/bin/mcd-mcp.sh`）时，脚本对该命令做 JSON-RPC stdio，仍只调用 `query-order`。

## 单实例与状态目录

同一 `orderId` 在 `--state-dir`（默认 `/tmp/mcd-pay-poll-locks`，可用 `MCD_PAY_POLL_STATE_DIR` 覆盖）下用 **文件锁**（`fcntl`）；重复 `nohup` 启动会 **exit 4**。`--once` 自测时不抢锁。

## 终态判定

| 行为 | `orderStatus` 示例 |
|------|---------------------|
| 继续轮询 | 待支付、待付款、未支付；空中文状态；未映射的数字 `status` |
| webhook 后退出（成功类） | 已支付、已完成、配餐中、待取餐、制作中、已取餐、配送中、已送达 |
| webhook 后退出（失败类） | 已取消、已关闭、支付失败、已过期 |
| 本地过期 | 超过有效截止时间 → POST，`orderStatus` 多为 `expired_local` 或查单原文 |

**截止时间**（取最先可用者，再加 `--expire-grace`，默认 **120s**）：

1. CLI `--expire-pay-time`（支持 `YYYY-MM-DD HH:MM:SS` 与 ISO 如 `2026-12-07T12:17:15+08:00`）
2. 查单返回的 `expirePayTime`
3. 都没有时：`--max-runtime`（默认 **3600s**）从进程启动起算，避免永远空转

**状态字段**：webhook 的 `orderStatus` **只**用 API 的 `orderStatus` 文本；**不会**把数字 `status`（如 `"40"`）当作 `orderStatus` 回填。极少数已知码（如 `33`→配餐中、`40`→待支付）仅用于**分类**，不写入 webhook。

默认轮询间隔 `--interval-sec` **300** 秒。

## Webhook

| 项 | 值 |
|----|-----|
| URL | `https://api2.cursor.sh/automations/webhook/ed05a614-e2d7-55fb-b735-c115f3db0fed` |
| 覆盖 | `MCD_PAY_POLL_WEBHOOK_URL` |
| 鉴权 | Header `Authorization: Bearer <secret>` |
| Secret | `ROUTINE_WEBHOOK_SECRET_ED05A614E2D7` 或 `MCD_PAY_POLL_WEBHOOK_SECRET` |
| 重试 | 非 2xx 或网络错误（含 `URLError`）时默认最多 **5** 次（`--webhook-retries`）；仍失败 **exit 3**，不假装成功 |

JSON 字段（缺失用空字符串，不伪造业务值）：

| 字段 | 说明 |
|------|------|
| `source` | 固定 `mcd-pay-poll` |
| `orderId` | 订单号 |
| `orderStatus` | 最新状态 |
| `pickupCode` | 取餐码 |
| `realTotalAmount` | 实付金额 |
| `expectPickUpTime` | 预计取餐时间 |
| `expirePayTime` | 支付截止时间（查单或 CLI） |
| `traceId` | 上游 trace |

POST 仅在 box Shell 执行；不要在日志中打印 secret 或完整 `Authorization`。日志仅含 orderId **后 6 位**、状态、webhook 尝试结果与 HTTP 状态。

## CLI

```bash
python3 engine/scripts/mcd-pay-poll.py \
  --order-id '<ORDER_ID>' \
  --expire-pay-time '2026-11-24 12:20:00' \
  [--interval-sec 300] \
  [--max-runtime 3600] \
  [--expire-grace 120] \
  [--webhook-retries 5] \
  [--state-dir /tmp/mcd-pay-poll-locks] \
  [--log-file /tmp/mcd-pay-poll.log] \
  [--dry-run] \
  [--once]
```

- `--order-id`：必填  
- `--dry-run`：到终态只打印 payload，不 POST  
- `--once`：只查一次（无锁、无 webhook）  

## 退出码

| 码 | 含义 |
|----|------|
| 0 | 正常结束（含 dry-run、终态 webhook 成功） |
| 1 | 查单失败（`--once`）或其它错误 |
| 3 | webhook 重试后仍失败 |
| 4 | 同一 orderId 已有轮询进程 |

## box 启动示例

在 `create-order` 进入待支付后：

```bash
OID='<ORDER_ID>'
nohup python3 /path/to/mcd-meal-recommend/engine/scripts/mcd-pay-poll.py \
  --order-id "$OID" \
  --expire-pay-time '2026-11-24 12:20:00' \
  >> "/tmp/mcd-pay-poll-${OID: -6}.log" 2>&1 &
```

确保 box 上已导出 webhook secret 与麦当劳 token。

## `query-order` 字段参考

常见字段位于响应 `data`：

- `orderId`、`orderStatus`、`pickupCode`、`realTotalAmount`、`expectPickUpTime`、`expirePayTime`
- 顶层或 `data` 内可能有 `traceId`；数字 `status` 不替代 `orderStatus` 写入 webhook