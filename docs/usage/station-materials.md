# 工位源码与持久材料

从[项目会话](project-entry.md)处理任务时，Agent 会自动选工位。这里供需要指定工位路径、查看源码或管理材料时查阅。旧安装先核实[当前版本支持的操作](update-and-rollback.md#目标设计与当前实现)。

## 手动创建和启动工位

仅在需要自选位置时操作。示例在安装、项目目录、源码池和业务仓库之外新建独立工位。

```sh
~/.agentic-ops/agenticops station init --station "$HOME/agenticops-tapdata" --project tapdata
~/.agentic-ops/agenticops station doctor --station "$HOME/agenticops-tapdata"
```

首次必须用 `--project` 指定安装中已有的项目。未指定 `--agent` 时接入全部可用 Agent。已有工位默认复用原绑定。`init` 和 `repair` 不能换项目。需要换项目时，按原版本[完成任务退出、核实材料并显式注销工位](task-authorization.md#清理与退出)后再初始化。

检查通过后，在交互终端启动 Codex。使用 Claude Code 时把最后的 `codex` 换成 `claude`。

```sh
cd "$HOME/agenticops-tapdata"
./agenticops station start codex
```

- 在工位内，单工位命令默认使用当前路径，可用 `--station` 指定目标。批量操作须显式指定 `--all`。
- `station start --help` 不访问工位。自动化启动须显式传入 `--non-interactive` 和对应 Agent 支持的非交互参数。
- 首次初始化从全局 Git `user.name` 读取可用于分支的 `git_name`。缺失时按[身份配置说明](project-entry.md#首次需要配置时)补齐。新工位不生成通用 Hook。旧 Hook 需[确认迁移](faq.md#提示旧-hook-或工位代际不兼容)。

## 查看工位基本信息

在工位目录执行 `./agenticops station status`，查看工位路径与标识、绑定应用目录、应用版本、项目、Agent、源码池、状态代际、登记状态和当前任务的运行、状态与阶段。跨目录使用 `<product-root>/agenticops station status --station <工位目录>`，需要机器可读结果时追加 `--json`。

要为另一个 Jira 任务选位，运行 `<product-root>/agenticops station list --json`。按绑定产品根查询，原任务沿在用工位恢复；同项目候选中可自行选择。只有已登记、可读取、兼容且无当前任务、未完成操作或其它会话占用时才返回 `available_for_takeover=true`。这是一份查询时的观察，实际接管仍需持锁核验 Jira 归属、源码和运行现场；竞争失败后重新选位，保留在用工位。

需要查磁盘时运行 `station status --disk-usage --json`。分别返回源码、任务运行目录及共享源码池的目录分配量（KiB），不跟随目录内的符号链接；缺失或不可读单列。默认选位不遍历文件。写时复制块可能重复计入，多个工位共用的池也只应统计一份；实测新增物理占用应看同卷前后差额。

命令只读取当前绑定和已校验任务摘要，不展开任务事实、授权或秘密，不刷新接线、登记或推进任务。空闲工位明确显示无当前任务；绑定不匹配、状态损坏或旧模式 epoch 不兼容时失败并保留现场；新版功能校验模式按当前材料合同读取。应用版本允许显示 `-dirty`，查询不代表 doctor 检查通过或任务已验收。

源码池是安装目录保存的可选配置，默认位于 `~/.agentic-ops-repos`。初始化工位时，显式 `--source-pool` 优先；未指定时使用安装目录配置。它只用于工位下载加速：`repositories/<owner>/<repo>.git` 是 bare 缓存，接管时先下载缺失仓库或刷新已有缓存，再通过本地传输在 `source/<owner>/<repo>` 创建或更新独立 Git 仓库并冻结完整基线；活动修改仓另行登记。

初始化只生成空工位接线，接管时才准备选定的源码。各工位拥有完整对象和独立 Git 元数据，origin 保留真实远端，不使用 linked worktree、硬链接或 alternates。缓存丢失不影响已准备工位的本地开发；下次需要刷新时重新下载入池。下载失败保留任务操作供原请求重试，不把旧缓存视为最新远端事实。

`full-application` 是完整应用源码集的 Profile ID，不是自动应用启动方案。接管成功及 `source_prepared` 只代表源码准备；空 runtime 的存在不证明工具链、有效配置、数据库、构建或应用健康可用。实际运行仍按任务方案和项目 Runbook 独立执行、验证，边界见[工位合同](../architecture/single-task-station.md)。

共享同一源码池的工位复用缓存；同名仓库绑定唯一 origin，origin 不一致时失败关闭，不自动隔离。每个池内仓库在刷新和传输期间加锁。工位 purge 保留源码池；缓存不保存任务状态或验收证据。

`task.py takeover`、`repository add/amend` 和 `repository context` 默认只展示操作身份和步骤进度，不展开下载时记录的所有远端分支。`repository context` 仍保留完整工程冻结基线、任务仓库及路径；排障或恢复需要完整回执时使用 `repository context --full --issue-key <key> --dir <station>`。摘要只影响 CLI 显示，操作日志、Python 接口及旧工位状态不变；不以摘要代替实际源码或外部结果核验。

## 中央共享 Wiki

`bootstrap/shared-repositories.json` 登记共享仓库来源与分支；TapData 的 Profile 通过 `wiki_repository: tapstate/wiki` 引用 `git@github.com:tapstate/wiki.git` 的 main，不另设 wiki.json。完整共享副本位于源码池的 `shared-repositories/tapstate/wiki`，与 bare 下载缓存分离；同一源码池下的多个工位共用。它是普通完整 checkout，供只读文件查询；bare 缓存继续只服务下载加速。

研发在工位修复时按需显式运行以下命令；它只准备该工位所属项目登记的 Wiki：

```sh
agenticops station repair --station <工位目录> --ensure-wiki
```

底层共享仓库也可由维护者直接操作（脚本默认使用自身所在 Product Root，也可通过 `--product-root` 指定）：

```sh
python3 <product-root>/bootstrap/shared_repositories.py ensure --repository tapstate/wiki --source-pool <station.source_pool>
python3 <product-root>/bootstrap/shared_repositories.py update --repository tapstate/wiki --source-pool <station.source_pool>
python3 <product-root>/bootstrap/shared_repositories.py status --repository tapstate/wiki --source-pool <station.source_pool>
```

ensure 只在缺失时借助源码池准备独立副本，已有副本仅核验；update 才联网刷新并仅快进 main；status 只检查本地状态。TapData 的 Profile 启用 `wiki_update_before_takeover`：每次新接管在既有 AgenticOps 版本检查及接管预检通过后、创建 operation/run 和下载业务源码前，自动 ensure 后 update，缺失时准备、已有时快进到本次获取的远端 main。原 run、在途操作恢复及已完成请求重放跳过；其它项目未启用时保持原行为。初始化、会话启动和技能查询不单独触发 Wiki 更新。更新成功显示本次核验提交，失败明确报告未更新到最新并保留现场，继续不依赖 Wiki 的工作；使用 Wiki 前仍须通过 status 核验，不将失败解释为旧副本可用。已有未知目录不会自动采用；本地修改、身份错误、分叉或未完成 Git 操作需要研发处理，不自动 reset、stash 或强制覆盖。管理并发时拒绝忙碌仓库；查询一次固定一个临时提交读取，避免混读更新前后内容，不保存任务 Wiki SHA。

准备使用临时目录核验后发布。更新失败不等于工作树仍可用：fetch 失败通常保留原 HEAD，checkout 中断必须先经 status 核验并由研发修复。管理器不自动清理共享材料、不运行 Wiki init、脚本或 Hook；不提供操作系统级只读隔离。

Wiki 不是任务工程，不进入 engineering_baseline、源码仓库版本配套或发布验收。技能需要业务源码时只读项目 source 中的任务对应工程。共享材料不属于工位 purge 范围；显式 Wiki 准备不改变 `.agenticops` 状态协议，现役工位 epoch 以机器契约为准。

## 已有源码

已有目录必须是独立真实仓库、origin 与项目目录一致、没有共享对象依赖，且接管前源码洁净。来源不符、符号链接或未知材料不会被覆盖。不能把另一个工位的 .agenticops 复制过来当新工位。

## 清理后复用

station purge 调用本版退出脚本后移除接线和绑定，保留 source/config 和旧工位 archive（若有）；Product Root `.archive/` 始终不在工位清理范围。原路径重新生成时，对非空真实工位材料明确使用 init --reuse-materials；runtime 必须为空。参数不授权覆盖源码、导入秘密有效配置或复用旧证据。新任务仍按自己的版本解析与验证，不把保留分支自动视作已授权任务。

旧版源码池作为非托管材料保留，不由新版本迁移或删除。旧工位的退出顺序见[更新与回退](update-and-rollback.md)。

## 空闲工位源码刷新

在未接管任务且没有未完成工位操作时，执行 `agenticops station source-update`，将 source 下已准备仓库的项目开发分支快进到远端最新；使用 `--repo tapdata/tapdata` 只刷新指定仓库，使用 `--station <目录>` 指定工位。开发分支取自各仓 Profile 的 `dev_branch`，不统一假定为 develop，不刷新中央 Wiki 或改写任务基线。

命令逐仓核验身份、分支及干净状态。存在未提交或 ignored 产物、本地独有提交、分叉、非开发分支或未完成任务时保留现场并报告，不能自动 reset、stash 或覆盖。批量刷新保留各仓结果：一个仓库失败不撤销其它已完成的快进，再次运行可继续。尚未准备的仓库不会自动克隆；接管仍按完整工程准备机制执行。
