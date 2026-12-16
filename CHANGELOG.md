# 变更日志

软件版本采用[仓库版本管理规则](AGENTS.md)。工程规范版本独立维护。发布时再将未发布条目归入对应版本并记录日期。

## 未发布

### Phase 1 · 本地资产管理

- 新增 `cw init`、`cw index` 和 `cw search`，支持四类资产、中文关键词检索、文档指纹和 Token 估算。
- personal 和 work 分区检索，支持显式共享的 verified Skill。索引更新失败时回滚。
- 新增 Windows 与 Ubuntu 的 Python 3.11、3.13 验证矩阵。

### 兼容性与恢复

首次建立索引，结构版本为 1，资产 ID 按 V1.1 全局唯一。无旧版数据迁移。索引损坏时先备份工作区，将 index/context.db 移出索引目录，再对两个业务 Vault 分别运行 `cw index --vault <vault> --rebuild`。保留原始资料和资产文件。
