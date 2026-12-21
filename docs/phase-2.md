# Phase 2 蒸馏、审核与 Skill Testing

> [V1.3](spec-v1.3-proposal.md) 已采纳，以下内容待 M1.2 / M1.6 实现，当前仍为手工流程。§02 将以下手工流程封装为 review，所有确认先于写入。测试报告须与当前 Skill 的 Vault、ID、版本和内容哈希匹配。§04 的 state promote 只生成 History 草稿，候选决定仍须人工核对。

Phase 2 在 Phase 1 资产管理基线上新增了 LLM Provider 隐私路由、三类资产蒸馏（`cw distill`）和三层 Skill Testing（`cw skill-test`）。所有 AI 生成内容默认落盘为草稿，禁止自动发布为 `verified` 或 `active`。

## 1. Provider 与远程隐私策略

- `cw init` 在 `config/settings.yaml` 中生成 `local`（默认 `http://127.0.0.1:8000/v1`）与 `remote`（通过 `CW_REMOTE_BASE_URL`、`CW_REMOTE_API_KEY` 读取）配置，绝不将真实密钥写入 YAML。
- 非回环地址（非 `localhost` / `127.0.0.1` / `::1`）一律视为远程 Provider，即使被命名为 `local` 也须通过远程策略校验。
- 默认 `allow_remote_llm: false`、`require_confirmation_for_remote: true`，支持在 `vaults.<vault>` 下按 Vault 单独配置。
- 本地模型失败时直接报错，绝不静默回退到远程模型。

## 2. 资产蒸馏（`cw distill`）

仅接受授权 `sources/<scope>/` 下的 UTF-8 `.md` / `.txt` 原始资料（PDF / DOCX 解析在 Phase 3 实现），原始文件严格只读；生成的草稿全部采用独占写入，禁止覆盖已有文件。

### 课程 / 书籍 → Skill（两阶段）

```powershell
# Stage 1：提取方法论大纲，写入 vaults/work/skills/stage1/<id>.stage1.md
uv run cw distill skill sources/work/courses/system-design.md --vault work --id skill-system-design --stage 1

# 人工审阅并修改 Stage 1 草稿后执行 Stage 2：生成单文件 Skill Draft（强制 status: draft）
uv run cw distill skill sources/work/courses/system-design.md --vault work --id skill-system-design --stage 2
```

也可传入 `--stage both` 连续执行两阶段，生成产物仍强制为 `status: draft`。

### 项目文档 → Background（一阶段草稿）

```powershell
uv run cw distill background sources/work/documents/proposal.md --vault work --project demo --scope overview
```

写入 `vaults/work/backgrounds/<id>.md`（强制 `status: draft`），自动保留来源 Scope、路径、SHA-256 与 Token 估算。

### 长对话 → History Snapshot（一阶段草稿）

```powershell
uv run cw distill history sources/work/conversations/2026-12-16.md --vault work --project demo --tool codex --previous hist-demo-001
```

写入 `vaults/work/histories/drafts/<id>.md`（强制 `status: draft`），每次分配新 ID、禁止覆盖；`--previous` 必须指向同 Vault 同项目的已有快照；未确认或冲突事项写入 `open_questions`。

## 3. 三层 Skill Testing（`cw skill-test`）

测试集默认读取 `tests/skill_evals/<skill_id>.yaml`（可用 `--suite` 指定），至少应覆盖 `applicable`、`boundary`、`non_applicable` 三类场景。

```powershell
# 仅执行第一层静态检查（无需 LLM）
uv run cw skill-test skill-system-design --vault work --static-only

# 执行静态检查 + 自动输出检查（must_include / must_not_include）
uv run cw skill-test skill-system-design --vault work

# 启用第三层 LLM Judge 评分（仍须人工审核，不可据此自动发布）
uv run cw skill-test skill-system-design --vault work --judge --json
```

每次运行均会在 `packages/<vault>/skill_evals/` 下保存不可变 JSON 审计报告，记录 Skill 哈希、版本、测试集哈希、Prompt 版本与哈希、Provider/Model、参数指纹、各层检查结果与待填的 `human_review` 记录。

## 4. 人工审核与状态切换

1. **Background**：核查关键事实与约束无误后，将 Frontmatter `status` 改为 `active`，运行 `cw index --vault <vault>`。
2. **History**：核查 `decisions`、`open_tasks` 与 `open_questions`，将旧快照 `status` 改为 `archived`，将新草稿从 `histories/drafts/` 移至 `histories/` 并将 `status` 改为 `active`，同步更新引用它的 Recipe，运行 `cw index --vault <vault>`。
3. **Skill**：先完成 `cw skill-test` 三类场景测试与人工抽查，确认 SOP 与边界无误后，再手动将 `status` 改为 `verified` 并运行 `cw index --vault <vault>`。如需共享发布，按 [V1.2 第 03 项](spec-v1.2-proposal.md) 人工脱敏后放入 `vaults/shared/skills/`。
