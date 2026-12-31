# AgenticOps

用 Codex、Claude Code 等 Agent 处理研发任务。AgenticOps 记录任务进度、核对授权和质量证据，帮助不同会话接续工作。

## 研发快速开始

打开一个空目录，新建会话，发送[这条安装请求](docs/usage-guide.md#1-安装)。确认路径后，日常在同一个项目里按问题开会话。Agent 会按需选择和准备工位。

[终端一行安装](docs/usage-guide.md#终端安装) · [已有项目怎么用](docs/usage/project-entry.md) · [升级后接入原工位](docs/usage/update-and-rollback.md#升级后打开项目) · [使用索引](docs/usage/README.md)

## 解决的问题

- 按项目规则检查任务、仓库、分支和授权，保留可恢复的任务状态与验证证据。
- 分开维护项目规则和客户端适配，平台原生权限与服务端保护继续生效。
- 通过 Jira 核实任务，通过 Git 核实代码，通过 GitHub PR 和 CI 核实审查及检查结果。事实、权限或写入结果不明时暂停相关操作。

## 产品架构

```text
Agent → 原生工具 → Git / Jira / GitHub / 构建与测试
Agent → Workflow 检查点 → Project / Policy / Gate 判定 → 状态与证据
```

| 层 | 责任 |
|---|---|
| `contracts/` | 版本化标准请求、判定、操作词表和 Manifest |
| `gate/` 与 `policies/` | 平台无关的上下文、策略和授权判定 |
| `workflow/` | 阶段、授权、CI、证据和恢复等确定性状态逻辑 |
| `projects/<project>/` | Jira、仓库分支、准入、验证和 Runbook 等项目差异 |
| `adapters/` | Agent 指引、启动方式和原生 MCP 接线的无状态声明 |
| `bootstrap/` | 产品根目录、安装、更新和项目工位接线 |

完整的层级边界、产品根目录与工位模型见 [v1 工程架构](docs/architecture/agenticops-v1-architecture.md)。

## 维护者

在独立源码仓库的 `develop` 分支改进产品，参阅[维护指引](docs/maintenance-guide.md)和[项目目标](docs/strategy/project-goals.md)。

## 文档与合同

[文档总纲](docs/README.md) 是现役人读文档的结构入口，按主题导航产品定位、架构、使用维护、安全验证和产品合同。v1 的稳定能力、保护行为与验收证据集中在 [v1 用户故事总纲](docs/user-stories/v1/README.md)；具体工作项、进度、阻塞和验收始终在 Jira 管理，不在仓库维护平行执行计划。

旧版 AgenticOps 的设计、合同和操作说明固定在 Git Tag `v0.7`；现役 v1.x 架构在 `develop` 分支演进。
