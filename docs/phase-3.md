# Phase 3 L1 + L2 编译器、文档解析与按需读取

> [V1.3](spec-v1.3-proposal.md) 已采纳。项目声明与逻辑任务（M1.3）见 §5，工作状态区块（M1.4）见 §6。

Phase 3 在 Phase 1–2 基线上新增了统一 Token 估算器、四种原始文档解析器、L2 Manifest 缓存与 `read_doc` 按需读取、安全 XML 渲染器，以及完整的 L1 + L2 Context Compiler（`cw compose` 与 `cw read-doc`）。

## 1. 四种文档解析与 L2 Manifest 缓存

`cw index --vault <vault>` 在索引授权文档的同时构建并缓存 `l2_manifest_cache`；读取或编译前均复核 `source_scope`、真实路径、当前文件 `content_hash` 与 `parser_version`，任一不匹配自动重解析。

| 格式 | 解析器 | 定位方式 | 特殊规则 |
| --- | --- | --- | --- |
| Markdown (`.md`) | `markdown` | `heading`、`start_line`/`end_line` | 忽略代码围栏内的 `#` |
| TXT (`.txt`) | `txt` | `start_line`/`end_line` | 纯行区间定位 |
| PDF (`.pdf`) | `pdf`（PyMuPDF） | `start_page`/`end_page`、有效 TOC 时的 `heading` | 优先书签（`embedded`），否则启发式（`heuristic`）或仅页码（`page_only`）；扫描 PDF 标记 `unsupported_scanned_pdf` 并提示需 OCR |
| DOCX (`.docx`) | `docx`（python-docx） | `heading`、`start_paragraph`/`end_paragraph` | 保留 Heading 样式、段落序号与表格 `[Table N]` 文本 |

## 2. 按需读取（`cw read-doc`）

仅接受已索引的 `doc_id`（拒绝任意文件路径），每次调用仅允许一种定位方式；越界、冲突或超大范围直接报错，绝不静默回退全文。

```powershell
# 按章节读取 Markdown / DOCX / 带目录 PDF
uv run cw read-doc <doc_id> --vault work --heading "系统架构" --json

# 按行 / 页 / 段落读取
uv run cw read-doc <doc_id> --vault work --start-line 1 --end-line 40
uv run cw read-doc <doc_id> --vault work --start-page 1 --end-page 2
uv run cw read-doc <doc_id> --vault work --start-paragraph 1 --end-paragraph 5
```

## 3. L1 + L2 编译（`cw compose`）

```powershell
# 使用 Recipe 编译 MCP Agent 的 L1 + L2 上下文包
uv run cw compose --vault work --recipe recipe-tech-solution --task "评审单卡推理方案"

# 导出正文到文件（默认拒绝覆盖；--force 可覆盖并显示原文件信息，始终禁止写入 sources/、config/、index/、state/、operations/、templates/ 及其他 Vault 与 shared）
uv run cw compose --vault work --recipe recipe-tech-solution --task "评审单卡推理方案" --export ./out/context.xml

# web_chat + l3_mode=off：仅编译 L1，并在 Debugger 中明确警告原始资料未提供
uv run cw compose --vault work --recipe recipe-tech-solution --task "评审方案" --target web_chat --l3-mode off --json
```

### 核心不变量

- **状态与冲突拦截**：仅加载 `active` Background、`active` 且不在 `histories/drafts/` 的 History、`verified` Skill 和 `active` Recipe；`add_l1_ids` 不可绕过状态规则；同项目存在多个 `active` History 时直接报冲突停止。
- **结构化历史渲染**：`<history_decisions>` 仅渲染 `active` 决策、`open`/`in_progress`/`blocked` 任务和 `open_questions`，`superseded` 决策与 `done` 任务写入 `debugger.excluded`。
- **V1.2 Token 预算**：总预算 `total` 依次取 `--token-budget`、Recipe、`settings.yaml` 的 `compiler.default_token_budget`（默认 8000）。`total` 包含固定开销 `F = sum(max(reserve, actual))`，各层上限独立生效；必需项超限抛 `TokenBudgetError`；可选项按 `high` 优先、同级先 L1 后 L2、再按声明顺序整项装载（不截断资产）；最终整包渲染后再次估算，超限时逆序弹出可选项。
- **固定渲染顺序与安全转义**：所有动态内容经统一 XML 转义，`<security_notice type="package_level_trust_notice">` 位于首位，`<methodology_skills priority="strict_follow">` 始终位于正文最后。编译产物不可变保存于 `packages/<vault>/<package_id>.md`。

