# AgenticOps 快速上手

已有项目可以直接[开始工作](#2-开始工作)。也可以选择[终端安装](#终端安装)或[升级后接入原工位](usage/update-and-rollback.md#升级后打开项目)。

## 1. 安装

新建空目录，例如 `~/Work/TapData`。用 Agent 客户端把它打开为项目，新建会话，发送下面这句话。

```text
请按 https://github.com/tapstate/agentic-ops/blob/main/docs/usage/agent-guided-install.md 安装 AgenticOps，把当前目录设为 TapData 项目入口。网页打不开时请用 Git SSH 读取同一文档。
```

**确认 Agent 展示的完整路径。** 以后就打开这个目录。Agent 会复用已有安装，缺配置时引导你补齐。如果当前会话还没加载项目指引，在同一目录新开会话即可。

## 2. 开始工作

**一个问题开一个会话。** 有任务号，直接说“接管 TAP-123”。还没建票，可以先说“帮我分析这段日志”。已有分析、分支或 PR 时，把相关材料一起发给 Agent。

Agent 按需找回或创建独立工位。能在原对话办理时，方案、进度和验收都回到这里。客户端不支持时，按提示打开指定工位。首次用到 Jira 再[登录 Atlassian](usage/mcp-setup.md)。

你负责确认业务方案、风险和验收。提交、推送和合并仍需相应授权。

<a id="2-创建项目工位"></a>

[多会话示例](usage/project-entry.md) · [手动建工位](usage/station-materials.md#手动创建和启动工位) · [常见问题](usage/faq.md) · [更多操作](usage/README.md)

## 终端安装

已由 Agent 安装的用户可跳过。自行安装请准备 Git 和[仓库 SSH 读取权限](security/git-ssh-access.md)。在 macOS 或 Linux 的 Bash 或 Zsh 中，从任意目录执行一行。

```sh
(d=$(mktemp -d) && trap 'rm -rf "$d"' EXIT && git clone -q --depth 1 -n -b main git@github.com:tapstate/agentic-ops.git "$d" && git -C "$d" show HEAD:bootstrap/install.sh > "$d/install.sh" && bash "$d/install.sh")
```

安装程序优先复用本机 Python 3.12，找不到时会请你确认是否下载到安装目录。无需切换系统 Python，也不会下载业务源码。[自定义路径](usage/git-ssh-install.md) · [用 gh 获取脚本](usage/gh-one-click-install.md)

## 安装目录会话

用 Agent 打开安装输出中的目录（默认 `~/.agentic-ops`），发送 **帮我初始化并打开 TapData 项目。** 确认项目位置后，在这个项目里[开始工作](#2-开始工作)。

安装目录用于检查版本、配置项目、诊断环境和[管理更新](usage/update-and-rollback.md)。在这里收到业务请求时，只把请求和票号交给对应项目。

<details>
<summary>Agent 如何从安装目录打开项目</summary>

核对 `.local/product.json` 的安装模式、路径与提交，按 `projects/*/profile.json` 定位项目。TapData 使用 `./agenticops project open --project tapdata --json`。按[选目录说明](usage/project-entry.md#首次选目录)预览、确认并复查目录及工位。支持代开时按请求打开，否则给出完整路径。旧版没有该命令时可继续使用原工位，升级前核实停写范围和授权。

</details>
