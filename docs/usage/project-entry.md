# 在同一项目处理多个任务

日常只打开已确认的项目目录。刚开始用 AgenticOps 时，先按[快速上手](../usage-guide.md)安装。已有工位可以原地继续使用。

## 每条会话处理一个问题

| 你在项目里说的话 | Agent 的动作 |
|---|---|
| 甲会话“分析这段日志” | 先分析已有材料，无需 Jira 号、工位或业务源码。 |
| 甲会话“这就是 TAP-101，继续修复” | 查 Jira 和已有成果，优先回到原工位。 |
| 乙会话“接管 TAP-102” | 选择另一个兼容的空位，必要时在项目外初始化。 |
| 乙会话“PR 已合并，补齐 Jira” | 核实合并、版本和测试证据，[集中预览](quality-checkpoints.md#独立补录-jira-事实)，确认一次后按授权补写。 |

同一张票已有会话在办理时，回到原会话。处理不同的票时，支持独立执行和回传的客户端会把进度、方案和验收带回各自对话。若客户端做不到，Agent 会给出已检查的工位路径和接续请求，有启动命令时也可在外部终端执行。

## 首次需要配置时

- 访问 Jira 时按[客户端提示](mcp-setup.md)登录 Atlassian，无需把凭据发给 Agent。
- 准备代码时检查对应仓库权限。创建分支前若缺少身份，先用 `git config --global --get user.name` 核实。经本人确认后再设置全局用户名，由 Agent 在目标工位执行 `./agenticops station identity` 并复查。只读分析可继续。

## 首次选目录

从空项目安装时使用你打开的目录。从安装目录首次打开 TapData 时，默认建议 `~/AgentProjects/TapData`。可以在任意目录运行以下命令。自定义安装时替换命令路径。

```sh
~/.agentic-ops/agenticops project open --project tapdata
```

输入 `y` 确认，回车推迟，或输入另一个绝对路径重新预览。新目录要独立且为空。确认后用客户端打开输出的完整路径。也可从交互终端执行 `~/.agentic-ops/agenticops project start --project tapdata --agent codex` 打开项目概览。

- `AGENTIC_OPS_PROJECT_DIR` 只预填首次位置。换址使用 `--path <绝对路径>`，保留原目录。原目录丢失要重新确认，遇到链接或人工改动先核实原件。
- 非交互调用加 `--json`。收到 `confirmation_required` 时展示安装、项目、完整路径和工位概览，明确确认后才执行返回的 `confirmation_command`。绑定变化后重新预览，按[安装步骤](agent-guided-install.md#确认并核验项目)回读。目录已就绪不代表当前会话已加载新指引。

## 已有工位和新工位

Agent 按同一安装的登记找回分散工位，不搬迁、不扫描全盘。需要自选新位置时见[手动创建和启动工位](station-materials.md#手动创建和启动工位)。正式接管才按项目要求准备独立源码，源码池只用于加速。

| 遇到的问题 | 处理方式 |
|---|---|
| 原工位没有出现在列表里 | 用原安装的 `station status` 和 `station doctor` 核实路径。仅缺单条登记且绑定完整时，经授权执行 `station repair --station <原路径>` 并复查。 |
| 工位离线、归属冲突、初始化中断 | 用 `station list --json` 核对挂载、身份、原任务和生成文件。先恢复原件，核实前不另派写入。登记整体丢失或损坏时由维护者恢复完整登记。 |
| 失效登记阻碍选位 | 确认原件失效且没有遗留任务或待核实操作后，经授权执行 `station prune --station <原路径>`，核实提示再确认，保留人工文件并复查。 |

## Agent 如何准备和启动

**只查状态**时执行以下命令。将票号和客户端替换为实际值。

```sh
~/.agentic-ops/agenticops project status --project tapdata --issue TAP-101 --agent codex --json
```

**需要执行且已获授权**时才用 `prepare`。它可能刷新旧接线或在 `~/AgentStations/` 下创建并检查工位。

```sh
~/.agentic-ops/agenticops project prepare --project tapdata --issue TAP-101 --agent codex --json
```

有原运行或未结操作先回原工位。新票优先复用兼容且已有源码的空位。遇到人工改动或旧 Hook 迁移时保留现场。准备工位不领票、不下载整套源码，也不授予写权限。

核实客户端满足 `worker` 要求，能隔离目录和权限、启动独立交互会话、加载工位指引与技能并回传结果后，才使用返回的 `project start` 命令。仅检测到 CLI、切换 shell 目录、启动同目录子会话或复制身份都不足以保证隔离。

启动器在会话存续期间保留票号和工位。确认启动前被抢占且未执行时可重新准备。结果不明先核实原现场。退出后仍按原工位核实任务归属、交接和未结操作。发现新版时按[更新选择](update-and-rollback.md#启动与任务恢复时的更新选择)处理。
