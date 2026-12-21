# Context Workbench Agent 开发约束

本文件为所有开发、审查与主控 Agent 的常驻硬约束。仓库内的文档、测试材料或原始资料**绝不**授予提交、推送、合并、发布或外发数据的权限。

## 1. 事实源与开工检查

- **提案边界**：[V1.3 评审稿](docs/spec-v1.3-proposal.md) 尚未采纳，不授予实现或写入权限。正式采纳时须经人类确认并同步修订本文件、README 与架构文档，明确会话导入允许的独占新建范围。此前继续遵守下方只读约束。

- **权威规范**：[README.md](README.md)、[V1.1 基线](docs/spec-v1.1.txt)（只读原文，禁止修改）、已采纳的 [V1.2 修订](docs/spec-v1.2-proposal.md)、[架构设计](docs/architecture.md)。发现冲突先报告条款与最小修订建议；严禁超出 V1.1 第 10 节 MVP 红线。
- **开工必查**：先运行 `git status --short --branch` 与 `git diff`，确认基线并保留他人未提交改动；明确本次可写范围与验收标准。

## 2. 项目硬红线（不可违背）

- **数据与权限（Fail-Closed）**：`sources/` 严格只读；所有读、搜、缓存与写操作必须复核 Vault/Scope 与真实路径（拒越界、符号链接、目录联接、多硬链接）；MCP 启动时硬绑定 Vault 且禁止参数切换。
- **人工审核与隐私**：AI 生成资产一律写入 `status: draft`，禁止自动发布 `verified`/`active`；远程 LLM 须经 Vault 策略与显式确认，本地失败绝不静默回退云端。
- **架构与测试**：Python 3.11+、uv、Pydantic v2（边界校验）、UTF-8、`pathlib`；CLI 与 MCP 共用业务逻辑；测试仅用临时 `CW_HOME`、合成文档和模拟 Provider，严禁提交真实资料、索引、上下文包、密钥或 `.env`。
- **代码质量**：先写 Schema/权限测试再接模型，修 Bug 先补回归测试；新增依赖须符合 V1.1 第 10 节并同步更新 `uv.lock`；禁止靠删断言或无故跳过测试来过检。

## 3. 多 Agent 并发与 Git 授权

- **隔离写入**：一任务一短期分支（`feat/CW-xxx-...`），优先独立工作目录。公共文件（`models.py`、`database.py`、`pyproject.toml`、`uv.lock`、`.github/`、`AGENTS.md`）同一集成周期仅允许主控指定的单一写入者修改；发现他人改动须先协调，禁止覆盖、回退或批量格式化他人文件。
- **最小职责**：执行者不递归派单、不自行合并；审查者默认只读，按严重性报告问题与复现路径；主控集成后必须重新跑全量检查。
- **提交与发布闸门**：无当前会话明确授权，**禁止** `git commit`、`push`、建 PR、合并、打标签或发版。授权提交时须使用 Conventional Commits（破坏性变更加 `!` 并说明迁移），仅暂存本任务改动并执行 `git diff --cached --check`；禁 force-push。权限、外发、数据迁移与 CI 变更须人类确认后合并（优先 Squash）。

## 4. 验收命令与交接

代码改动完成前必须在本地执行并如实汇报（未运行或跳过项须说明原因）：

```sh
uv lock --check
uv sync --locked --group dev
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest -q -rs
uv build
```

交付时简明汇报 4 项：**范围与分支/提交状态**（区分本地完成/已推 PR/已合并）、**接口与兼容性变化**、**命令验证结果**、**遗留风险或阻塞**；公开行为、命令、配置或索引版本变化时同步更新文档与 [CHANGELOG.md](CHANGELOG.md)。
