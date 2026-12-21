# Phase 1 使用与验证

> [V1.3 评审稿](spec-v1.3-proposal.md) 尚未生效。§01 拟新增文件版本检查与只读 doctor。§05 拟为会话导入提供唯一的新建例外。现有索引仍不写原文，恢复时需提供 Recipe 依赖的文件。

从 [快速开始](../README.md) 建立数据目录。运行 `uv run cw --help` 查看命令。重复执行 init 会补齐目录和索引表，保留已有配置与资产。默认不绑定 Vault，需要时可在 config/settings.yaml 将 default_vault 改成 work 或 personal。

## 文件与状态

| 目录（相对业务 Vault） | 格式 | 可用状态 |
| --- | --- | --- |
| backgrounds/ | Markdown | draft、active、archived |
| histories/、histories/drafts/ | Markdown | draft、active、archived |
| skills/ | Markdown | draft、verified、deprecated |
| recipes/ | YAML | draft、active、archived |

每项资产一个文件。常规资产直接放在上述目录，History 草稿放在 `histories/drafts/`。Markdown 使用 YAML Frontmatter，Recipe 使用独立 YAML。字段见 [V1.1 第 2 节](spec-v1.1.txt) 与 [V1.2 工程修订](spec-v1.2-proposal.md)。示例中省略的哈希需要换成完整 SHA-256，来源路径使用正斜杠，不能写入 vault 字段。按 V1.2，资产按 `(vault, id)` 联合唯一：不同 Vault 允许同名 ID，同一 Vault 内重复 ID 会报告两个冲突文件并回滚事务。Recipe 中的裸 ID 仅解析当前 Vault，共享 Skill 必须显式写为 `shared:<id>`。

- personal 和 work 分别只能读取自身及获准的 shared 资料。配置中的 allowed_source_scopes 可以缩小范围。禁用共享 Skill 时将 shared_asset_types 改成空列表。
- 共享发布由用户审核内容后，将 verified 的单文件 Skill 副本显式放到 `vaults/shared/skills/`，并声明 `provenance`（`private_retained` 须带 `publication_id` 且省略 `source_course`；`shared_source` 须带 `source_course` 与 `shared` Scope 的 `source_refs`）。`vaults/shared/skills/` 中出现未发布、非 verified、缺发布字段或夹带私有引用的文件会按 fail-closed 策略中止并回滚索引。手工发布时还要核查正文、标签、示例。未实现自动脱敏。
- 当前检索用于管理资产，本库会显示草稿和历史状态（含 `histories/drafts/`）。共享区仅显示通过发布校验的 verified Skill。正式编译时的状态筛选留给 Phase 3。

## 刷新与查询

修改文件后重新执行 `cw index --vault work`。索引在单个事务内更新。assets 是当前范围内的资产数，updated 是本次写入或替换的资产数，documents 是支持的原始文件数。删除或变更文件后，搜索会跳过已失效内容。添加 `--rebuild` 重建获准范围，其他业务 Vault 的私有索引保持不变。删除整个 context.db 后，需对两个 Vault 分别执行索引。

原始资料放入 sources/<scope>/ 下。每次索引重新扫描获准范围的 Markdown、TXT、PDF 和 DOCX，按文件字节计算哈希，不改写原文。加 `--list-docs` 可获取 doc_id、Scope、相对路径及哈希。首次编写 Recipe 时先索引原文，再填入返回的 doc_id。当前会校验 Recipe 所列全部引用是否可见，缺失或越权都会停止索引。来源引用校验范围和路径，历史哈希不要求与原文件当前版本一致。

`cw search "关键词" --vault work --type skill --limit 5 --json` 使用 jieba 和 SQLite FTS5 进行词项检索，多词要求同时命中。可省略类型，limit 允许 1 至 100。仅搜索资产，原始文档全文不进入 FTS。Token 数是 cl100k_base 估算值，保存在索引中，不回写资产文件。

索引文件含资产文本，请按私有数据保护。Vault 边界适用于 cw 命令，不隔离能直接读取整个本地目录的操作系统用户。工作区内拒绝符号链接、越界目录联接及多硬链接文件。

## 实现与验证

- Typer 和 Rich 提供 CLI 与表格，Pydantic v2 校验契约。PyYAML 的安全加载器同时处理配置和 Frontmatter，拒绝重复键并保留 off 字符串，避免为简单头部分隔重复引入解析依赖。
- SQLite 使用 Python 自带模块。jieba 提供中文分词，tiktoken 估算 Token。Hatchling 仅用于构建，pytest 和 Ruff 仅用于开发。当前无模型调用、数据库服务或后台进程。
- 按 [AGENTS.md](../AGENTS.md) 第 5 节执行锁文件、格式、测试和构建检查。CI 覆盖 Windows 和 Ubuntu 的 Python 3.11、3.13。测试使用临时目录和合成资产，符号链接用例需要系统创建链接的权限。
