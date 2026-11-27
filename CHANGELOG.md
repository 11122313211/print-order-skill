# 更新日志 (Changelog)

本文件基于 Git 提交历史整理，记录 `print-order-skill` 的重要功能演进与上游同步节点。

## [Unreleased]

### 工程维护
- 新增 GitHub Actions CI 工作流（`.github/workflows/ci.yml`），自动运行 `python validate-skills.py` 与 `python tests/smoke_test.py`。
- 新增 `.editorconfig` 统一代码风格与换行符规范（强制 `.sh` 脚本使用 `LF`）。
- 整理发布历史至本 `CHANGELOG.md`，并在 `README.md` 中补充项目徽章、本地校验与测试说明及更新日志链接。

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
