# 更新日志 (Changelog)

本文件基于 Git 提交历史整理，记录 `print-order-skill` 的重要功能演进与上游同步节点。

## [1.6.0] - 2026-12-18

### 新增与拓展（基于 PrintOps v1.6.0+ 开源内核）
- **模块化引擎包快照迁移**：将 `printops/scripts/` 下旧版 12 个扁平快照迁移为原生包目录 `printops/scripts/printops/`（17 个上游核心模块 + 7 个 `__init__.py`，逻辑零改动，`paths.py` 自动寻址同级费率卡），同步 Schema 3.0 双口径参考费率卡 `cn-local-reference.json`（`2026.12.04`）与知识库 `2026.11.21`，覆盖**全 18 个品类条件计价**（含纸杯、联单、PVC 展板、拼版大纸开料、批次开机费与数量阶梯）。
- **只读量价拐点与 What-If 试算（`simulate`）**：新增 `simulate` 子命令直连上游 `printops.pricing.simulator`，支持 5-6 档邻近/自定义印量单价模拟、自动识别"性价比拐点"（`sweetSpot`）以及纸张/工艺/装订/印式/页数/品类规格的只读差额试算，绝不修改原订单与版本号。
- **纯标准库 `zlib` 深度 PDF 预检**：新增 `printops/scripts/pdf_scanner.py`，在有界防压缩炸弹预算内本地解压 `FlateDecode` 压缩对象流（`/ObjStm`、`/XRef`），提取逐页尺寸与横竖混排、结合旋转角的实测出血、疑似低分辨率图片及 `ICCBased`/PDF-X 颜色空间线索；`preflight` 透传订单 `pages` 与 `productType`，激活上游跨字段硬校验（订单页数一致性、画册奇数页预警、画册三边外切口出血豁免）并支持回写预检结果。
- **字段治理与多格式交接增强**：
  - 状态文件升级至 `schemaVersion = 2`（自动向后兼容 v1），引入 `orderId`、`revision`、`fieldTombstones`（防低置信推断重填）与 `production_fingerprint`（改单自动令旧交接单/确认/预检进入 `stale` 失效态）。
  - `ingest` 接入上游 `perception_candidates`，记录原文证据引用并自动处理自然语言否定清除（如"不要300g铜版纸""不要覆膜"）。
  - 新增 `clear`、`reject`、`confirm`（支持 `--field` 弱推断确认及用户明确核对后的本地 `--order` 确认）与只读 `review`（核对契约视图），`paper` 与品类材质镜像字段（`paper_spec_key`）双向联动。
  - `handoff` 拓展支持 `--format md|json|csv` 多格式导出，CSV 审计表对齐上游 9 列结构，带 UTF-8 BOM 与电子表格公式注入防转义。
- **行业风险规则升级**：透出上游画册页数奇偶/4倍数、参考书脊厚度估算与骑马钉/胶装预警、高克重/深色实底折页压痕爆裂、专色/烫金陷印与内外/展开尺寸几何自检。

### 工程维护与许可证变更
- **许可证同步变更（MIT → GNU AGPL-3.0）**：随上游 `PrintOps@530c67f` 将仓库 `LICENSE`、`README.md` 与 `SOURCE_INFO.txt` 统一更新为 `GNU AGPL-3.0 (AGPL-3.0-or-later)`。
- **同步与校验工具链升级**：重写 `sync_upstream.py` 支持 AST 级包依赖闭包解析、`--working-tree`/`--head` 双模式、费率卡漂移检测、`PRINTOPS_UPSTREAM` 环境变量与旧版扁平模块清理；修复 `validate-skills.py` 目录引用尾部斜杠匹配；升级 `install.sh`（v1.6.0，递归清理 `__pycache__`）、`publish.sh`（跨平台 Python 探测）与 `tests/smoke_test.py` 全链路回归测试。
- **文档与示例刷新**：更新 `printops/SKILL.md`、`README.md`、`printops/examples/full-order-flow.md`、`multi-product.md`，新增 `printops/examples/simulate-and-preflight.md`；补充 `.github/workflows/ci.yml` 与 `.editorconfig`。

---

## [1.3.0] - 2026-11-01

### 新增与增强
- **上游引擎快照升级**：按 [PrintOps@7226a25](https://github.com/11122313211/PrintOps)（v1.3.0）重新蒸馏 `printops/scripts/` 12 个零依赖引擎模块及示例费率卡 `cn-local-reference.json`（价格参数表 `2026.11.01`）。
- **知识新鲜度透出**：`status` 输出透出 `knowledgeReview` 复审节奏，与上游 v1.3.0 知识新鲜度机制对齐。
- **持续对齐工具链**：新增 `sync_upstream.py`（检查与重蒸馏一体），并接入 `publish.sh` 发布门禁。
- **零依赖冒烟测试与示例**：新增 `tests/smoke_test.py`（覆盖 `catalog`、完整订单流、多产品拆单与 `terms`）、`printops/examples/` 完整交互示例，并在 README 中补充引擎模块索引与原创/上游来源边界说明。

### 修复与优化
- 对齐 `printops/SKILL.md` 至估价 schema 2.0，修复 `validate-skills.py` 三处校验边界，完善 `publish.sh` 全链路门禁。
- 修复 `install.sh` 安装前清理 `scripts/__pycache__`，避免字节码缓存进入宿主技能目录。

---

## [1.2.0] - 2026-09-29

### 重构
- 以标准 Agent Skill（`SKILL.md` + 零依赖 Python CLI）形式重建本仓库，聚焦纯本地运行、字段可溯源与人工确认闸门。

---

## [1.0.0] - 2026-09-16

### 初始发布
- 发布 PrintOps 初始技能包（`printops`），仓库更名为 `print-order-skill`。
- 重写面向企业与用户的 `README.md`（突出价值、三档方案示例与明确不做的边界），新增安装与发布脚本。
