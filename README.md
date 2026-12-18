# PrintOps · 印刷订单 Skill

[![CI](https://github.com/11122313211/print-order-skill/actions/workflows/ci.yml/badge.svg)](https://github.com/11122313211/print-order-skill/actions/workflows/ci.yml)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Agent Skill](https://img.shields.io/badge/Agent%20Skill-SKILL.md-6f42c1)](printops/SKILL.md)
[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](LICENSE)

> 把客户一句「我想印 500 份三折页」，变成一张**每个字段都有出处、经核对验证且由人工确认**的本地订单交接单。

本仓库是一个可直接安装的 Agent Skill（Antigravity / ZCode / Codex 等兼容 `SKILL.md` 约定的宿主均可加载），以开源项目 [PrintOps](https://github.com/11122313211/PrintOps) v1.6.0+ 领域与计价内核为基础拓展。你用大白话说需求，它负责：参数补齐与否定改单 → 术语对齐与行业风险提醒 → 三档校准工艺方案 → Schema 3.0 参考费用与量价/What-If 只读试算 → 本地 `FlateDecode` PDF 深度预检 → 生成支持 Markdown/JSON/CSV 导出的本地交接单草稿。

- **纯本地运行**：不发起任何外部网络请求，订单状态与交接文件只落在你指定的工作目录。
- **零第三方依赖**：纯 Python 标准库（3.9+），含 `zlib` 深度 PDF 对象流解析，无需 `pip install`。
- **全 18 类条件计价与只读试算**：内置 Schema 3.0 双口径参考费率卡（`2026.12.04`），支持 5-6 档邻近印量“性价比拐点”识别与工艺/材料/印式 What-If 差额模拟。
- **字段可溯源与治理**：记录原文证据引用、来源（规则 / 用户确认）、置信度、墓碑防重填（`fieldTombstones`）、纸张镜像联动与生产指纹过期失效（`stale`）。
- **人工确认闸门**：交接单、询价草稿与本地整单确认仅作前置整理，绝不代替你联系供应商或承诺报价。

## 安装

```bash
git clone https://github.com/11122313211/print-order-skill.git
cd print-order-skill
./install.sh                 # 安装到 ~/.agents/skills/ 与 ${CODEX_HOME:-~/.codex}/skills/
```

或手动把 `printops/` 目录整个复制到宿主的技能目录（如 `~/.agents/skills/printops-1.6.0/`）。
发布前可自检：`python validate-skills.py printops`。

## 用起来是什么样

装好后直接对 AI 助手说需求即可，例如：

> 做 500 份 A4 宣传册，32页骑马钉，157g哑粉纸，双面四色，下周内

技能会识别品类、数量、尺寸、纸张、颜色、装订与交期，自动提示行业风险（如 32P 骑马钉内页爬移、书脊厚度、折页压痕爆裂、专色陷印等），追问缺失参数并确认低置信推断。参数齐了给出三档校准方案：

| 方案 | 印刷方式 | 材料 | 表面工艺 | 参考费用* | 适用 |
| --- | --- | --- | --- | --- | --- |
| 经济 | 合版 | 157 g/m² 哑粉纸 | 无特殊工艺 | ¥1139.73 - ¥1676.08 | 控预算 |
| 平衡（综合推荐） | 合版 | 200 g/m² 铜版纸 | 哑膜 | ¥1330.95 - ¥1957.28 | 大多数场景 |
| 质感 | 专版 | 300 g/m² 铜版纸 | 烫金、击凸 | ¥2125.74 - ¥3126.09 | 品牌/高端 |

\* 示例参数估算（双口径参考表，含公开挂牌参考价校准），不构成供应商报价，以供应商回复为准。

- **量价拐点与 What-If 试算**：问"200 张 A4 单页印多少更划算？"→ 只读模拟指出"升至 500 张总价仅增约 32.3%，折合单价降约 47.1%"；问"换 200g 哑粉纸加哑膜贵多少？"→ 实时给出精确差额而不改动原单。
- **否定改单与墓碑防重填**："数量改成 1200""不要覆膜""不要300g铜版纸"——直接改同一张订单并写入墓碑，避免后续轮次被低置信推断填回。
- **多产品需求**："500张名片和1000个纸杯"会拆成独立订单文件分别推进，互不串项。

## 命令一览

技能内部由 [`printops/scripts/printops_cli.py`](printops/scripts/printops_cli.py) 驱动（模型负责对话与呈现，以下命令由它在对话中调用；你也可以手动运行）：

```bash
python printops/scripts/printops_cli.py ingest --text "<用户原话>"               # 主入口：抽取字段/原文证据/否定清除并合并进订单
python printops/scripts/printops_cli.py status                                   # 当前订单 + 校验 + 墓碑 + 预检摘要 + 知识复审状态
python printops/scripts/printops_cli.py set --field paper=250g铜版纸             # 落顶层字段（联动品类材质镜像）
python printops/scripts/printops_cli.py set-spec --field labelShape=圆形         # 落品类专属参数（校验白名单并联动材质镜像）
python printops/scripts/printops_cli.py confirm --field purpose --field budget   # 确认弱推断/候选字段
python printops/scripts/printops_cli.py reject --field purpose                   # 拒绝弱推断并写墓碑防重填
python printops/scripts/printops_cli.py clear --field finishing                  # 清空字段及其同义镜像并写墓碑
python printops/scripts/printops_cli.py recommend                                # 三档校准工艺方案
python printops/scripts/printops_cli.py select --plan balanced                   # 记录选定方案
python printops/scripts/printops_cli.py price                                    # Schema 3.0 参考费用区间（全 18 类条件计价）
python printops/scripts/printops_cli.py simulate                                 # 只读量价拐点模拟（5-6 档阶梯 + 性价比拐点）
python printops/scripts/printops_cli.py simulate --paper "200g哑粉纸" --finishing "哑膜"  # 只读 What-If 工艺差额试算
python printops/scripts/printops_cli.py review                                   # 只读核对契约视图（阻断项/同义冲突/过期态）
python printops/scripts/printops_cli.py capability --platform generic            # 平台能力逐字段匹配
python printops/scripts/printops_cli.py quote --platform generic                 # 询价草稿（仅准备，绝不自动发送）
python printops/scripts/printops_cli.py handoff --out 交接单.md                  # 交接单草稿（支持 --format md|json|csv）
python printops/scripts/printops_cli.py confirm --order --note "用户已核对"       # 用户明确核对草稿后登记本地整单确认
python printops/scripts/printops_cli.py preflight 文件.pdf --file printops-order.json  # PDF 深度预检（FlateDecode + 跨字段硬校验）
python printops/scripts/printops_cli.py terms "哑粉纸和铜版纸的区别"              # 术语解释
python printops/scripts/printops_cli.py catalog --product 名片                   # 品类档案与追问口径
python printops/scripts/printops_cli.py platforms                                # 列出内置平台档案
python printops/scripts/printops_cli.py reset                                    # 删除订单文件重新开始
```

订单状态默认写在当前工作目录的 `printops-order.json`；不要把真实客户订单存进技能目录。

## 我们刻意不做的事

- **不做平面设计、不做印前文件制作与修复**（PDF 深度预检只提供本地线索，不替代专业 RIP/印前验收）。
- **不接真实供应商**：不下单、不发询价、不承诺交期与产能；一切对外动作由人完成。
- **不给供应商正式报价**：费用来自版本化双口径参考参数表（当前 `2026.12.04`，Schema 3.0），只是量级参考。
- **不猜**：立体造型件（纸模型、异形摆件）明确超出 18 类品类范围，会如实说明并给出打样件、数码快印等替代路线，而不是硬塞进最近的品类。

## 引擎与溯源

`printops/scripts/printops/` 以原生包结构内置上游 PrintOps v1.6.0+ 引擎的 **17 个核心模块**（+ 7 个 `__init__.py`），费率卡数据在 `printops/scripts/rate_cards/`，基线指纹、工作区状态与 SHA-256 摘要见 [`printops/scripts/SOURCE_INFO.txt`](printops/scripts/SOURCE_INFO.txt)：

- 上游：[11122313211/PrintOps](https://github.com/11122313211/PrintOps) v1.6.0（`@530c67f-dirty` 工作区快照，详见 `SOURCE_INFO.txt`）
- 知识版本 `2026.11.21`、Schema 3.0 参考费率卡 `2026.12.04`（均随工具输出返回，可追溯）
- 上游升级后通过 `sync_upstream.py` 自动追踪 AST 包闭包并回归全链路测试

## 原创与来源边界

本仓库由三类内容构成，边界如下：

**Skill 自有代码（本仓库撰写）**

- `printops/SKILL.md`：对话编排、追问节奏、三条安全铁律、试算/预检/核对呈现口径；
- `printops/scripts/printops_cli.py`：把上游包引擎封装成零依赖命令行内核（v2 状态机、墓碑/镜像治理、只读试算、多格式交接与路径边界）；
- `printops/scripts/pdf_scanner.py`：纯 Python 标准库 `zlib` 深度 PDF 对象流解析器（对齐上游 `pdfParserCore.mjs` 契约）；
- `sync_upstream.py`、`validate-skills.py`、`install.sh`、`publish.sh`、`tests/smoke_test.py`：AST 包闭包对齐、校验、安装、发布与回归工具链；
- `printops/examples/`：示例对话文案（JSON 与金额均为 CLI 真实输出）。

**上游逐字包快照（来源：[11122313211/PrintOps](https://github.com/11122313211/PrintOps)，GNU AGPL-3.0）**

- `printops/scripts/printops/` 下 17 个核心引擎模块（`domain/` 8 模块、`pricing/` 3 模块、`tools/registry.py`、`supplier/` 3 模块、`runtime/paths.py`、`storage/contract.py`）与 `printops/scripts/rate_cards/cn-local-reference.json`，仅 `.py` 文件头加一行基线注释，**逻辑零改动**；由 `sync_upstream.py` 与上游保持对齐。

**参考整理**

- 品类口径参考盛大印刷公开产品导航（[sd2000.com](https://www.sd2000.com/)）等公开信息，仅引用分类结构与品类命名做参数对齐，费率卡收录的公开挂牌参考价仅作校准依据，不代表供应商实时成交价、产能或交期；
- 术语解释基于通用印刷实践撰写。

**明确不含**：第三方运行时依赖、任何网络请求、供应商实价接口、客户隐私数据或品牌素材。

## 支持的品类（18 类，全量条件计价）

宣传册 · 画册 · 单页 · 折页 · 名片 · 邀请函 · PVC 卡 · 吊牌 · 联单 · 信封封套 · 标签 ·
包装盒 · 手提袋 · 纸杯 · 海报 · 喷画 · PVC 展板 · 数码印刷

## 本地校验与测试

本仓库全部校验与测试均基于 Python 标准库（零第三方依赖），提交或打包前可在仓库根目录执行：

```bash
python validate-skills.py          # 校验 SKILL.md frontmatter 与正文引用的脚本/资源完整性
python sync_upstream.py            # 校验上游快照包与费率卡零漂移（如本地存在上游仓库）
python tests/smoke_test.py         # 运行零依赖全链路回归测试（Schema 3.0 / simulate / 深度 PDF / 治理 / 多产品 / 安全守卫）
./publish.sh                       # 完整发布门禁：校验 + 上游对齐检查 + 冒烟测试 + 打包 dist/printops.skill
```

## 更新日志

版本迭代与上游引擎同步记录见 [CHANGELOG.md](CHANGELOG.md)。

## License

本项目采用 [GNU AGPL-3.0](LICENSE)（`AGPL-3.0-or-later`）开源协议，与上游 [PrintOps](https://github.com/11122313211/PrintOps)（GNU AGPL-3.0）保持一致：分发衍生版本或将修改后的版本作为网络服务对外提供时，均须按相同协议开放对应源代码。

品类口径参考盛大印刷公开产品导航（[sd2000.com](https://www.sd2000.com/)）等公开信息整理，仅用于参数对齐，不代表任何供应商的实时价格、产能或交期。