## 5. 项目声明与逻辑任务（M1.3）

`compile_context` 未传 `project_dir` 时从调用时的当前目录查找。查找会逐级检查入口目录和祖先，拒绝符号链接、Windows 目录联接及其他重解析点。普通 `.cw/` 目录缺少 `project.yaml` 时继续在允许范围内向上查找。读取声明时复核文件句柄与路径是否指向同一普通文件。

默认分支查询在已校验的目录运行，子进程不继承 `GIT_*` 环境变量，防止 Git Hook 将查询指向其他仓库。任务名拒绝 Windows 盘符路径，包括 `C:/work` 和 `C:work`。

在仓库根目录放置 `.cw/project.yaml`（随仓库提交，不含路径或密钥）：

```yaml
format_version: 1
vault: work                  # 只用于与启动绑定核对，不授予权限
project: context-workbench   # 与资产 Frontmatter 的 project 一致，不含斜杠
default_recipe: recipe-cw-dev   # 可选，裸 ID，只在绑定 Vault 解析
```

```powershell
# 缺省从当前目录向上查找到 Git 仓库根；不在仓库中时只检查该目录
uv run cw compose --vault work --task "继续上次的任务"
# 指定查找目录与逻辑任务名（缺省取当前 Git 分支）
uv run cw compose --vault work --task "继续上次的任务" --project-dir ../repo --task-name feat/CW-012-review
```

注意：`--task` 仍是当前任务描述，逻辑任务名用 `--task-name`（V1.3 草案中的 `--task` 与既有参数冲突）。

| 环境 | 行为 |
| --- | --- |
| 声明合法、任务可解析 | 未指定 `--recipe` 时用 `default_recipe`；Debugger 的 `project` 记录 `task_key` 与来源（`explicit` 或 `branch`） |
| 无声明 | 照常编译，不使用项目默认值，记录 `no_project` |
| 有声明、无任务（detached HEAD、无提交、非 Git、Git 不可用） | 仍可用 `default_recipe`，记录 `no_task_key`，可用 `--task-name` 显式指定 |
| 声明无效，或 `vault` 与 `--vault` 不符 | 拒绝编译，不会切换 Vault |
| 显式任务名为空或非法 | 报错，不回退到分支名 |

任务名规则：非空且无首尾空白，不超过 200 字符，各段不得为空、`.` 或 `..`，禁止绝对路径、反斜杠、控制和不可见字符及 `%XX` 编码。`task_key` 为 `project/task`，项目由声明决定，调用方不能指定其他项目。任务决定注入哪份交接单，见 §6。

## 6. 工作状态层（交接单）

能确定 `task_key` 时，编译默认读取该任务最新的未过期交接单，放在参考资料与 `<current_task>` 之间的 `<work_state trust_level="unreviewed_work_state">` 中，`<methodology_skills>` 仍是最后区块。`cw compose --work-state off` 或 MCP `include_work_state=false` 关闭。交接单未经审核，不进索引、检索和 L1。

```yaml
# config/settings.yaml，以下为默认值
work_state: {ttl_days: 14, max_notes: 1, max_tokens_per_note: 1000, max_tokens_total: 1000}
redaction: {extra_patterns: []}
```

分配次序为必需 L1、必需参考内容、交接单、其他可选项。交接单按新到旧整份纳入或整份排除。Debugger 的 `work_state.diagnostics` 可能为 `disabled`、`no_project`、`no_task_key`、`expired`、`budget_exceeded`、`invalid`（文件损坏或版本过高，已忽略）、`source_unavailable`（获准的可选会话快照未同步，仍可用交接文本）。跨 Vault、项目或任务的引用、快照哈希不符、链接、多硬链接文件或路径形态的 `session_ref` 会使编译失败。`created_at` 超前两天以上或有效期超过 3650 天的文件按损坏处理。读取时会再次脱敏，手工或同步写入的疑似密钥不进入上下文包，并给出警告。写入要求单份不超过 `max_tokens_per_note`，且连同外层标签不超过 `max_tokens_total`。

Agent 经 MCP `record_handoff` / `get_work_state` 读写（见 [Phase 5](phase-5.md)），尚无命令行写入入口。写入时先脱敏，再在任务锁内核对 `previous_handoff_id`；脱敏不保证清除全部敏感信息，`state/` 随 Vault 同步前应抽查。
