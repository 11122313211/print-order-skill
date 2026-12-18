# 示例：量价拐点试算、否定改单、深度 PDF 预检与多格式导出

何时读：用户问"印多少更划算 / 换工艺差多少钱"、说"不要某某工艺/纸张"、发来 PDF 文件做印前检查，或要求导出 JSON/CSV 审计表时。以下数字均为 v1.6.0+ CLI 真实输出。

## 场景 A：量价拐点 + What-If 只读试算（200 张 A4 单页）

```bash
$CLI ingest --file 单页.json --text "印200张A4单页，157g铜版纸，双面四色，一周内"
$CLI simulate --file 单页.json
```

关键返回（节选）：

```json
{
 "readOnly": true,
 "simulation": {
  "tiers": [
   {"quantity": 100, "displayRange": "¥100.00 - ¥125.00", "unitMid": "1.00", "isSweetSpot": false},
   {"quantity": 200, "displayRange": "¥100.00 - ¥125.00", "unitMid": "0.50", "isSweetSpot": false},
   {"quantity": 500, "displayRange": "¥112.47 - ¥165.40", "unitMid": "0.2646", "isSweetSpot": true},
   {"quantity": 1000, "displayRange": "¥182.43 - ¥268.28", "unitMid": "0.2146", "isSweetSpot": false}
  ],
  "sweetSpot": {
   "quantity": 500, "unit": "张", "totalIncreasePct": 32.3, "unitDropPct": 47.1,
   "summary": "升至 500 张：示例总价仅增约 32.3%，折合单价下降约 47.1%"
  }
 }
}
```

用户接着问"如果换 200g 哑粉纸再加哑膜，贵多少？"：

```bash
$CLI simulate --file 单页.json --paper "200g哑粉纸" --finishing "哑膜"
# → delta: midDiff = "+22.54" (+22.5%), unitBaseline = "0.50" → unitSimulated = "0.6127"
```

要点：`simulate` 全程**纯只读**（原单 `revision` 与字段完全不变），结果须注明"示例参数估算，不构成报价"；用户拍板后再用 `set` 写入订单。

## 场景 B：否定改单与墓碑防重填

用户说「不要157g铜版纸，也不要覆膜」：

```bash
$CLI ingest --file 单页.json --text "不要157g铜版纸，也不要覆膜"
```

- CLI 自动将 `paper`（及对应品类材质镜像）与 `finishing` 清空，记入 `negated` 与 `tombstones`（`action: "negated"`），后续低置信规则推断不会把它悄悄填回；
- 若用户直接否定某条弱推断（如"不是品牌宣传"），跑 `$CLI reject --file 单页.json --field purpose` 同样写墓碑。

## 场景 C：深度 PDF 预检与多格式交接导出

```bash
# 本地 zlib 解压 FlateDecode /ObjStm，并与订单成品尺寸、页数、品类跨字段比对，结果回写订单
$CLI preflight 样稿.pdf --file 单页.json

# 生成前先核对阻断项与过期态
$CLI review --file 单页.json

# 按需导出 Markdown / JSON / CSV（UTF-8 BOM + 电子表格公式注入转义）
$CLI handoff --file 单页.json --out 交接单_单页.md
$CLI handoff --file 单页.json --format json --out 交接单_单页.json
$CLI handoff --file 单页.json --format csv --out 交接单_单页.csv
```

要点：所有导出均写入当前工作目录；CSV 审计表自动对 `= + - @` 开头内容做防公式注入转义。若导出后用户修改了订单参数，旧交接单与旧预检会自动标为 `stale`，需重新预检并重新生成交接单。
