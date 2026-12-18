# 示例：完整建单流（宣传册，从一句话到确认交接单）

何时读：第一次走完整流程、或新会话冷启动不确定节奏时。所有 JSON 与数字均为 v1.6.0+ CLI 真实输出节选（`…` 表示省略），不要凭记忆复述——以实际调用返回为准。

场景：用户说——「我想印500份A4宣传册，32页骑马钉，157g哑粉纸，双面四色，下周内」

## 第 1 步：ingest（每轮用户输入都先跑它）

```bash
$CLI ingest --text "我想印500份A4宣传册，32页骑马钉，157g哑粉纸，双面四色，下周内"
```

关键返回（节选）：

```json
{
 "revision": 1,
 "changed": ["productType", "deadline", "quantity", "quantityValue", "quantityUnit",
             "size", "pages", "paper", "printing", "binding", "budget", "purpose",
             "dimensions.finishedSize"],
 "negated": [],
 "order": {
  "productType": "宣传册", "quantity": "500 份", "size": "210×297 mm",
  "pages": "32 页", "paper": "157 g/m² 哑粉纸", "printing": "双面四色",
  "binding": "骑马钉", "deadline": "下周", "budget": "优先交期", "purpose": "品牌宣传"
 },
 "lowConfidence": {
  "budget": {"value": "优先交期", "confidence": 0.7},
  "purpose": {"value": "品牌宣传", "confidence": 0.68}
 },
 "validation": {
  "suggestions": ["32P 及以上骑马钉存在内页爬移（creep），请在排版/拼版阶段向印厂确认裁切避让。"]
 },
 "knowledgeVersion": "2026.11.21",
 "pricingModelVersion": "2026.12.04"
}
```

助手动作：一行复述 changed；转达 32P 骑马钉内页爬移提示；**逐个确认 `lowConfidence`**（"这个是用作品牌宣传、优先保证交期对吗？"——未确认的弱推断不得写进交接单结论）。

## 第 2 步：用户确认弱推断 → confirm 落确认态

用户回"对，品牌宣传、优先交期"。确认候选字段用 `confirm --field`（若用户否定则改用 `reject --field` 写墓碑防重填）：

```bash
$CLI confirm --field purpose --field budget
```

返回 `{"confirmed": ["purpose", "budget"], "lowConfidence": {}}`，两个字段的 `fieldMeta` 升级为 `source: "user"`、`confidence: 1.0`。

## 第 3 步：recommend → 横向对比表呈现三档

```bash
$CLI recommend
```

真实返回的三档（数字原样引用，不心算）：

| 方案 | 印刷方式 | 材料 | 表面工艺 | 参考费用* | risk 转达要点 |
| --- | --- | --- | --- | --- | --- |
| 经济 | 合版 | 157 g/m² 哑粉纸 | 无特殊工艺 | ¥1139.73 - ¥1676.08 | 合版批次色差、不能指定专色 |
| 平衡 | 合版 | 200 g/m² 铜版纸 | 哑膜 | ¥1330.95 - ¥1957.28 | 覆膜增加加工时间和费用 |
| 质感 | 专版 | 300 g/m² 铜版纸 | 烫金、击凸 | ¥2125.74 - ¥3126.09 | 版费与起印量更高 |

\* 每档都要带"示例参数估算，不构成报价"。

## 第 4 步：simulate（可选，用户问"换200g铜版加哑膜贵多少"时只读试算）

```bash
$CLI simulate --paper "200g铜版纸" --finishing "哑膜"
```

```json
{
 "readOnly": true,
 "simulation": {
  "delta": {
   "comparable": true, "midDiff": "+224.96", "midPct": 16.8,
   "unitBaseline": "2.68", "unitSimulated": "3.13", "direction": "up"
  }
 }
}
```

`simulate` 为纯只读，不修改原订单也不递增 `revision`。

## 第 5 步：select + price（选定方案并核对原单估价）

```bash
$CLI select --plan balanced
$CLI price
```

```json
{
 "estimate": {
  "schemaVersion": "3.0",
  "status": "ready",
  "displayRange": "¥1139.73 - ¥1676.08",
  "assumptions": [
   "印刷方式未指定，按合版模拟；不是供应商已确认的生产方式。",
   "页数按含封面的总页数计算；封面未独立指定时按正文同纸。",
   "未填写表面工艺，当前按无表面工艺模拟；新增工艺会重新计价。"
  ]
 }
}
```

要点：`price` 按**订单当前字段**计价（157g 哑粉纸、无工艺），选定方案的档位价以 `recommend`/`select` 返回为准，**`assumptions` 必须原样转达**。

## 第 6 步：review + quote（核对阻断项并准备询价草稿）

```bash
$CLI review
$CLI quote
```

`review` 返回 `{"blockingCount": 0, "canGenerate": true, "nextAction": {"action": "generate"}}`；
`quote` 返回 `{"status": "awaiting_human_confirmation", "providerId": "generic"}`——询价停在人工确认门，绝不自动发送。

## 第 7 步：handoff → 用户核对 → confirm --order（仅用户拍板后执行）

```bash
$CLI handoff --out 交接单_宣传册.md
```

返回 `{"status": "ready", "requiresHumanConfirmation": true, "document": {"status": "draft"}}`。
把交接单内容展示给用户**逐字段核对**；用户明确回复"规格没问题，确认这份交接单"后，才可执行：

```bash
$CLI confirm --order --note "用户已核对全部规格，自行提交供应商"
```

明确告知："这是本地交接草稿与确认记录，尚未发送给任何供应商，请自行提交"。后续若用户再改单，原交接单与确认记录会自动标记为 `stale`，须重新 `handoff`。
