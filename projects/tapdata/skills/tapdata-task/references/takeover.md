## 接管与恢复

从[统一项目入口](../../../../../docs/usage/project-entry.md)进入时，先核实安装和项目。原对话不具有工位权限时仅查询与转交。研发只给 Jira 卡号且未指定工位时，先查绑定产品根的 `agenticops project status --project tapdata --issue <key> --json`，优先找原 run 和未结操作。旧版本可查 `agenticops station list --json`。只有需要比较存储时才查询 `station status --disk-usage --json`。在选定工位用其绑定的安装与有效执行身份接续；当前会话无法访问该目录时返回具体启动位置。并发占用后重新查询，已有任务、在途操作和异主 Jira 标记沿原接管与交接合同处理。旧版本缺少该查询时，分别核验工位基本信息和当前操作。

先区分从零、已有分析、已有分支、已有 PR、已合并。先从可见材料核实结论与依据。分支核对远端、本地独有提交、未提交修改及未跟踪文件，按授权保全并比较基线和接回后的实际差异。PR 区分产品、测试和依赖，按必需仓库、修复线与最终候选复核。优先复用有效测试，缺项补验，仅测试 PR 或部分合并不能关单。单纯[独立补录](../../../../../docs/usage/quality-checkpoints.md#独立补录-jira-事实)可在空位进行，主动把本批差异及有依据的协助说明集中预览，确认后按原操作分步核实，不为此接管或克隆工程。

首次需要 Jira 时按工位入口检查 Atlassian MCP，未安装／未启用／未登录就提示对应入口；按[Jira 原生工具选择与认证](../../../../../docs/usage/quality-checkpoints.md#jira-原生工具选择与认证)优先 MCP，已确认的能力缺口直接使用 REST，不反复触发已知失败或安装不同名称的插件。字段省略按[四项接管标记](../../../../../docs/usage/quality-checkpoints.md#四项接管标记)有限补查，浏览器由用户选择。正常流程只读取当前动作章节及返回的 next_step/required_input；已有输出可接续就不重复 status，不默认 context --full 或阅读 Workflow 实现。

新接管预检通过后，TapData 项目入口会尝试更新已安装的 DBForge CLI；首次实际使用由共享 [ao-dbforge](../../../../../skills/shared/ao-dbforge/SKILL.md) 安装和配置。未安装、更新失败或 token 尚未填写不阻塞无依赖的接管工作；读取本次返回结果，不重复更新。原 run、同一在途操作恢复和分支更正不触发这项工具更新。

接管前和恢复时先按[接管完整工程](../../../../../docs/usage/task-authorization.md#接管完整工程)核对 Jira 当前状态、该回填的字段及 Test 要求。每个新工作段按[归属合同](../../../../../docs/architecture/single-task-station.md#jira-任务级接管协调与授权)原生读取 Jira 站点、任务 ID、当前用户与四项标记。完整分支预检和 run/op 持久化后，重新读取归属并写四项标记、回读接管评论，随后处理项目状态同步并恢复源码准备。异主先核实人工交接、旧执行者停写和在途操作。旧协调记录用 coordination status/retire 核验退出；清理不清空远端标记。旧安装按实际合同接续。

用户以 Jira key 要求继续已有任务、跨版本升级后接续，或升级前保全进展时，使用共享 [ao-task-resume](../../../../../skills/shared/ao-task-resume/SKILL.md)。Jira/GitHub 保存有效设计、决定、真实历史基线与完整 Head、验证和剩余事项；缺项由 AI 核实并协助用户补齐。该技能只整理可信输入，接管、授权、质量和状态写入仍使用本 Skill 的现役入口，不解析旧 epoch 或复制旧 PASS。

恢复时回读 Jira 后，若已有登记 PR，直接用 GitHub 回读同一批 PR 的当前 Head、目标分支、CI、评审和合并状态。用 `task.py next` 的实际结果和[阶段反馈与接续](delivery.md#阶段反馈与接续)更新已完成事项、待办及责任人。PR 仍开放时接续[Ready 后跟进](delivery.md#ready-后跟进)或当前 Draft 工作，已合并时继续[合并后的连续收尾](delivery.md#合并后的连续收尾)。已有外部事实由 Agent 主动核实。

续接 TapData 缺陷时，按[影响版本脚本](../../../runbooks/build-test-and-local-run.md#jira-回写与换线)运行 `plan`，复用已有分析和回执，先恢复未知的 Jira 字段操作，只补本次返回的缺项。接手已有 PR 时同样核对；已 Ready 的历史 PR 只补 Jira 记录及回读。

原 run 新会话在本地 execution 接管后，用 `task.py interaction-path --purpose takeover` 准备归属回读和旧协调退役输入，参数及边界沿[质量指引](../../../../../docs/usage/quality-checkpoints.md#四项接管标记)。不能先要求普通开发材料路径通过归属检查，也不能借该材料用途执行尚未核验归属的业务写入。

需要配置、部署、更新、检查、切换或卸载工位 Docker 开发环境时，使用 [tapdata-test-env](../../tapdata-test-env/SKILL.md)，正常退出先由脚本处理已支持的运行资源，返回未完成容器时再由该 Skill 接力。需要应用开发环境或启动联调时，读取 [TapData 开发指引](../../../runbooks/tapdata-development.md)。TapData 代码变更以 IT为主要验证路径，使用 [tapdata-ci-test](../../tapdata-ci-test/SKILL.md)按 Wiki 规范和任务源码完成覆盖判断、用例编写、测试及报告分析。Jira 关联 Test 检查始终保留；用例是否在当前会话开发由用户决定，不因发现关联 TapTest 或覆盖缺口自动进入 TapTest 开发。仅在用户选择当前会话处理 TapTest（t-layer3-test）开发或执行时，读取 [TapTest 开发指引](../../../runbooks/taptest-development.md)，在已确认范围和授权内推进。已有明确选择直接复用；需要追加仓库或改变范围时按同周期方案返工处理。TapTest 不进入 Java Maven 流程，两者分别返回证据，主流程统一处理授权和质量记录。

一般架构、实现和非集成测试审查需要 Wiki 参考资料时，使用 [tapdata-wiki](../../tapdata-wiki/SKILL.md)，按项目 Profile 引用阅读中央共享 Wiki，并以当前工位 source 内任务对应版本源码核验。集成测试需求、设计、编写和报告分析统一先进入 [tapdata-ci-test](../../tapdata-ci-test/SKILL.md)，由它按需使用 tapdata-wiki；传递本轮已有且适用的查询结果，避免重复查询。新接管入口按[中央共享 Wiki 合同](../../../../../docs/usage/station-materials.md#中央共享-wiki)自动准备并更新 Wiki；读取更新结果，不额外重复刷新。原 run 和在途操作恢复跳过；更新失败或不可用时说明缺口，继续有充分源码依据的工作。

1. 先按[执行接管](../../../../../docs/architecture/single-task-station.md#执行接管当前源码)核对当前会话和已有占用，再只读核对 current-task.json 与 operation.json：仅 current=null 且操作不存在或 done 时可接新任务，revision 从当前信封读取。Jira 正在进行的任务由研发决定恢复已有 run 或使用新 run，已有明确决定不重复询问。选择恢复时核验原 run；找不到可恢复的 run 时说明缺项，不伪造恢复。选择新 run 时，已有活动任务须先核实成果保全或明确放弃，再由脚本清理任务，保留用户配置，不能直接覆盖。未完成操作按原 operation_id、expected_revision 和有效请求恢复，不用新 run 绕过在途操作；版本误填时按[更正未冻结接管的分支](../../../../../docs/usage/task-authorization.md#更正未冻结接管的分支)核验并使用 takeover-correct，复用已有分支决定，不要求研发清理重来或再次确认。
2. 新任务先真实读取 Jira 类型、状态、经办人与当前用户，保存含 site、source_ref、issue.id/key、issue.fields.project.key 与 issuetype.id/name 的原生快照。按 Profile 的 jira.routing 选择流程：明确映射的缺陷、故事优先，其他类型使用 general_task；类型未知或专用流程失败不能降级。接管命令传入 --jira-input <快照.json>，程序核验类型与类别一致。按 Project 准入核验；不凭标题、历史或默认仓推断。确定产品版本/主仓分支以及完整 Profile，缺失时询问该事实。
3. 新接管先按[更新选择合同](../../../../../docs/usage/update-and-rollback.md#新任务前检查与更新目标设计)处理入口返回的更新选择；复用本次有效 SHA 决定，不从 Agent 内嵌套启动新 Agent。空闲工位执行 task.py takeover --issue-key <issue> --task-class <class> --version <已确认主仓分支> --profile full-application --operation-id <op-id> --expected-revision <revision> --dir <station>。用户已选择当前会话处理 TapTest 且需要测试仓时用 --optional-repository tapdata/t-layer3-test 加入；冻结后新增需求按下述同周期方案返工处理。模块明确覆盖用 --explicit-branch owner/repo=branch，不能覆盖主仓到不同产品版本。
4. 失败保留原 run/op/request 恢复；完成后 repository context 核验完整 source、ref/SHA 与基线摘要，不把远程页面或缓存当已确认基线。Git 操作只使用 context 的 source 路径，不启动嵌套 Agent。
5. 修改仓通过 repository add --repo <repo> --work-branch <branch> --base-branch <PR目标> --scope <范围> --verification <方式> --operation-id <新op-id> --expected-revision <revision> --expected-run-id <run> --issue-key <issue> --dir <station> 登记并准备工作分支；只允许冻结基线内仓库。范围变化使旧授权失效。
6. 续办原 run 不重写已有基线。新 run 续办旧分支时，用 takeover --continuation-input <json> 显式给出以仓库 ID 为键的 work_branch/baseline_sha/expected_head，均需真实 Git/PR 核验；旧报告不自动变成新验收。随后 repository add 使用 --expected-head 核对续办分支。追加当前 Profile 允许的可选仓库时，使用[同周期方案返工](../../../../../docs/usage/task-authorization.md#同周期方案返工)，保留成果并重新确认受影响方案和授权；更换工程版本或超出支持范围时须归档清理后重接，不能偷改冻结清单。

若接管后才发现已有分支和 PR，在 task_intake 或 design_review 为尚未登记的仓库执行 repository add，传入原分支、完整 Head 与 `--existing-pr-input`。材料使用验收清单的 PR 行格式，记录待接手的真实 PR 回读。工具复核同仓、目标分支、当前远端 Head 和冻结基线，沿原 run 登记候选；验收及后续流转继续核对原报告与真实决定。
7. 分支预检通过并持久化接管操作后、源码准备前，按返回的 `takeover.next_step` 和 `sync_actions` 接续，按[四项接管标记](../../../../../docs/usage/quality-checkpoints.md#四项接管标记)先读取 Jira 四项字段和当前连接登录用户，执行 jira_watermark prepare、原生整体写入、complete 回读；字段 ID 取 Profile，不按显示标题定位。既有标记先核实旧 run 处置，同一 run 保留原版本和时间；未知结果先核对原操作。
8. 四项标记 verified 后，在本轮主动处理 `takeover_comment`，不等待 Q1 或研发提醒。按[摘要发送与防重](../../../../../docs/usage/quality-checkpoints.md#摘要发送与防重)取得稳定 id 和正文，prepare_write 携带写前新回读的 takeover_snapshot，沿[评论写入与回读合同](../../../../../docs/usage/quality-checkpoints.md#jira-回写内容与字面-html-展示)选择连接器支持的格式，发布后核验评论 ID、正文和作者。已有授权直接复用，已验证不重发，未知结果沿原操作回读。标记失败暂停摘要；同步异常保留待办，继续无依赖研发。评论回读或记录未知结果后紧接着按 Project status_sync 节点处理状态，再沿原 takeover 恢复源码准备；源码准备不是接管完成；本轮结束汇总 `takeover.remaining` 和原因，未完成显示“接管待收尾”。
