# 首次连接 Jira

TapData 只在需要读取或写入 Jira 时要求连接 Atlassian。安装和分析现有材料可以先进行。Agent 会检查当前会话能否调用插件，缺少配置时引导你本人登录。无需提供密码或令牌。

## Claude Code

在客户端确认项目声明的 Atlassian MCP 并登录。若生成的 `.mcp.json` 缺失，项目目录用 [`project open`](project-entry.md#首次选目录) 刷新，工位用 [`station doctor` 检查后再修复](faq.md#doctor-报接线漂移或-agent-无法启动)。不要手改生成文件。

## Codex

在当前客户端的插件或 MCP 设置中启用 `Atlassian Rovo`，按提示登录。回到任务对话，让 Agent 重新核实 Jira 身份和任务访问权限。

## 权限与环境

同机同用户可由客户端复用登录态。容器、远程主机或其他系统用户请分别登录，勿复制用户配置或令牌。Agent 不自行安装插件、写全局设置、保存凭据或绕过认证。

连接成功不扩大任务授权或平台权限。必需项见[工具清单](../../adapters/tools/mcp-requirements.json)。GitHub 工具按任务与授权选用。
