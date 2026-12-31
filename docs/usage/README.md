# AgenticOps 使用索引

第一次使用，从[空目录安装](../usage-guide.md#1-安装)。已有项目，直接[开会话处理任务](project-entry.md)。以下按遇到的问题查阅。

## 安装与配置

| 我想做什么 | 去哪里看 |
|---|---|
| 把当前空目录设为项目 | [发给 Agent 的请求](../usage-guide.md#1-安装) · [Agent 执行步骤](agent-guided-install.md) |
| 在终端安装 | [一行命令](../usage-guide.md#终端安装) · [自定义路径与来源](git-ssh-install.md) · [使用 gh 获取脚本](gh-one-click-install.md) |
| 从已安装的产品打开项目 | [安装目录会话](../usage-guide.md#安装目录会话) · [选择或更换项目目录](project-entry.md#首次选目录) |
| 首次连接 Jira | [在 Codex 或 Claude Code 登录 Atlassian](mcp-setup.md) |
| 升级后找回原工位 | [升级后打开项目](update-and-rollback.md#升级后打开项目) · [核实分散工位](project-entry.md#已有工位和新工位) |

## 处理任务

| 我想做什么 | 去哪里看 |
|---|---|
| 同时处理多张票 | [每条会话处理一个问题](project-entry.md#每条会话处理一个问题) · [工位准备与交接](project-entry.md#agent-如何准备和启动) |
| 接管、续办或补录 | [接管完整工程](task-authorization.md#接管完整工程) · [按 Jira 接续](task-authorization.md#从-jira-任务接续) · [独立补录](quality-checkpoints.md#独立补录-jira-事实) |
| 暂停任务，稍后恢复 | [任务存档与恢复](task-archive-and-resume.md) · [升级后继续](update-and-rollback.md#任务处理中升级后继续) |
| 确认实施或修订方案 | [实施授权与续签](task-authorization.md#实施授权) · [设计前修订范围](task-authorization.md#设计前修订已登记范围) · [同周期返工](task-authorization.md#同周期方案返工) |
| 查看 Jira 记录 | [参与方式与阶段进展](quality-checkpoints.md#按任务梳理参与和阶段进展) · [工时](quality-checkpoints.md#工位自动工时登记) · [同步异常](quality-checkpoints.md#同步待办与有限回执恢复) |
| 确认方案与 Jira 字段 | [功能方案](quality-checkpoints.md#功能方案完整性与一次决策包) · [Jira 决策](quality-checkpoints.md#jira-全流程统一决策包) · [TapData 任务指引](../../projects/tapdata/skills/tapdata-task/SKILL.md) |
| 验证代码和测试 | [质量检查与证据](quality-checkpoints.md) · [共同验证材料](quality-checkpoints.md#共同验证材料) · [TapData 构建与测试](../../projects/tapdata/runbooks/build-test-and-local-run.md) |
| 提交 PR 或结束任务 | [同步来源](task-authorization.md#pr-前同步检出来源) · [正文发布与回读](quality-checkpoints.md#pr-正文发布与回读) · [提审](quality-checkpoints.md#pr-ready-核对) · [等待合并](task-authorization.md#完成预检与等待合并) |

## 工位、升级和排障

- [工位源码与材料](station-materials.md) · [手动创建和启动工位](station-materials.md#手动创建和启动工位) · [查询工位](station-materials.md#查看工位基本信息) · [刷新空闲工位源码](station-materials.md#空闲工位源码刷新)
- [更新与回退](update-and-rollback.md) · [确认或暂缓更新](update-and-rollback.md#启动与任务恢复时的更新选择) · [旧版本恢复](update-and-rollback.md#同-epoch-恢复与跨-epoch-切换的目标入口) · [部分克隆](update-and-rollback.md#部分克隆更新与材料准备) · [刷新技能](update-and-rollback.md#共享-skill-资源与接线)
- [清理与退出](task-authorization.md#清理与退出) · [清理后复用](station-materials.md#清理后复用)。清理任务、清理工位、注销工位和卸载环境影响不同，执行前先核实范围及材料去向。
- [常见问题](faq.md) · [反馈给 AgenticOps](problem-feedback.md) · [Jira 工具与认证](quality-checkpoints.md#jira-原生工具选择与认证) · [质量输入预检](quality-checkpoints.md#质量输入预检) · [源码核验](quality-checkpoints.md#源码定位与实时核验)

旧安装先核实[当前支持范围](update-and-rollback.md#目标设计与当前实现)。术语见[词汇表](../glossary.md)。

<details>
<summary>维护者参考</summary>

- [维护指引](../maintenance-guide.md) · [从 Jira 接续维护任务](../maintenance-guide.md#从-jira-接续维护任务) · [处理反馈](../../skills/shared/ao-feedback/SKILL.md)
- [工位合同](../architecture/single-task-station.md#任务生命周期目标合同) · [兼容清单](../../contracts/station-state-compatibility.json) · [生成与升级分层](../architecture/agenticops-v1-architecture.md#7-生成清理与升级分层)
- [生命周期协作](../maintenance-guide.md#生命周期协作规范) · [数据管理](../development-data-lifecycle.md) · [依赖修补](../maintenance-guide.md#外部依赖检查与修补继续) · [技能维护](../skill-maintenance.md)

</details>
