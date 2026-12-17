# 优惠券快照接入（引擎侧）

引擎**不**调用 MCP、不自动领券、不下单。预热例程或调用方在领券（例如将来的 `auto-bind-coupons`）之后，把 `query-store-coupons` / `query-my-coupons` 的 `write_to_file` JSON 交给引擎即可。

## 约定路径

任选其一（均为可选；缺失时与改造前行为一致）：

| 方式 | 说明 |
|------|------|
| `--store-coupons <path>` | 门店此刻可用券（`query-store-coupons` 原始或已解析快照） |
| `--my-coupons <path>` | 我的券详情（`query-my-coupons`，按 `id` 对齐 `couponId` 取 `discountValue` 等） |
| `--coupons-dir <dir>` | 目录内默认文件名：`store-coupons.json`、`my-coupons.json`（可与上两项混用，显式路径优先） |

支持命令：`ingest-menu`、`build-score-calc`、`run-noon`。

### 预热例程建议落盘布局（示例）

```
runs/prewarm-2026-12-17/
  menu-slim.json
  store-coupons.json      # 领券后 query-store-coupons
  my-coupons.json         # 同轮 query-my-coupons
  9900017099.json         # 券专属 SKU 的 query-meal-detail
  ...
```

午间一条龙示例：

```bash
python3 engine/recommend_run.py run-noon \
  --profile lunch \
  --query-meals-raw runs/noon/query-meals.json \
  --prewarm-dir runs/prewarm-2026-12-17 \
  --coupons-dir runs/prewarm-2026-12-17 \
  --seed 20261217 \
  --out-dir runs/noon-out
```

## 降级与失败语义

| 情况 | 引擎行为 |
|------|----------|
| 未传任何券路径 / 目录无文件 | 完全走原无券路径 |
| JSON 损坏或读失败 | 记录 `couponContext.loadErrors` / `warnings`，**不**抬高退出码；无券候选 |
| 门店券列表为空 | `store_coupons_empty`，无券候选 |
| 领券失败导致门店无可用行 | 同上；**预热与 `run-noon` 仍应成功**（与无券一致） |
| 仅有 `store-coupons`、无 `my-coupons` | 可生成券套餐候选，价态为「券价待核」 |
| 有 `my-coupons` 但无 `discountValue` | 同上 |
| 券不在午市（早餐时段 05:00–10:29）或 `enable=0` / 过期 / 不在餐段 | 过滤掉，不影响其他候选 |
| 券专属 `productCode` 无详情 | 该券不生成候选；若因此缺码，`needed-details` / `need_details` 会列出 `productCode` |

## 输出与核价

- 预算硬过滤按**券后价**（`discountValue` 元→分）；无则按菜单标价粗估。
- 卡片价态：**券后估价** / **券价待核**（不会标成「核价」）。
- `calc-requests/{A,B,C}.json` 的 `items[]` 携带 `couponId`、`couponCode`，便于后续 `calculate-price` / 下单。

实盘券码只出现在调用方落盘文件中，**勿提交进 Git**；单测使用 `engine/tests/fixtures/coupons/*.fake.json`。