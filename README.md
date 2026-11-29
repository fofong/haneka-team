# Haneka Team

多方人机协同项目交付平台（HongYun Lab · Haneka 产品家族）。

- 定位：基于自研 Haneka Agent 核心的多 Agent 独立角色协作任务交付；群聊是入口，交付和验收是目标。
- 技术方案：`docs/DESIGN-TEAM-NEW-v2-20261128.md`（v2 权威，v1 与评审意见同目录存档）
- 项目真相：`PROJECT_LEDGER.md`
- 上游冻结规范：`~/deploy/Haneka/haneka-market/docs/TECH_SPEC_TASK_EXCHANGE_v0.1.md`（修改须走 ADR）

## 快速开始（开发）

```bash
uv venv .venv --python 3.11
uv pip install --python .venv/bin/python -e .
.venv/bin/haneka-team serve --port 8877
.venv/bin/haneka-team db upgrade --db /path/to/events.db   # Alembic 迁移
.venv/bin/python -m pytest -q tests
```

许可：MIT。
