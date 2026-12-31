# 在当前目录初始化 AgenticOps 项目

## 发给 Agent 的请求

研发可从[快速上手](../usage-guide.md#1-安装)复制请求。已收到安装委托的 Agent 直接执行下列步骤，留在原项目目录，不跟随安装脚本的通用提示另开安装目录。

## 核实环境并安装

1. 核对客户端项目根目录和终端路径。首次绑定须为独立空目录，含隐藏文件也要检查。避开链接、仓库、安装、源码池、工位和其他项目。已有 `.agenticops-project.json` 时核实原绑定，匹配则复用。冲突时保留文件并说明原因，不擅自换址。
2. 检查 Git 和已有安装。系统默认 Python 版本不影响安装。优先核实原绑定或指定位置，默认查 `AGENTIC_OPS_HOME` 或 `~/.agentic-ops`。核对 `.local/product.json` 的模式、来源、分支和实际版本。若不支持 `project open`，按[更新与回退](update-and-rollback.md)核实升级授权并保留原工位及任务。
3. 未安装时执行[终端安装命令](../usage-guide.md#终端安装)，核实安装路径和提交。网页不可读时使用已授权的 GitHub 连接或 Git SSH 从 `git@github.com:tapstate/agentic-ops.git` 的 `main` 读取 `docs/usage-guide.md`。所有临时文件放在项目外。缺环境或[访问权限](../security/git-ssh-access.md)时集中引导补齐，不索取凭据。无法核实来源时暂停下载。

安装器提示缺少 Python 时，向研发展示来源、版本和完整安装位置，确认后才可按[下载说明](git-ssh-install.md#产品专用-python)在原安装脚本参数中添加 `--confirm-python-download`。拒绝或没有回答时停在安装前。不要修改系统 Python、全局 PATH 或项目依赖。

## 确认并核验项目

在最初打开的目录运行。示例使用 TapData，其他项目或自定义安装用已核实的标识和路径。

```sh
"${AGENTIC_OPS_HOME:-$HOME/.agentic-ops}/agenticops" project open --project tapdata --path "$(pwd -P)" --json
```

返回 `confirmation_required` 时，展示安装位置、项目、工位概览和完整路径。换址同时展示新旧位置，保留原目录。明确确认后才执行返回的 `confirmation_command`，路径或绑定变化时重新预览。同址且 `entry_ready=true` 时直接复用。

```sh
"${AGENTIC_OPS_HOME:-$HOME/.agentic-ops}/agenticops" project status --project tapdata --json
```

核对 `entry_ready=true`、`directory`、`project` 和 `product_root`，检查项目指引、客户端技能引用和原工位。没有工位也可完成初始化。此时不建工位、不下载业务源码、不接管任务或写入 Jira。

回报版本、安装路径、项目路径和待处理项。当前会话已加载指引、技能和权限时可继续，否则在同一项目新开会话再核实。
