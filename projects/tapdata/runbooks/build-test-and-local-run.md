# TapData 构建、测试与本地运行

> 项目适配：`tapdata`

本文用于帮助 AIAgent 在 Tapdata 任务中选择构建、测试、本地启动和日志检查方式。命令是参数化示例，执行前必须用目标分支配置校验。

[IT（Integration Test）](../../../docs/glossary.md) 指 TapData 的集成测试。本文维护 IT 的分析、设计、编写、执行、报告核对及缺口处理；质量材料以[共同验证材料](../../../docs/usage/quality-checkpoints.md#共同验证材料)为准。测试规范按需查询中央共享 Wiki，再核对当前工位 source；不使用质量配置中的历史知识链接寻找备用副本，不在测试阶段自动准备或更新 Wiki。

工位接管先冻结完整工程，repository context 返回独立 source 仓库；以下构建 cwd 使用这些已核验路径。持久环境配置位于 config，有效配置、Maven local、插件、日志和报告进入唯一 runtime。操作前核验实际路径、资源归属和写入者，禁止写共享 Maven 缓存后声称隔离；归档或退出前登记并核验停止写入者。目录生成不证明真实 TM/FE/Web 已启动，必须以实际健康检查与任务产物加载证据结论为准。

## 业务构建入口

应用构建入口由 `tapdata-enterprise/build/build.sh` 维护，连接器入口由 `tapdata-connectors-enterprise/build/build.sh` 维护。源码根目录是入口所属仓库的父目录，由脚本自身路径定位，不依赖调用 cwd，不接受另一个源码根，不自动 fetch、checkout 或修改分支。应用入口编排应用与默认 mysql、dummy、postgresql、mongo 四个连接器；连接器入口只处理一个明确选择及其必要依赖，不反向调用应用入口。编译和注册分开，部署与发布不进入业务构建脚本。

两个入口分别检查三个场景：当前分支已有入口时先核验其行为并适配；当前没有而 develop 有时，核验并记录所参考的 develop 完整 SHA，在当前业务仓库适配；两者都没有时，从当前 POM、原生命令及已验证装配步骤补齐入口。不得通过包装会操作 Git、全局工具链或发布的旧脚本来复用副作用。develop 只提供参考，是否提交由研发决定；未提交的入口、辅助文件和适配同样是源码成果，清理必须保留。完成适配后再计算源码指纹。

本地 `build-settings.sh` 配置 JDK、Maven、Node、npm、pnpm、并发与内存；仓库只跟踪 `build-settings.example.sh` 并忽略本机文件。可用 `TAPDATA_BUILD_SETTINGS` 指定工位 config 中的本地文件，不把主机路径和秘密提交到仓库。外部统一传递 `--work-dir`、`--output-dir`、`--cache-dir`、`--platform`、`--mode`；现有 Maven 仓库可通过 `--local-repository` 指定。所有输出和缓存使用源码区域外的工位路径。连接器另传 `--connector`，基础别名之外使用 `repository:module-path` 消除歧义。

构建入口记录源码指纹、工具链、参数、是否跳过测试及制品摘要，构建中源码变化则不签发成功候选。完整应用只装配本次所选连接器清单中的已核验 Jar，不复制旧 dist。相同完整候选只在源码、工具链、参数及制品摘要仍匹配时复用；失败候选保留日志，不视为成功。`--skip-tests` 必须在验收中披露，编译成功不等于测试通过。共享下载缓存不属于本期方案，继续隔离各工位本地构建成果。

## Maven 配置与任务本地仓库

Maven 安装级与用户级 `settings.xml` 正常生效，保留镜像、认证、代理和 profile；不复制、修改或归档这些文件。仅本地仓库路径由当前任务覆盖为 `runtime/maven-local`，因此 AgenticOps 的 Maven 计划不会把本任务 Jar 写入共享 `~/.m2/repository`。

每次生成计划、以及执行计划中的每条 Maven 命令前，都重新读取当前 run 的受管路径并保存完整 JSON 到当前交互材料：

```sh
python3 <agenticops-root>/workflow/task.py runtime-path \
  --issue-key <issue> --expected-run-id <run> --name maven-local --dir <station> \
  > <outside-repository>/maven-runtime.json
```

输出绑定 `station`、`station_id`、`run_id` 和 `local_repository`。若任务已归档、run 已变化，或 runtime 路径不是受控真实目录，命令失败，不能执行旧计划。`maven_tests.py` 当前只支持 Maven 3.9.x；传入解析后的绝对 Maven 可执行文件路径，而不是裸 `mvn`。其它 Maven 调用同样使用输出中的 `local_repository`，例如：

```sh
<absolute-mvn> -Dmaven.repo.local=<local_repository> -N -f <module>/pom.xml help:effective-pom -Doutput=<absolute-output>
```

运行 Maven 时不得传 `-s` 覆盖用户 settings，也不得在项目、全局设置或环境变量中依赖另一个 `maven.repo.local`。`.mvn/maven.config`、`MAVEN_ARGS` 与 `MAVEN_OPTS` 可以保留目标工程的其它参数，但实际版本与本地仓库路径必须由清单回读核验。后台或并行 Maven 写入者须先作为 process 资源登记；同一工位不得并行写同一 `maven-local`。

`full-application` 的现役承诺是完整应用源码集准备，不包含自动构建、启动或健康检查配方；`source_prepared` 和空 runtime 都不能作为应用已运行的证据。实际工具链、运行参数与数据库环境须按目标分支及任务方案另行核验，未来自动配方独立设计，不用未消费字段占位。日志、报告和可迁出的产出分别集中到 runtime/logs、runtime/reports 和其它 runtime 子目录；源码中的 target/node_modules 不要求生产前登记，版本 6 重置按实际 Git/文件清单确认保全与处置，不按目录名授权删除，见[任务授权指引](../../../docs/usage/task-authorization.md#清理与退出)。运行资源事实仍通过 workflow/station_resources.py 的 --issue-key/--expected-run-id/--input 登记；外部资源 quiesced 且有回读可先归档，最终释放/清理必须回读 cleaned。归档后仅允许更新既有 external 的清理状态与回读来源，不新增或变更资源身份。

来源：《TapData 产品研发指南（v3.5.4+）》，提取日期为 2026-07-27；移植自 tapstate/agentic-ops（2026-08-27）。

## 执行前确认

开始前必须确认：

- Jira 卡片、目标仓库、问题分支和问题版本。
- 目标分支声明的 JDK、Maven profile、包管理器和构建脚本。
- 变更涉及核心工程、公共库、企业版、连接器还是前端。
- 需要运行的最小测试和跨模块验证范围。

目标分支的 `pom.xml`、`package.json`、构建脚本和 CI 是事实源。手册示例与目标分支不一致时，不得猜测或强行套用。

## 分支修复与测试维护

本节是 TapData 分支修复顺序、测试维护及可回补提交的权威操作指引。基线、授权与用户交接沿用当前任务流程；用例分析、开发和报告按本页核对；结果绑定与缺口处置遵循[共同验证材料](../../../docs/usage/quality-checkpoints.md#共同验证材料)，不新增任务状态或免测规则。

### release 修复路径

所有 release 修复在实施前都必须确认 develop 是否存在同一问题。使用已核验的 develop 源码版本、真实调用链和适用复现或测试依据判断；CI 绿色、无法复现或暂时读不到源码不能单独证明不受影响。未能确认时继续无依赖的分析和复现准备，暂停 release 修复实施，不自动选择先修 release。各仓版本按既有分支对齐结果核验，不把主仓分支名称套给配套仓库。

- develop 存在问题：先完成业务修复、适用集成用例和回归，回读 develop 的验收与合并事实后再接续需要修复的 release。先处理仍维护的报障线，再核对最新实际发布线；目标重合只处理一次。报障线无法回补时，明确原因、升级目标、验证与接续责任，由研发单独确认。
- develop 不存在问题：分析并说明其不受影响的原因，包括已修复、实现不同或场景不适用等源码依据；参考其正确实现，在 release 的任务分支形成最小修复。核对接口与依赖差异，不盲目复制 develop 代码，也不为本问题修改 develop。无法解释不受影响的原因时继续分析，不凭绿色检查猜结论。

回补前给用户提供各仓业务提交的完整 SHA、顺序、必要前置依赖、对应 release 分支、适配或冲突风险和验证方法。用户负责跨分支合入；Agent 不自动 cherry-pick 或代办合并，不把实施授权解释成合入授权。目标是 release 的任务分支，不是直接写受保护分支。回补依赖过重或实现差异明显时，先说明差异并形成适用于 release 的最小适配方案；实质范围或风险变化按原任务授权合同处理。

用户完成后，回读实际仓库、任务分支、提交和差异，核验业务修复及依赖完整，允许适用普通 `test`，没有带入 IT 或无关功能。对回补或直接修复后的 release 实际代码/构建产物做功能验证和必要回归，最终证据绑定实际完整 SHA，再按已有授权创建或更新 release PR。回补结果未知或源码版本不符时只暂停依赖步骤，不假定成功。develop 结果不能代替 release 验证；跨分支待办和对应关系记录在现有 Jira、PR 与任务材料中，不新增台账。

### 开 PR 前的版本影响分析

每个 TapData 缺陷在方案分析时读[飞书客户版本清单](https://tapdata.feishu.cn/wiki/XwbgwKDHAifEObkOxYYcD5LqnWe?sheet=9xipCN)，取得环境、使用状态、Jira 对照版本和登记月份。将「在用」的不同版本列为必查范围，同一版本可复用发布证据，有定制包、补丁或环境差异时分别核对。生产优先，QA 和开发环境的在用版本也纳入。仅计划升级的记录留作后续线索。在用记录缺版本、读取被截断或清单不可用时，说明缺口并继续已有证据支持的工作，PR Ready 前补齐清单范围及版本结论。

以 Jira 初始 `versions` 和报障版本为线索，定位实际构建、根因及触发条件。对清单中的每个在用版本，核对引入、修复和回补是否进入该版实际源码或制品，给出「受影响」「不受影响」或「待核实」及依据。同一证据能覆盖多个版本时可合并取证。涉及连接器或独立模块时，核对制品与 TapData 产品发行的对应关系；表内 Jira 对照版本只用于定位，现场补丁号仍由安装包、镜像或构建记录证明。独立复现、实现和验收仍按相应修复线处理。

- TapData `v4.0.0` 升级架构。3.x 与 4.x 各自判断和修复，不跨代回补。相同症状须分别核对实际触发路径。
- TapData `v4.20.0` 的 TM 与 Engine 升到 Spring Boot 4.0.6。仅在根因确认由该升级触发时，排除更早的回补目标；相似症状本身不足以排除影响。[升级 PR](https://github.com/tapdata/tapdata/pull/3285)

### Jira 回写与换线

缺陷的影响版本步骤使用 `affected_versions`。全新接管保存 Jira 系统字段 `versions`（「影响版本」）的初始值，方案阶段核对证据，获得有效授权后处理。原 run 续接时先查原操作、已有分析与当前字段，直接复用仍有效的结果。跨工位或换线的新 run 从 Jira 评论和字段恢复可验证的事实，为本轮回读，已有正文可复用。接手已 Ready 的 PR 时按实际状态核对并补齐缺项。已有 PR 和 Jira 状态可作为进度线索，版本结论仍以实际证据为准。字段无法读取或无编辑权限时保留待办，只暂停依赖步骤。

标准入口是工位绑定的 `projects/tapdata/scripts/affected_versions.py`。各子命令使用 `--dir <工位> --issue-key <任务> --expected-run-id <run>`，详细参数见 `--help`。

| 节点 | 调用与产出 |
| --- | --- |
| 方案、实施前更新、续接 | `plan` 读取项目清单、比较上次回执，返回 `needs_analysis`、待查 Jira ID、清单缺口和当前交互材料的 `plan_digest`。默认通过原生飞书 CLI，已通过官方入口取得的完整同表快照可传 `--inventory-input`。未变化的版本和根因依据沿用上一回执。换线接续点带有既有覆盖时，明确绑定同一 `basis_ref` 后复用。 |
| 实施、Draft PR 前复查 | 按授权运行 `prepare --plan-digest <摘要> --input <JSON>`，输入实时 Jira `snapshot`。Agent 用返回的原生字段请求和分析评论完成 Jira 写入。字段已齐全直接回读。字段写入或评论结果未知时先查原操作，禁止盲发。字段操作通过 `readback-fields --input <JSON>` 使用原 `operation_id` 和实际快照（原生已明确未写时沿用标准回读合同）。然后运行 `readback --plan-digest <摘要> --input <JSON>`，输入实际 `snapshot` 和真实的 `summary_ref`。 |
| PR Ready | 用 `ready --input <Jira 快照>` 运行原有提审预检。它刷新飞书清单，将清单修订送入原有质量检查。清单缺失、结论待核实或已证实版本未回读时，按 `affected_versions_todo` 回到计划及回写。续接 Jira 提审转换时使用同一轮经核对的 `customer_version_inventory` 和新的 Jira 字段回读。 |

`plan --input <JSON>` 接受 `snapshot`（当前 Jira issue、状态、完整 `versions` 和读取来源）、`basis_ref`（已核实的根因证据）、`assessments`（只需补充有变化或尚缺结论的版本，包含 `status` 和 `source_ref`）以及项目原生 `jira_versions`（`id`、`name`）。已确认相同触发条件和对应制品的批量源码证据可用 `release_evidence` 提供 `repository`、`trigger_paths`、已证实的 `references`（`revision`、`status`、`source_ref`）和按版本索引的 `releases`（发行源码完整 `revision`、映射 `source_ref`）。脚本比较触发路径在已证实和实际发布提交上的内容。对象缺失、源码不同或匹配结论冲突的版本留在待判断项。Jira ID 缺失单独提示补查数据。

脚本沿用 Jira 字段写入意图和影响版本回执。回执保存项目清单链接、修订、在用版本摘要与证据引用，原始客户行不落盘。已有原生回读可由 `external_sync.py impact-readback` 按同一合同导入，不需要新增任务状态。

一个 run 处理一条修复线。同线各仓分别保留候选和 PR，合并授权及验证仍按现有规则。首条实际实施线写 Issue Analysis 和 Fix Details。每轮影响分析、合并、下一条线或升级决定使用原 Jira 评论，其他轮次保留首轮字段正文。

1. 缺陷进入实施后，若 Q2 有效方案授权覆盖 Jira 回写且已有证据，主动执行上面的实施步骤。保留已有有效版本，按已证实的 ID 补齐。开 Draft PR 前复核本轮影响范围和版本回读。回读缺失暂停开 PR，本地分析和验证可继续。
2. 合并后回读本轮全部必要 PR 和本轮验收结果。版本分支按已核验的交付版本追加 Jira `fixVersions`，再回读；develop 计划目标留在评论。评论汇总各仓 PR、合并 SHA、证据、版本待发布及剩余线。将 `issue`（含 `fields.versions` 及实际修复版本的 `fields.fixVersions`）、`source_ref`、`summary_ref`、`fix_version_ids`（develop 用空列表）和 `next_branch`（没有剩余修复线才用 null）交给同一入口的 `line-readback`。在途写入先查原操作。线上表单或 Validator 若提前要求 fixVersions，保留状态转换待办，由 Jira 管理方按合并后写入的口径核实处理。
3. 有下一条线时，复用 [Jira 接续点与任务清理](../../../docs/usage/task-archive-and-resume.md#持久接续点操作)。归档正文回读并清理原 run 后，按下一目标分支接管同一 Jira。在 `takeover --jira-input` 的 Jira 快照中附 `repair_handoff`，包含从同一条评论取得的 `packet` 和归档 `readback`，并按原接管合同核验前一 run 的四项标记与交接。接管在 Jira 已到 Tests Passed 或 Pull Request Submitted 时校验该接续点后继续，再用 `handoff-restore` 接回同一份成果。已合并 PR 的源分支已删除时，核验 GitHub PR Head、合并提交及必要证据仍可取回。下一轮固定新基线和授权，沿用已证实根因和用例，逐线重新验收。整单 Merged 在必修线均验收合并、版本回读与无法回补的处置均齐备后执行，无需等待发布。

### 测试与提交边界

普通 `test` 可随适用业务变更合入低版本 release，须核对目标版本 API、依赖和测试入口。IT 用例、专用 fixture、配置与框架的新建在 develop 维护，不随业务补丁回补。release 运行本线已有且适用的 IT，只允许最小修正本线已有且被本次修复直接影响的 IT，不降低断言强度。结合实际用途、POM 与 CI 入口识别普通测试与 IT，混合目录逐项核对。release 缺少适用 IT 时，使用可用的复现、普通测试、功能验证或 Jira Manual Test，记录覆盖和剩余缺口，并按现有验收处理。

业务变更与集成测试变更必须分开提交，不得混在同一个 commit 中。业务提交包含功能/修复代码、必要生产配置及适用普通 `test`；IT 提交包含集成测试用例、专用 fixture、测试配置及框架调整。同一文件包含两类修改时按用途拆分。业务提交必须能独立构建和运行，不依赖集成测试提交；核对其完整生产依赖。两类提交在同一任务和 PR 中关联审查，集成测试提交依赖哪些业务提交须明确，最终 develop 验证覆盖两者组成的完整 PR Head。

PR 合入后仍须保留可独立回补的业务提交，不得 squash 混合两类提交。开始实施时回读仓库合并设置；只能 squash 时拆成业务 PR 与集成测试 PR，明确关联和依赖。拆 PR 不表示可以跳过组合候选的验证：业务 PR 用已有能力验证，组合候选及最终 develop Head 核验目标集成测试；无法在仓库合入方式下保留提交边界时先完成可审查的拆分方案，不到 release 回补时临时删测试。合入、rebase、强推仍需既有独立授权，不为整理提交擅自改写历史。

### 验收与失败处理

核对两分支都受影响、仅 release 受影响、develop 判断未知、回补冲突或依赖缺失、混合提交及 squash 限制等适用场景。缺陷尽可能以同一场景证明目标版本修复前失败、修复后通过；编译或环境失败不算缺陷复现。release 必须核验实际加载的目标 Jar/产物及相关回归，develop 必须核验目标用例实际执行和有效断言。零用例、跳过、缺报告、旧版本报告不算通过。

CI 失败先区分产品缺陷、合法预期变化、用例错误及环境问题，依据归因修改对应对象；只有预期变化或用例错误时修正用例，保持集成测试独立提交，不放宽断言换取绿色。CI 通过仍检查新增行为是否有有效覆盖。已有质量合同要求的未覆盖范围处置保留真实 NOT_RUN/SKIPPED/UNKNOWN，不以建票、develop 通过或本策略代替具体任务的决定及验收。

## PR 默认审查人

TapData 前端代码 PR 默认请求 Feynman 审查，适用于功能、缺陷及其他前端变更；当前登记的前端仓库为 `tapdata/tapdata-web`。其他仓库包含前端代码时，按实际差异判断是否适用，不把该默认值扩展为后端 PR 的唯一审查人。用户明确指定的审查安排优先；混合前后端 PR 保留必要的其他审查人，不覆盖已有请求或审查记录。

在已授权的 PR 创建或提审流程中应用默认值。请求前核对 Feynman 的准确 GitHub 用户名和目标仓库可请求审查资格；显示名不能当作账号，映射未确认时仅暂停该审查请求并提示补齐，不阻塞无依赖的 PR 准备。PR 作者为 Feynman 时不能请求本人审查，交研发指定替代人。使用原生 GitHub 工具请求后回读 `requested_reviewers` 或对应审查记录，失败或结果未知如实披露，不盲目重发，不把设置审查人当作已通过审查。本规则本身不授权对既有 PR 发出通知。

## 用例缺口判断

功能与缺陷共用此步骤。Agent 在方案分析时建立判断，在代码完成、报告返回或来源分支同步后按最新差异更新；不要求研发列出需要补充的用例。依据包括冻结基线到当前代码的差异、已确认验收场景、受影响 Maven 模块及上层 Jar 消费模块、现有用例的实际断言，以及目标分支的测试框架配置。

按仓库、行为场景和单一测试级别分别记录以下内容，保存到当前 run 的交互材料并引用到现有质量检查项和 Jira 测试总结：

| 内容 | 要求 |
|---|---|
| 测试级别与安排 | 查询 Wiki 的总体设计、层级判定指南及编写排错经验，结合实际被测边界判断级别并解释依据；记录适用文章路径、环境、执行入口、本地与 CI 验证安排，写入同一 Q2 方案的 integration_tests，不复制 Wiki 定义 |
| 变更与预期 | 仓库、代码版本、变更位置、验收来源和预期行为 |
| 已有证据 | 用例路径/方法、实际断言及框架入口；只有名称或执行成功不足以证明覆盖 |
| 判断 | 逐用例标记复用、修改或新增，说明已有断言为何足够或缺少什么；同级可混合三类，框架支持情况单独判断 |
| 范围与缺口 | 应测模块和场景、当前未覆盖内容、补充方式及判断依据 |
| 覆盖报告 | 可回查报告及其源码版本、统计口径；未取得写“未取得”，不得填零或推算百分比 |
| 研发处置 | 仅在需要决策时记录决定来源、原因、接受的未覆盖范围及后续动作 |

复用须证明已有断言覆盖本次行为和相关边界；新增用于尚无目标行为断言；修改用于已有场景的已确认预期发生变化或断言不足。覆盖率只提供线索：执行到某行不证明断言正确，覆盖率高也不免除缺口分析。无覆盖工具或报告时继续静态分析并如实标注，不为统计数字引入新框架。

分别核验框架配置、已有用例和环境；不能以没有用例判定框架不支持，也不能以目录或 POM 存在判定可执行。目标分支实际配置决定目录、命令及报告入口，不维护静态已接入模块名单。源码同步或配置变化后重新检查，仍保留本次实际执行版本。

判断需要编写但框架尚不支持时，Agent 说明缺少的能力、受影响场景和可用替代验证，按[测试编写缺口与 PR 总结](../../../docs/usage/quality-checkpoints.md#测试编写缺口与-pr-总结)交主流程关联 Manual Test 并完成验证，按场景去重创建或复用兼容 Jira 任务，核实分派给项目配置中的负责人并关联手动用例；当前所有 L3 同样处理，不再要求每仓 GitHub Issue。临时查询失败、未提供本地环境等先说明恢复方式，不默认转成编写缺口。已有覆盖充分不要求新增用例；已写未运行单独记录执行缺口。用户接受的缺口仍是未覆盖，不登记为 PASS；验收预期不清、事实不可信时暂停相应判断，不凭实现反推预期。

## IT 用例开发与质量核对

按[分支修复与测试维护](#分支修复与测试维护)确认 develop 测试维护路径后，框架支持且判断需要新增/修改时，Agent 在对应功能或缺陷任务的已授权 develop 工作树内完成，不等待研发补充实现细节，不建立独立 IT 用例任务。复用目标模块已有框架、fixture、命名和报告入口；不以任务便利为理由安装另一套测试框架。Jira 关联测试用例仍须检查；是否在当前会话开发由用户决定。TapTest 仅在用户选择当前会话开发或执行时读取其指引，不强制另建任务。

1. 先从确认预期定义输入、可观察结果、边界与失败条件，再写断言；明确用例验证的行为及其验收来源。新增行为至少覆盖正常路径及与本次变更相关的异常或边界，数量按风险判断，不机械凑数。
2. 用例与代码在同一工作树开发。检查真实调用链、断言、初始化与清理、等待超时和环境隔离；Mock 掉被验证行为的用例不能证明该行为的集成验证。数据库写入使用授权测试资源，失败也应清理本次数据。
3. 优先用同一用例证明旧代码失败、新代码通过。保留旧新源码、用例版本、命令和报告；旧版失败必须落在目标行为断言，编译失败、环境故障或未加载目标 Jar 不能作为缺陷复现。只在隔离目录验证旧版，不回退当前任务或覆盖研发修改。新增 API 无法在旧版编译等情况说明原因，改用边界场景或受控反例检查断言有效性。
4. 定向运行用于调试用例，代码和用例完成后仍执行受影响 Maven 模块全量验证（含上层消费模块），不能用单用例 PASS 替代。记录用例文件版本、代码/Jar 版本及对应报告；用例变更后原结果失效。
5. Agent 再次审查断言是否独立于实现、有无吞异常/空断言/无条件跳过，是否通过放宽比较、扩大超时或修改预期掩盖产品问题。修正用例必须有验收依据；改变已确认验收含义先交研发。报告缺口反馈到上一节重新判断。

按方案中的 cases 逐用例核对实际完成情况，复用关联原用例依据，修改与新增关联完成差异；按场景/级别独立核对执行报告，不能把一个级别或部分用例 PASS 当成全部通过。具体字段和缺口处置只在[共同验证材料](../../../docs/usage/quality-checkpoints.md#共同验证材料)维护。通过现有质量 `item` 将场景关联到用例引用和版本，原生执行后以 `execute` 保存实际结果及报告引用；步骤或预期变化按现有选择确认规则处理，不伪造用户确认。开发完成不等于验证通过，旧版不可执行不等于已经证明旧失败/新通过。Jira 讨论总结实际覆盖、失败及未覆盖范围，不能用描述替换测试讨论。

## PR CI 报告回读

`workflow/ci.py watch` 只观察 PR Checks，不下载报告，也不证明目标用例执行。Agent 使用原生 GitHub 工具回读每个任务仓库当前 PR Head、检查链接和实际运行，按检查链接定位运行，不能用“这个分支最新一次成功”替代本 PR 的事实。

原生 CLI 示例（仓库、PR 和运行编号取本次回读，参数不是固定配置）：

```sh
gh pr view <pr> --repo <owner/repo> --json headRefOid,statusCheckRollup
gh run view <run-id> --repo <owner/repo> --json databaseId,headSha,attempt,status,conclusion,url,jobs
gh run view <run-id> --repo <owner/repo> --attempt <attempt> --log
```

下载实际测试报告到当前 run 的受控交互目录，保留运行编号、attempt、artifact 标识、下载来源、报告文件哈希及执行时间。重跑时核对报告属于本次 attempt，不能混入前次残留；只有工作流成功而无报告时明确“缺报告”。原生日志可能含凭据，Jira 仅写必要的脱敏摘要及可访问引用，不复制原始日志。

逐项核对：

1. PR Head、运行关联的 headSha 与实际构建/测试源码。工作流使用合成 Merge 提交、其它仓库 checkout 或缓存 Jar 时，从 checkout 日志及 Git 事实核对实际提交和 PR Head 的对应关系，并记录各仓源码与实际消费 Jar；不把工作流元数据的 Head 直接当实际测试源码。
2. 目标分支 workflow 的触发、路径过滤、矩阵、profile 和测试命令，与本任务应测模块及场景对照。测试报告列出实测用例、成功/失败/错误/跳过计数及缺失模块；没有目标用例或零用例均不能证明通过。即使其它 Checks 全部成功，也须将集成测试的具体未覆盖范围交研发明确处置。
3. 失败时读取具体断言、异常和必要日志，区分当前变更、已有失败、环境与归因不明；比较基线或进行受控对照，有证据才归因。非当前变更或归因不明交研发决定，不能因 Checks 红色就直接修改代码或用例。
4. 回读期间 PR Head 变化则重新获取当前运行与报告。原报告按原提交保留，不改写为新提交；未结束、取消、跳过、未执行、缺报告与失败分别披露。

对照质量检查项导入实际 `execute` 证据：`origin=ci`，实际用例与代码版本，`source_ref` 指向精确运行/报告。未执行使用 NOT_RUN、跳过使用 SKIPPED；缺报告、零用例或版本不明记录为 UNKNOWN，并在 observation 保留具体原因；不能填 PASS。完全未触发运行时按[共同验证材料](../../../docs/usage/quality-checkpoints.md#共同验证材料)使用 not_triggered，不能虚构 run/attempt；将每项方案 scope 以 method=integration 对应到 verification.results，缺口保留原结果并请求研发确认具体原因和处置。研发确认不等于 PASS，也不解除原验收、PR Checks 和服务端条件。报告总结以 Jira 讨论回写并回读，至少包含各仓代码/测试版本、应测/实测/未覆盖范围、运行和报告链接、结果计数、失败归因与后续处理。评论失败保留同步待办，不丢失本地分析。

### 任务级报告分析

一个任务的所有仓库、PR 均须列入本轮报告清单，缺报告也保留对象。先用 `task.py repository context` 取得当前任务仓库登记，再用原生 GitHub 工具逐 PR 回读 Head、工作流、run、Job、矩阵及上传步骤。只在验证目的、配置和范围相同且存在明确规则时判断运行替代关系；不能挑选成功运行，也不能把不同配置的新运行自动当作旧运行的替代。选择无法确定时保留候选，`selection` 写 `unresolved`。

原生下载应保存 ZIP 到 `interaction-path` 提供的当前 run 路径；可使用 `gh api repos/<owner>/<repo>/actions/artifacts/<artifact-id>/zip` 获取精确 artifact，再用下述脚本直接读取 ZIP，无需解压。权限不足、过期、不存在、上传失败、取消、超时、排队和运行中分别记载；可恢复的网络错误有限重试，其它对象继续处理。上传日志等证据才能证明 attempt，不能从名称或时间猜测；部分 Job 重跑按已有 CI 规则关联各自来源，不伪装成单次完整执行。

`maven_reports.py` 只读取已取得的本地目录、单份 XML 或 ZIP，不调用 GitHub、不执行测试、不选择有效运行、不写任务状态。命令输出 JSON 到标准输出，Agent 将其保存在当前 run 的受控交互路径。退出码 0 仅表示处理结束，包含缺报告和解析失败的正常输出；输入契约无效返回 2，不能把退出码当作测试 PASS。

```sh
python3 projects/tapdata/scripts/maven_reports.py --source <downloaded-artifact.zip>
python3 projects/tapdata/scripts/maven_reports.py --source <module>/target/failsafe-reports
python3 projects/tapdata/scripts/maven_reports.py --input <report-inventory.json>
```

任务清单是可再生的分析输入，不是新增任务事实源。每个对象是一组有独立来源的报告，多个 artifact 分别登记；一个 artifact 可包含多个模块，输出按文件路径保留，不凭文件名猜模块。`context` 保存原生回读的精确版本及运行，`provenance` 保存归属判断及证据，`execution` 分别保存测试退出码、Job/run 状态；未知信息不填写虚构值。示例：

```json
{
  "schema_version": 1,
  "snapshot": {"source_ref": "当前 run 仓库登记及 PR 回读文件", "observed_at": "实际读取时间"},
  "objects": [
    {
      "id": "repo-a-pr-101-job-1-artifact-1",
      "repository": "owner/repo-a",
      "context": {"pr": 101, "head_sha": "完整提交", "checkout_sha": "实际测试提交", "run_id": 1, "job_id": 1, "artifact_id": 1, "artifact_url": "原生回读的下载来源"},
      "selection": "unresolved",
      "provenance": {"status": "unknown", "source_ref": "原生回读记录；attempt 尚未核实"},
      "execution": {"exit_code": null, "job_conclusion": "success", "run_status": "completed"},
      "path": "/absolute/path/to/artifact.zip"
    },
    {"id": "repo-b-pr-202", "repository": "owner/repo-b", "context": {"pr": 202}, "reason": "artifact 已过期"}
  ]
}
```

逐对象输出报告文件哈希、套件和用例、计数、耗时、失败/错误/跳过明细及解析异常。Failsafe 汇总只交叉核对，不重复累加；参数化实例保留名称，无法区分的重复身份报冲突，重试异常保留在明细。任务不生成跨运行去重总计，也不输出验收 PASS。目录/ZIP 中非 Maven 明细 XML 不参与计数；仅支持无命名空间的 Maven testsuite/testsuites，不支持的格式显式披露。压缩文件在内存逐文件读取，限制文件数和大小，拒绝危险路径、符号链接和 XML DTD/实体。异常正文只做常见凭据脱敏且截断，写 Jira 前仍需人工可见内容审查，不复制全部原始报告。

Agent 对照已确定应测清单核对报告完整性；没有清单时只能说“已取得报告的分析完成”。分析结束前再次回读任务成员和各 PR Head，变化的对象记待增量核对，保留已完成结果，不无限追赶。原始文件哈希只证明内容，`input_sha256` 只标识本轮输入，均不认证外部来源。`processing_complete` 表示每个清单对象都有结果或缺失原因，不等于报告完整、测试成功或任务完成。

执行状态和报告计数分开解释：XML 无失败但命令非零、超时或取消时不得称为执行通过；CI 成功但缺报告仍是证据缺口。失败归因需有断言、异常和必要对照依据；跳过原因未记载就说明未知，先分析影响再按现有规则提交具体人工处置。用户接受风险不改写原始失败或跳过。通过现有 `quality.py verification`/`execute` 以 `report_ref`/`source_ref` 引用保存的分析文件，填写逐项真实计数和结果；脚本不自动生成 PASS 或用户接受决定。

TapData 保留底层先合并、上层后合并的流程。本阶段跨仓消费版本只读取已有日志、构件或执行证据：有证据记录到 `dependency_observation`，没有则披露“实际消费版本未核实／跨仓组合尚未证明”，不新增门禁，不改现有验证规则。各 PR 分别通过不代表跨仓组合通过；底层合并后按已有流程分析上层新报告。本能力不补跑、不修改 CI、不推导用例缺口、不实现依赖失效传播。

## 后端工具链

Tapdata 4.x 核心工程当前基线为 JDK 17。执行前记录：

```sh
java -version
<absolute-mvn> -Dmaven.repo.local=<local_repository> --version
```

公共库可能同时声明多个 JDK profile，必须根据目标分支和实际消费工程选择，不得因为核心工程使用 JDK 17 就批量修改公共库兼容配置。

Maven profile 必须从目标分支的 POM、构建脚本或 CI 获取。企业版、DAAS、OSS 等构建不能只依据历史文档中的 profile 名称。

## 构建顺序

### Java 变更影响范围

由 Agent 根据 Git 变更定位模块，核对直接及间接消费其 Jar 的模块（包含跨仓、test/provided/optional 依赖），再确定必测范围。目录聚合 `<modules>` 不等于 Jar 依赖。修改父 POM、BOM、profile 或构建配置时还需检查配置传播；动态加载、反射、脚本引用及缺失模型由 Agent 调查或保守扩大范围，不要求研发补依赖图。

优先使用目标代码、JDK、settings 和 profile 下的 Maven `help:effective-pom`，不自行实现 Maven 继承与属性解析。对每个待分析模块按上一节取得本地仓库后用 `-Dmaven.repo.local=<local_repository> -N -f <module>/pom.xml help:effective-pom -Doutput=<absolute-output>` 采集单模块模型；显式 profile 使用目标分支已有配置。失败时保留解析缺口，不以空依赖继续。该 Maven 操作可能更新当前工位的本地插件缓存，但不执行测试。

多模块或跨仓闭包可使用 `python3 projects/tapdata/scripts/java_impact.py --input <inventory.json>`。输入由 Agent 根据刚采集的模型构造，不进入任务持久状态；每个模块记录模型文件 SHA-256、实际源码完整提交、相对 POM 路径和 profile。工作区有未提交修改时，在任务证据中另记 diff 及模型生成时间；这些字段是采集来源，不是脚本对 Git 实时状态的认证。代码或模型配置变化后须重新采集。

```json
{
  "schema_version": 1,
  "modules": [
    {
      "id": "repository:module",
      "repository": "owner/repository",
      "source_revision": "<完整 Git SHA>",
      "pom": "module/pom.xml",
      "profiles": [],
      "effective_pom": "module-effective.xml",
      "sha256": "<模型文件 SHA-256>"
    }
  ],
  "changed_modules": ["repository:module"],
  "unresolved": ["未取得的仓库或模型、待核实的动态引用"]
}
```

脚本仅对输入模型计算反向消费闭包，分别输出测试候选、构建前置、依赖路径及版本差异；所有 scope 均保守纳入，版本不一致不删除边。Agent 必须核对输入清单覆盖真实消费仓库及适用 profile，将配置传播或动态加载影响补入最终范围。不能把脚本没有列出的模块直接判定为无影响，也不能把候选清单或成功打包作为测试执行证据。

最终报告明确应测、实测和未覆盖模块及原因；选中的 Java 模块内部全量执行集成测试。存在消费版本差异时，执行前证明上层模块使用本次变更构建的 Jar；仅坐标相近或本地已有同名 Jar 不足以证明。

### Maven 模块选择执行与报告

按 Maven 模块处理，不按 FE、TM 或连接器分别建立流程。现有连接器 CI 入口调用 `tapdata/tapdata-it` 的共享 workflow，其自动目录筛选不代替上面的完整影响分析。Agent 将最终确定的本仓模块逐个传入 `maven_tests.py plan`，不重新缩小到直接改动目录。跨仓分别生成清单；同一模块需要运行两类测试时分别生成清单并汇总，不能仅选其中一类后宣称全部验证完成。

核对目标分支有效 POM 和测试内容后选择 `--framework failsafe`（默认，`src/it/java`、`target/failsafe-reports`）或 `--framework surefire`（`src/test/java`、`target/surefire-reports`）。两者都执行所选模块内该框架的全量适用用例。Surefire 结果注明普通或混合模块测试，不能仅因 Maven 成功而宣称集成覆盖。其它布局或缺少对应框架列为覆盖缺口，由 Agent 核实或按研发决定处理；不擅自切换业务分支来寻找测试。

```sh
python3 projects/tapdata/scripts/maven_tests.py plan \
  --repo <connector-repository-root> \
  --module connectors/mysql-connector \
  --module connectors/mongodb-connector \
  --runtime-context <outside-repository>/maven-runtime.json \
  --maven-executable <absolute-mvn> > <outside-repository>/plan.json
```

有已核实 profile 时重复提供 `--profile <name>`。清单绑定当前 Git Head、未提交 diff 和未跟踪文件；存放在仓库之外或已忽略的运行目录，避免记录本身改变源码快照。清单不是新的任务状态，也不授权任何外部操作。

Agent 用原生工具按清单中的 `cwd` 和 `argv` 顺序执行：先 `install -pl <selected> -am` 准备依赖（跳过测试），成功后逐模块运行 `clean test-compile failsafe:integration-test failsafe:verify` 或 Surefire 的 `clean test`，显式启用测试。不对测试命令使用 `-am`，避免把构建依赖误当必测范围；应测的上层模块必须已单独列入清单。不使用单类/方法过滤，不照搬 CI 中关闭 TLS 验证、全局代理或写 settings 的环境操作。

跨仓依赖先按依赖方向在原生工具中完成本次源码的 `clean install`，保留构建前后源码快照、实际命令及成功退出记录。核对版本坐标，不为通过而临时修改消费版本。记录本次构建的 Jar 与实际消费路径：普通 Maven 依赖核对有效测试 classpath；动态插件还需核对下载源及实际加载文件，不能仅看 POM。生成清单时通过 `--dependency-repo <producer-root>` 绑定生产仓库快照，通过 `--jar-pair <built-jar> <consumed-jar>` 核对内容并保存 SHA-256；两者均可重复。内容不一致立即报告，测试完成后源码或任一 Jar 变化会使核验失败。哈希一致只证明两个文件内容相同，不能代替本次构建记录或实际加载路径证据。

执行前核对有效 POM、settings、环境参数中没有额外过滤用例、跳过测试或改变报告位置的配置。`clean` 会清除所选模块构建产物，需确认待保留的日志/证据已另存；依赖准备失败时不得继续使用缓存 Jar 冒充本轮准备完成。数据库、凭据和测试资源必须使用已授权环境；环境未就绪不等于测试通过。模块内能力不支持、框架缺失或非本次变更失败，按研发决定处理并记录。

每条清单命令执行前重新运行 `runtime-path`，并将当次 JSON 原样写入命令记录的 `runtime_context`。记录时间、退出码和命令类型；`toolchain` 还记录从实际 `--version` 输出解析的 Maven 版本。执行记录格式如下（时间、版本和退出码必须取实际结果）：

```json
{
  "plan_id": "<清单 plan_id>",
  "runtime_context": {"station": "<station>", "station_id": "<station>", "run_id": "<run>", "local_repository": "<station>/runtime/maven-local"},
  "commands": [
    {"kind": "toolchain", "started_ns": 0, "finished_ns": 0, "exit_code": 0, "observed_maven_version": "3.9.16", "runtime_context": {"station": "<station>", "station_id": "<station>", "run_id": "<run>", "local_repository": "<station>/runtime/maven-local"}},
    {"kind": "prepare", "started_ns": 0, "finished_ns": 0, "exit_code": 0, "runtime_context": {"station": "<station>", "station_id": "<station>", "run_id": "<run>", "local_repository": "<station>/runtime/maven-local"}},
    {"kind": "test", "module": "connectors/mysql-connector", "started_ns": 0, "finished_ns": 0, "exit_code": 0, "runtime_context": {"station": "<station>", "station_id": "<station>", "run_id": "<run>", "local_repository": "<station>/runtime/maven-local"}}
  ]
}
```

```sh
python3 projects/tapdata/scripts/maven_tests.py report \
  --plan <outside-repository>/plan.json \
  --execution <outside-repository>/execution.json
```

核验会拒绝变更后的源码快照、已声明依赖变化或不同清单的结果；逐模块列出缺执行、缺报告、旧报告、零用例、跳过和失败。只有本轮用例报告计数完整且退出成功时才标记模块通过，未提供结果的模块保留在报告内。解析后的摘要不含测试日志正文或连接凭据。该结论不证明断言质量或测试配置无过滤，Agent 仍须结合原生执行事实核对；这些整体证据由共同流程接入，不在本脚本复制流程门禁。

执行清单为可再生的临时分析文件，当前格式为 3；旧连接器清单需用当前入口重新生成，不保留旧命令兼容入口。不改变 `.agenticops/` 工位持久状态或 epoch。

### 依赖构建命令

多仓任务按依赖方向执行：

```text
tapdata-common-lib
-> tapdata
-> tapdata-enterprise 或其它消费仓库

tapdata-common-lib
-> tapdata-connectors 的公共模块
-> 具体 connector
```

常用命令：

```sh
# 公共库安装到当前工位 Maven 本地仓库
<absolute-mvn> -Dmaven.repo.local=<local_repository> clean install -T1C -U

# 核心工程测试
<absolute-mvn> -Dmaven.repo.local=<local_repository> clean test -T1C <target-branch-profiles>

# 指定连接器及其依赖模块
<absolute-mvn> -Dmaven.repo.local=<local_repository> clean package -T1C -pl <connector-module> -am
```

企业版同时启用目标分支现役的 `enterprise`、`idaas` Profile，例如在原 Maven 参数中加入 `-Penterprise,idaas`。`enterprise` 选择企业实现，`idaas` 选择本地企业版 TM 的资源与运行模式；只启用前者仍可能打入默认 DFS 开发配置。IDE 勾选后刷新 Maven 依赖；CLI 用相同 Profile 重新解析并构建，核验有效 POM、可执行 Jar 内企业模块及生成的配置，不以 Jar 名称判断版本。依赖顺序仍是公共库 → 核心安装 → 企业消费模块；当前分支的原生整包入口可承担同等步骤。

知识来源：[TapData 产品研发指南（v3.5.4+）](https://tapdata.feishu.cn/docx/CJz0dl9x1oJe6kxlx3wcZZL5n1b)的企业版编译与运行章节，2026-10-10 回读并与当前 POM 核对。该指南同时包含历史版本说明；JDK、Node、端口与 OpenSSL 参数以目标源码为准，不将旧示例固定为本版要求。

`-pl` 指定模块，`-am` 同时构建该模块依赖的模块。只有确有反向消费验证需要时才使用 `-amd`。

`-DskipTests` 可以用于临时打包或定位编译问题，但不能作为验证结果。使用该参数后，必须单独执行与变更范围匹配的测试。

## 单元测试与质量检查

先运行受影响模块的最小测试，再根据依赖影响扩大范围：

```sh
<absolute-mvn> -Dmaven.repo.local=<local_repository> -pl <module> -Dtest=<TestClass> test
<absolute-mvn> -Dmaven.repo.local=<local_repository> -pl <module> -am test
```

Sonar 等质量检查必须通过环境变量读取服务地址和凭据：

```sh
<absolute-mvn> -Dmaven.repo.local=<local_repository> sonar:sonar \
  -Dsonar.projectKey=<project-key> \
  -Dsonar.host.url="$SONAR_HOST" \
  -Dsonar.login="$SONAR_TOKEN" \
  -Dsonar.branch.name="$(git branch --show-current)"
```

不得把服务地址、token、密码或研发工程师本机路径写入项目资产、提交信息或运行证据。

### 连接器 CLI 与 Mac Debezium

连接器选择、编译、注册使用 [tapdata-connectors](../skills/tapdata-connectors/SKILL.md)，命令与回读见[开发指引](tapdata-development.md#连接器编译与注册)。先核对本分支 `tapdata-cli` 是否在根 POM reactor 中；未启用时在 CLI 模块独立构建，不修改根 POM 来凑 `-pl`。模块没有继承根 POM 时，根仓库声明与 profile 不会自动传播。依赖解析失败先核对当前模块有效仓库与实际版本坐标，使用已核验仓库准备其声明依赖，保留用户原生 settings，不替换消费版本或拿其它版本 Jar 冒充。

Mac 的 Debezium 失败先定位实际插件和有效配置，不直接排除模块。已在 `tapdata-connectors` 提交 `0b30754dea3685cac6f8edb232d0f886dff47249`、Apple Silicon、JDK 17 验证：PostgreSQL 的 `protoc-jar-maven-plugin:3.8.0` 自动识别 `osx-aarch_64`，因内置 `protoc 3.8.0` 没有该平台二进制失败；根 `apple-silicon` profile 的 `os.detected.classifier=osx-x86_64` 没有解决此插件的检测。该 profile 不能当作所有 Debezium 模块的通用修复，也不能把其它 protobuf 插件的 classifier 配置套给 protoc-jar。

该插件原生支持 `-DprotocCommand=<已核验可执行文件绝对路径>`。本机使用插件 Jar 内 `bin/3.8.0/protoc-3.8.0-osx-x86_64.exe`，先执行 `--version` 确认 `libprotoc 3.8.0`，再通过此参数使 PostgreSQL、HighGo 两个模块及依赖的 `generate-sources` 全部成功。此结论只覆盖 protobuf 源码生成，不代表完整编译或测试通过。其它 Mac 需先核对插件版本、POM 指定 protobuf 版本及 x86_64 执行支持；不能执行时暂停此步骤，不自动安装 Rosetta 或替换 protoc 版本。Agent 可从当前任务 Maven 仓库内已下载的匹配插件 Jar 提取二进制到 runtime 私有工具目录，保留原插件；不使用共享缓存或把二进制提交入 Git。

```sh
<absolute-mvn> -Dmaven.repo.local=<local_repository> \
  -pl connectors-common/debezium-bucket/debezium-connector-postgres,connectors-common/debezium-bucket/debezium-connector-highgo \
  -am generate-sources -DprotocCommand=<absolute-protoc>
```

连接器脚本的 `--protoc-command <absolute-protoc>` 将同一原生参数传入完整构建。项目其它模块或插件需要其它参数时，先验证实际 POM 接口，再复用现有 Maven 执行指引，不把一次失败处理扩展为默认全项目参数。

## 前端构建与运行

前端必须使用目标分支 `package.json` 声明的包管理器和脚本。当前仓库使用 pnpm 时，可按仓库脚本执行：

```sh
pnpm install
pnpm dev:daas
```

如果任务面向 OSS、Cloud 或其它应用，使用目标分支已经声明的对应脚本，不得自行发明命令。

只有目标分支脚本明确要求时才使用 `--openssl-legacy-provider`；不得把旧 Node.js workaround 设为所有分支的默认配置。

## FE 与 TM 本地运行

应用启动顺序、运行目录、命令结构、运行核验与排障统一见 [TapData 开发指引](tapdata-development.md)。本页保留下面的配置输入和模板依据，不再维护独立的启动说明。仅在用户选择当前会话处理时，TapTest 用例开发与执行见 [TapTest 指引](taptest-development.md)，不由 Java Maven 执行流程替代。

## 本地工位配置输入

组件与秘密的归属见[按环境聚合的项目映射](test-environment.md#按环境聚合的项目配置映射)：组件输入归环境 components，秘密归环境 secrets，仅明确共用的对象进入 shared。旧文件从备份按实际目标提取；新输入使用所属环境目录。

以下是用户与 Agent 协作准备环境的输入规范，不是现役自动启动命令。TM/FE 模板分别为 [tm.yml](../templates/station/tm.yml) 与 [fe.yml](../templates/station/fe.yml)，复制到 config/environments/<name>/components 后按实际端口调整。实际启动前由 Agent 核对冻结分支，生成并登记 runtime/effective-config 中的生效副本，再使用原生工具执行；模板不能证明工具链、企业许可或应用已可用。

用户本地准备以下信息，秘密不要发在聊天或写入任务归档：

| 输入 | 本地约定与核验 |
|---|---|
| MongoDB 连接 | config/environments/<name>/secrets/mongodb-uri，权限仅当前用户可读；内容为完整 URI，用户名和密码中的特殊字符须 URL 编码 |
| 数据库与用户 | 使用研发授权的独立库与用户；authSource 是用户实际创建所在库，不由业务库名推断 |
| MongoDB 拓扑 | 提供已初始化副本集的实际名称；本地参考脚本用 rs0，但不得把未知 standalone 当完整验证环境 |
| TM 端口 | 模板显式 3030；如调整须同步 FE baseURLs，并核验实际绑定。仅绑定本机的需求还应在生效配置指定 server.address=127.0.0.1 |
| FE Access Code | config/environments/<name>/secrets/fe-access-code，在该工位 TM 初始化后实际获取；首次没有则留缺失，不复制源码示例凭据 |
| 企业许可 | 给出已授权许可文件的位置与适用版本；无需许可也须以目标模块实际行为确认，不从 OSS 单一检查推断 |
| 工具链 | 提供可用 JDK、Maven、Node 和包管理器路径；不修改用户全局默认，不自动新增组件 |

MongoDB URI 的结构示例（占位符必须替换后才能使用）：

```text
mongodb://tapdata:<URL编码密码>@127.0.0.1:27017/tapdata?authSource=<实际认证库>&replicaSet=<实际副本集名>
```

启动时从上述秘密文件注入 TAPDATA_MONGO_URI 与 TAPDATA_ACCESS_CODE，仅传给应用子进程，不输出环境、命令展开值或原始连接错误。TAPDATA_HOME 指向工位 runtime/app；TM 的静态文件按目标分支装配到其 components/webroot。运行登记只保存路径、身份与安全摘要，不复制秘密内容。应用写入授权数据库，不创建或删除共享 MongoDB 服务；停止和清理也不删除整库。

模板的参考源码为 release-v4.22.0 的 [TM Mongo 配置](https://github.com/tapdata/tapdata/blob/f872e7b77dab1ba243dc20e2d3ea0c2bafe560af/manager/tm/src/main/java/com/tapdata/tm/config/DefaultMongoConfig.java)、[FE 配置](https://github.com/tapdata/tapdata/blob/f872e7b77dab1ba243dc20e2d3ea0c2bafe560af/iengine/iengine-app/src/main/resources/application.yml)及[本地 Mongo 脚本](https://github.com/tapdata/tapdata/blob/f872e7b77dab1ba243dc20e2d3ea0c2bafe560af/scripts/start_mongo.sh)。该分支 TM 可执行产物是 manager/tm/target/tm-0.0.1-SNAPSHOT-exec.jar，FE 为 iengine/ie.jar，不能误用普通非可执行 Jar。Java 编译基线为 17，官方装配使用 Node 20；其它已安装版本须构建验证。以上只证明源码配置和产物约定，不是本机启动、UI 登录或连接器加载验收。

## 验证记录

任务证据必须包含：

- 实际 JDK、Maven、Node.js 和包管理器版本。
- 使用的 Maven profile 或前端脚本。
- 构建和测试命令及退出结果。
- 已验证仓库、模块和场景。
- 未验证范围、阻塞原因和风险。
- 需要人工执行的发布、部署或环境操作。


## 方案阶段环境预检

接管至 Q2 之间先只读盘点一次，在 implementation_plan.environment_readiness 中逐项记录来源、已就绪项、无需使用的理由及全部缺项。优先现有工位 config 和冻结分支，不因缺配置自动退回共享 CI 环境。该清单供原生工具和研发协作，不增加启动或环境编排 Runtime。

| 检查项 | 取值来源与核验 |
|---|---|
| Python/JDK/Maven/Node/包管理器 | 目标分支 requirements、POM、package.json/packageManager 与实际版本命令；不要由全局默认猜测要求 |
| 持久配置与秘密 | 本页已有 config 输入和 TM/FE 模板；只记录文件路径/权限/是否存在，不输出秘密。已确认且仍适用的配置无需重复确认 |
| TM、Engine 与数据库 | 核对本工位 TM HTTP/WebSocket、Engine 后端、Mongo 副本集和认证库、测试源/目标库；地址来自工位配置，未知项集中交研发 |
| 连接器注册和实际加载 | 读取目标分支插件注册/下载约定；记录构建制品 SHA-256、装配路径、应用实际加载路径与版本。仅构建成功或同名 Jar 不证明加载了当前功能代码 |
| 健康和认证 | 从当前启动/路由配置取得实际健康及认证检查入口；服务端口响应不等于登录、连接器可用或端到端验收 |
| TapTest 启动 | 使用 t-layer3-test 当前分支 README、依赖、用例入口和工位专用配置；先核验解释器、目标 TM/Engine、认证与报告路径，不猜启动参数或复制 CI 凭据 |
| 既有容器/数据卷 | 只读回读名称、标签、用途、归属和当前写入者；复用会影响原数据时一次展示精确对象与风险，取得对应决定后执行 |
| 报告与退出 | 日志/报告优先 runtime；退出按[任务授权指引](../../../docs/usage/task-authorization.md#清理与退出)的版本 6 计划先保全，再核验清理成果；源码旁生成物纳入确认快照，不依赖原生 clean 配方 |

环境预检不启动服务、不新建账号、不更改全局配置。能从已授权本地材料核实的由 Agent 完成，只把无法核实且影响方案或验证的输入一起交研发确认；明确不需要的组件记 not_needed 及理由。实现后执行实际健康、认证、插件加载及目标用例，结果与功能/测试源码版本分别记录，不能把预检 ready 当成测试 PASS。

## CI 跳过与工具故障核验

CI 回读先核对实际 Head、工作流定义与触发事件。Build-Deploy-Test 在现行 mr-ci.yaml 中只在定时或显式 tapce_run 条件下运行；分支可能使用不同定义，不能把该解释套到全部 skipped。预期未运行不叫失败，也不能直接写成 success；提审继续遵循现有全部 Checks 要求及精确例外，复用有效用户决定。

工具异常先检查参数、help 和既有指引；PR URL/编号登记错误走 repository 入口，分支对齐的显式 tapdata-root/cache-file 可解决的调用问题不升级为产品修复，不要求重跑已经通过的 CI。PR 合并后及时回读合并提交并通过 record-result 登记交付，开发和 release 分支验收分别保留。用户授权处理审查意见时在原线程回复并回读，不扩大对外消息授权。
