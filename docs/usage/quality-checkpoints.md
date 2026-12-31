# 质量检查与证据

quality.py 的 status/apply 默认省略完整 context、方法定义和历史发布正文／快照，保留检查项、确认交接、阻塞及精确下一动作；使用 `status --full` 查看完整报告。内部判定、事件和写入载荷不变。程序消费完整报告时显式使用 `--full`，不得重试已成功 apply 只为获取详情。

## 接手已有成果时核对验收

当前 run 使用 `quality.py checklist --issue-key <key> --input <材料.json>`，输入可省略，提供时使用 `{"jira": 原生快照}`。检查复用原 run 的验收记录、提审和交付核验。空闲工位可用同一入口核对独立会话的成果。先从 Jira 和原生 Git、GitHub、CI 工具取证，再提供下列 JSON。只有原始对象实际可回查时才登记来源。命令只读，返回每项证据状态和各动作的 `blocking` 清单。它不创建 run、执行测试、变更 Draft 或流转 Jira。

整理接手信息时，使用报告的 `handoff` 区分 Jira 观察、本地 run 和本次清单采用的质量规则。Jira 观察含状态、经办人显示名、来源、回读时间与字段更新时间，缺失信息显示为空。独立成果的本地 run 为空，已有 run 的阶段与接管版本按原记录显示。规则修订和摘要标识本次核验的有效规则，历史执行版本和 Jira 服务端规则仍按各自原证据核对。候选和待办沿用报告已有的仓库、检查项及各动作阻断信息。

| 外部材料字段 | 内容 |
| --- | --- |
| `jira` | 同站点工作项原生 `issue` 和 `source_ref`。至少保留 `id`、`key`、`fields.project`、`issuetype`、`assignee` 和明确返回的 `issuelinks`，按关联 Test 合同提供 `linked_test_details`。 |
| `repositories` | 所有关联变更线。每项有 `repository`、真实 `work_branch`、`base_branch`、完整 `base_sha`、`head_sha`、`source_ref`。真实核对目标基线被包含后再提供 `target_contained` 和 `target_check_ref`。`pr` 对象保留 GitHub 仓库、Head 仓库、ref、SHA、PR 编号、URL、`OPEN` 或 `MERGED`、`draft` 和来源。从同一 Head 的原生回读补 `checks`、`verification_summary`（正文 Head SHA、正文来源和实际场景报告核对来源）、`review`（当前 Head、审批状态和来源）及合并证据。尚无 PR 时只补独立事实。 |
| `scope` | `intent`、`customer_impact`、`source_ref`，以及研发认可的 `delivery_targets`（`owner/repo@目标分支`）。`output.kind` 选 `code`、`repository_output`、`independent_output` 或 `artifact`，按项目类型匹配。独立成果带 SHA-256；构建产物另带实际加载和发布位置证据。 |
| `scope.criteria` | 每项保留 `id`、`kind`、`assertion`、`case_ref`、`case_version`、`method`、`environment`、`target`。独立产物使用空 `target`，修复前复现绑定历史基线。项目配置决定适用的 Bug 复现、修复与回归等场景。现有 IT 计划按交付线放在 `scope.verification_facts`，原验证报告放在 `verification[交付线].local/ci`，沿用项目验证计划和报告契约。结构化报告另核对各依赖候选版本和 CI 实际 checkout。 |
| `observations` | 每项是 `criterion_id` 和现有质量契约的 `execution`。其他候选 SHA 用 `execution.dependency_revisions` 记录。已有可核查的隔离范围时，在验收项记录 `dependency_targets` 和 `dependency_scope_ref`，否则默认核对各候选。自动化报告附实际 `counts`，CI 另带 run、attempt、Head 和实际 checkout 来源。每项提供最近的适用执行，历史原件保留。 |
| `scope_confirmation`、`acceptance_confirmation`、`test_confirmations` | 引用实际研发决定或请研发确认对应清单摘要，使用 `{"digest": "当前摘要", "proof": {"actor": "Jira accountId", "source": "user_message", "reference": "决定来源", "at": "带时区确认时间"}}`。关联 Manual/Unit 的确认按验收项 ID 传入 `test_confirmations`。候选变化后旧成果确认失效。 |

部分事实缺失时可先生成清单，继续可独立的准备。已有执行仍满足候选、用例、环境和依赖时直接采用。报告无法登记和真实缺测分别显示。需要做真实 GitHub 提审或 Jira 状态转换时，沿项目现有授权和写入入口。已有正常 run 的阶段和实际推进合同见下文。

### 接手已合并的 Jira 交付

从 Jira 的任务范围、PR 关联和 GitHub 原生回读整理全部必需交付项。每项保留仓库、目标分支、最终 Head、实际合并提交和 `merged_at`。范围有歧义时由研发核对。TapData 缺陷须有符合项目配置的主交付仓，只有测试仓 PR 时仍待补齐主交付。同一仓库同一提交的树回读互相矛盾时，先核实原证据。一个 PR 先合入时独立补录已核实的资料，整单状态等所有必需交付达到条件后推进。

`jira_status.py merged-plan --issue-key <key> --input <文件>` 接受 `snapshot` 和 `acceptance`。前者是本次同连接 Jira 快照，包括实时状态、transitions.fields、字段元数据、当前用户、更新时间和归属标记。后者复用外部验收清单的范围、关联 PR、质量证据与实际确认，Jira 数据统一取本次 `snapshot`。同仓、同目标分支有多条必需 PR 时，各 `repositories` 元素使用 `delivery_target: owner/repo@目标分支#PR编号`，范围、用例及报告沿用该标识。无活动 run 时可直接使用。原工位有同一任务时继续核对归属及当前候选。

最终 PR Head 的 CI 报告和实际合并版本的本地报告分别按各自的提交和依赖核对。合并树不同的场景须有实际合并版本的结构化本地验证和受影响用例证据，最终 Head 的 CI 可继续证明提审候选。只有经查证的条件跳过可通过 `pr.checks.jobs` 提供名称与原生结论，并以 `pr.checks_confirmation` 关联清单返回的当前摘要和经办人实际决定。失败与未知保持阻塞。

计划返回 `blockers`、`missing_fields`、字段补齐指引及当前能执行的映射转换。先补查 `unread` 字段，再按事实来源补齐实际空值或更正错误内容。对照 Jira 已登记的修复方案、测试证据和客户影响，只追加缺少的部分。补录可独立执行，回读后重新计划。还在 `Analyzed`、`In Progress` 或 `Tests Passed` 时，沿项目映射和实时表单逐步推进至 `Merged`，每一步写后回读。从 `Analyzed` 启动的 Jira 转换复用已验收成果，空闲工位保持原状。适用的必要项目字段和 Jira 表单必填字段都检查。TapData 缺陷的发布修复线用 `scope.delivery_versions[目标分支]` 记录经确认的 `fix_version_ids` 和 `source_ref`，实际 Jira `fixVersions` 必须包含这些 ID。仅开发线的计划版本沿用项目规则。

同一任务已有工位 run 时，最终转换沿用受管任务的完成判定。`local_completion` 一次列出待核实的质量处置、评审、CI 或修复线回执。Jira 字段仍可独立补录。Jira 已达 `Merged` 时，`local_completion.next_action` 指明继续补齐，或使用 `task.py advance` 完成本地结算。原 run 已完成且工位有对应的已验证转换回执时，提供最新 Jira 快照即可复查状态和字段。

#### 已合并 TapData 缺陷的发布线影响

从外部成果接手时，develop 已合并和 Jira 已有影响版本仍须核对发布线覆盖。按[开 PR 前的版本影响分析](../../projects/tapdata/runbooks/build-test-and-local-run.md#开-pr-前的版本影响分析)查明范围，优先复用 Jira 中已有的分析、实际发行版本来源以及经研发确认的回补决定。把证据和处置留在现有 Jira 交接材料，并在 `merged-plan` 的顶层输入提供 `release_impact`。

- `coverage` 说明查了哪些发行线和适用版本，`source_ref` 指向可回查的分析。`basis` 至少包含一条 `{kind: "release_ref", ref, revision, source_ref}` 固定发行线的完整 SHA，或 `{kind: "release_inventory", source_ref}` 的直接发行清单依据。
- `affected_version_ids` 列出本单已确认且应在 Jira `versions` 回读的版本 ID，`unresolved` 列出尚待核实的范围。`decision` 填 `backport`、`no_backport` 或 `pending`，分别表示需回补、经确认无需或无需继续回补、待决定。`required_targets` 沿用外部验收交付项标识列出必须回补的目标，`disposition` 说明回补处置及理由。仅核对 develop、尚未排期或不知道客户使用情况时，如有未核实的影响范围要明确列出。
- `confirmation` 使用 `release_impact.digest` 和实际研发决定的来源，沿用上文的确认格式。影响分析的补录和确认独立于已有质量报告与验收。需回补的目标仍须核验实际合并及修复版本回读。

计划始终展示适用的 `release_impact`。缺项只暂停整单 `Merged` 转换和该接续计划中的待完成动作，既有上游转换和独立补录可继续。已回读为 `Merged` 或已完成的历史事实照常保留，剩余影响分析在当前交接中披露。

在当前会话交接剩余事项时，沿用[工位收尾提示](task-authorization.md#工位收尾提示)及用户本次选择。

计划为 `ready` 时加入稳定 `operation_id`、`plan_digest` 和绑定该摘要的实际写入授权 `authorization`，调用 `merged-prepare`。这一步以同一批原生事实重新核验交付范围、证据、Jira 当前值和归属，并保存本次转换意图。Agent 发送前核对返回的 `conditions`，仅调用返回的 `transition`，再通过 `merged-readback` 输入原操作 ID 和新快照。若结果未知，先回读原操作；只有明确未执行且原状态仍在时才能结清为 `not_written`。Jira 已达终点时返回 `already_merged`。`task.py next` 和任务进度沿用同一 run、工位和交付的已验证回执；Jira 当前状态仍以实时回读为准。

### 独立补录 Jira 事实

可在质量待验时补录已核实的问题分析、修复内容、测试证据和客户影响。没有活动 run，或已核验归属的当前 run，都可用以下命令。流转表单的待决字段仍使用同页的字段采集入口。

1. 用 `jira_status.py backfill-plan --issue-key <key> --input <文件>` 预览。输入 `snapshot` 包含原生 Jira 任务、同连接 `current_user`、当前 `updated`、四项归属标记、编辑字段元数据和 REST v3 ADF 字段原文。`facts` 按 `issue_analysis`、`fix_details`、`test_evidence`、`customer_impact` 提供 `[{"text": "已核实内容", "source_ref": "可回查来源"}]`。实际字段由项目配置决定，缺字段可编辑信息时单独报告。
2. 研发确认本次预览后，重新读取当前字段，加入 `plan_digest`、绑定该摘要的 `authorization` 和稳定 `operation_id`，调用 `backfill-prepare`。同一活动 run 可以在等待验收时独立补录已授权的事实，写前核对当前 Jira 登录身份和四项接管标记。存在未回读的 Jira 写入时先核实原操作。有其它接管标记时沿[现有归属核验](#四项接管标记)提供实际交接和停写依据。程序准备字段追加、固定原文并保存意图。`native_request` 一次性返回，重复准备只返回原状态。Agent 发送前依返回的 `conditions` 核对同一任务身份、最新 `updated`、原字段及接管标记。当前 Jira 编辑接口无已验证的原子条件更新，存在同时编辑者时须先协调停写。
3. 使用原生 Jira 字段编辑后回读，调用 `backfill-readback`，输入原 `operation_id` 和同站点、ID、类型的新 `snapshot`。结果未知先回读原操作，只有明确未执行且读到原字段时才能结清为 `not_written`。独立补录和合并状态转换的回执随工位保存，跨兼容升级按原编号恢复。在途操作先回读再接管或清理。目标版本未声明该回执合同时，先在现版核实并清理该回执再切换。审批、流转及受控版本各有对应入口。

`values` 可按项目允许的逻辑字段提供 `{"value": "Jira 原生值", "source_ref": "决定或事实来源"}`，例如确认后的分类、模块、验收人或实际 PR 链接。补录只填经回读确认的空值；已有不同值时，由研发沿现有字段确认入口决定。多个必需 PR 的证据可一并追加到 Fix Details，原 PR URL 按实际确定的主 PR 记录。

#### 集中预览与协助说明

没有活动运行的独立补录，有可公开的参与依据时在 `backfill-plan` 输入中附 `"assistance":{"participation_ref":"本次参与依据"}`。一起展示字段差异、不可补项、`assistance.body`、投递标记与范围。只对本批确认一次。若无需额外说明、无可公开依据或无评论权限，说明可见性缺口，只预览已授权字段。没有实际增量时不发说明。变更范围或原值变化后重新核实，不能复用旧摘要。同一安装的其他工位已有更新回执时，先刷新 Jira 和预览，不能用新操作号重发过期内容。

1. 沿上文操作写入字段。有说明时，回读还要从原生响应或变更历史核实是谁完成本次操作。在 `snapshot.operation_result` 给出原字段 `operation_id`、`effect=written`、原登录账号 `author_account_id` 和依据 `source_ref`。仅看到相同值或结果仍未知时保留待核实，不发送归因说明。
2. 当 `field_status=verified` 且 `assistance_status=ready`，按原字段操作号、预览摘要和最新快照调用 `backfill-comment-prepare`。再次核对任务、账号、归属与字段，只发送一次返回的 `native_request`。保留原投递标记。
3. `backfill-comment-readback` 始终传原字段操作号。创建响应以 `result=created` 和 `snapshot.comment.id` 登记，另按该 ID 独立读取，去掉 `result`，提供不同的 `snapshot.source_ref` 与 `snapshot.comment` 的 ID、作者和完整原生正文。丢失 ID 时查全分页，提供 `snapshot.comments_complete=true` 和 `snapshot.comments`，只有唯一匹配才可结清。确认说明未发出时用 `result=not_written` 与带说明操作号、`effect=not_written` 和来源的 `snapshot.operation_result`，保留字段成功和说明缺失两种结果。
4. 中断后在原工位运行 `jira_status.py backfill-status --issue-key <key> --dir <原工位>`，只恢复原操作的 `next_step`。不得因超时重复写入或借另一工位重试。以上步骤不生成接管标记、自动工时、合并批准或业务验收。

## 按任务梳理参与和阶段进展

随任务按发生顺序复用 Jira 字段变更、阶段评论、原生工时和关联 PR。每次 `task.py next` 检查到期的 `sync_actions`。在 `publication_review` 中核对 `included_checkpoints` 与 `quality_revision`，使用 `draft_command` 起草同轮新增内容。区分登记时刻、原决定时刻、执行结果、关联状态和业务验收。遇到 `existing_publication` 先读原文。按现行授权和正文合同完成草稿确认、发送、独立回读，再逐项用 `publication_decision` 关联。修复后的失败历史按当时版本与用例单列，不代替当前结果。只有历史待同步且 `included_checkpoints` 为空时，按普通评论确认和回读，不执行检查点关联。无新增信息说明理由，不重复发评论。暂停、失败、交接与重做要保留原结论、依据和待办。不要把缺失时间补成零、把等待计作人时，或将对话、密钥和原始日志写入 Jira。

项目经理按节点核对现象与复现、分析依据、方案和影响版本、验收场景和测试结果、必需 PR 的版本与检查、合并后的修复版本和待办。按任务类型与实际阶段区分未到期、缺失、占位、过期、不可读和冲突。真实四项标记与运行证据支持“正式接管”，仅有已核实变更和对应协助说明支持“仅协助补录”。两者都有按正式接管保留早期协助。可见范围完整且缺证列“无可核实记录”，不能推断原有方式。权限或事实矛盾列待核实。工时与评论条数不能单独证明收益。

## Jira 原生工具选择与认证

Jira 操作优先使用 MCP。已核实连接器不支持某项操作、必填参数或原始字段表示时，直接使用 Jira REST API 完成该项，不要求每次先调用失败，也不重复索取已覆盖操作的授权；其它受支持操作继续使用 MCP。认证失败、权限不足和结果未知不等于能力缺失：401/403 先处理认证或权限，未知写入按下述合同恢复，不能换工具绕过原操作的保护。工具替换不改变任务归属、审批、写入范围及成果核验要求，不新增产品 Jira 客户端。

REST 优先复用用户已授权的认证配置或代理。需要配置时，在当前工位 `config/jira/rest-auth.json` 创建不覆盖已有内容的模板，权限设为 `0600`，由用户本地填写 `site_url`、`cloud_id`、`email`、`api_token` 和 `token_type`；不在聊天索取 token。`token_type=classic` 使用该站点 `/rest/api/3`，`token_type=scoped` 使用 `https://api.atlassian.com/ex/jira/<cloud_id>/rest/api/3`，以实际令牌类型及授权范围核验。只向明确绑定的 Jira 站点或 Atlassian API 端点发送认证，不把凭据输出到日志、Jira、源码或普通证据；任务清理保留 config，工位清理沿配置处置合同。切换连接后核对当前用户、站点及目标任务，不假定与 MCP 身份相同。

用户不愿配置或授权 REST，或没有可用 REST 路径时，再提示浏览器作为可选方式；浏览器须由用户选择，拒绝后只暂停依赖步骤并保留待办。不把每次 MCP 报错都变成工具选择或授权问答。

### Jira 写入结果与恢复合同

| 原操作结果 | 处理方式 |
|---|---|
| 明确成功 | 原生响应按已核验的接口语义证明原请求已完成，且覆盖目标和写入范围时，保存绑定原意图的响应来源和已返回的对象 ID，直接结清。创建对象须取得稳定 ID 或 key。仅受理、部分成功和工具外层成功分别按实际证据记录。 |
| 明确未生效 | 已确认未发送或服务端明确未执行，且故障可恢复时，沿原操作有限重试。遵守服务端等待提示，核对授权和原前置条件仍有效。更改目标或载荷须重新准备。 |
| 结果未知，原请求可安全重放 | 仅在对应连接器及具体操作已验证服务端幂等或条件写入语义，能保证原请求重放不会重复创建、重复触发副作用或覆盖并发编辑时，允许使用同一站点、目标、请求、服务端幂等键或条件原样有限重试。本地 `operation_id` 只关联原意图。条件失败、证据缺失或重试耗尽时，回到原操作定向核验。 |
| 结果未知，缺少安全重放保证 | 定向回读原操作，优先使用已保存的响应、对象 ID 或唯一标记。纯通知可在同一站点、任务及原作者范围内按完整编号唯一定位。短暂查不到、权限不足或多个匹配时保留未知。 |

写入结清记录一次请求的结果。负责人、当前归属、原生字段值、实际工时和归档可恢复性按各自消费合同核验。成功响应已提供所需的实际保存结果且满足时点要求时，直接复用；缺什么补什么。有效内容比对只允许已验证的等价表示，保留正文、链接、段落和列表的实际语义。已发出的旧操作沿原请求和原编号恢复，可复用能绑定原请求的历史成功响应；缺证据时按旧操作的现有入口定向回读。

以上是实施目标。现役版本只使用已支持并验证的回执及恢复入口，具体写入步骤仍以安装版本为准。新增或修改入口时，验收覆盖明确成功后无额外确认查询、未知时安全重试或定向回读、并发编辑、部分成功、旧意图接续，以及下游证据不足时的暂停。

## 接管摘要发布与回读

接管准备成功后，先按下述四项标记流程写入并回读，再从 `external_sync.py status` 获取 `takeover_comment`。摘要只包含当前 Jira 登录用户显示名和已确认的源码来源列表，并明确源码准备状态；版本、工位和 run 保留在四项接管字段，不重复进入正文。操作人保存 accountId 供核对，不使用 Jira Assignee、系统登录名或 Agent 应用用户名；Jira Cloud 返回的 displayName 用于显示。Tag/SHA 基线明确显示“无分支（Tag／SHA：…）”，不把临时检出分支或后续工作分支当作来源分支。内部发布编号不进入评论正文。

### 四项接管标记

TapData 通过 `jira.takeover_watermark` schema 2 配置字段 ID；脚本读写和校验只使用 ID，不依赖中英文标题。字段默认英文，中文标题是同一字段的 zh_CN 翻译，不能为不同语言创建重复字段。

| 默认标题 | 中文标题 | 字段 ID | 值 |
|---|---|---|---|
| AgenticOps Version | AgenticOps 版本 | customfield_10421 | 本次接管的产品版本 |
| AgenticOps Begin At | AgenticOps 接管时间 | customfield_10366 | 首次记录本次接管的带时区时间 |
| AgenticOps Station | AgenticOps 工位编号 | customfield_10462 | 工位 station_id |
| AgenticOps Run ID | AgenticOps 运行编号 | customfield_10365 | 当前 run_id |

配置缺失时先查全站活动字段及类似语义、类型和上下文，复用匹配字段；确认无对应字段才创建，并检查项目字段方案、编辑屏幕和中文翻译。本次复用原 `Agentic Run ID`、`Agentic Takeover Time`，保留 ID 和历史值。字段不在某个工作项回读结果中，不等于全站不存在。

接管前先读取 Jira 站点、任务 ID/key、当前用户及四项标记，完整分支预检通过并持久化 run/op 后再写标记。`jira_watermark.py prepare/complete` 的输入含 site、source_ref、原生 issue（保留 id/key/fields）及同一连接的 current_user（accountId、displayName、active=true、source_ref）。四项明确为空才视为空；其它完整归属需提供 previous_takeover.observed_fields、evidence_ref、decision_ref、conflict_check_ref，绑定人工交接与旧执行者停写核实。残缺字段先修复，不猜值。通用内核使用 Project 字段映射，未配置四项标记的项目不能自动接管。

字段读取接受原生 `issue.fields[field_id]`，或连接器 `issue.fields.customFields` 中以 `id` 定位且显式包含 `value` 的条目。`value` 为字符串表示有值，显式 null 表示已确认空；条目只有 id、字段省略均为 `unreturned`，明确 401/403 为 `forbidden`。不能从可编辑 metadata、allowedValues 或字段名存在推断空值。读失败返回 `field_observations` 和恢复要求，不创建可发送载荷；已有 verified 标记再次回读不可读时恢复为 unknown，禁止沿旧结论发送摘要。

新接管尚无 run 时也返回 field_observations、read_request 和可继续范围，不为诊断创建任务占用。先按输出 `read_request.fields` 或 `takeover.markers.read_request.fields` 用同一 MCP 连接显式补查；多个字段可一次读取。相同方式、参数和缺失结果不重复查询，不以切换输出视图、metadata 或 changelog 猜空值。401/403 先处理认证／权限，浏览器不作为自动兜底。连接器仍省略值时，可经已授权原生 REST 或其它能保留实际字段值的原生读取取得原响应，保留初始响应并在输入增加 `field_readbacks`，而非把人工猜测写进原生快照。每条补查绑定 issue_key、field_id、source_ref、http_status；200 携带实际 issue.key/fields，401/403 只记录不可读。程序核对身份和显式字段值，不认证来源；Agent 必须实际读取证据。没有可用原生补查能力时保留待办，继续独立分析。

```json
{
  "field_readbacks": [{
    "issue_key": "TAP-123",
    "field_id": "customfield_10365",
    "source_ref": "实际原生读取的可回查引用",
    "http_status": 200,
    "issue": {"key": "TAP-123", "fields": {"customfield_10365": null}}
  }]
}
```

上述仅示范输入结构，不是任何真实任务为空的证据。补查仅补缺项或核对一致值；与已有明确值或其它补查冲突时拒绝合并，重新完整回读四项字段，不能以排列顺序覆盖他站标记。写前仍重新核验接管归属。

`prepare` 固定四项值并返回一次 issue edit 的 `native_request.fields`。原生工具写入四项后重新读四项，把原始回读交给当前 run 的 `jira_watermark.py complete --outcome unknown --input <回读快照.json>`，由该入口核验一致后置为 `verified`。REST 返回完整任务回读时，直接把原生工作项 JSON 放入快照的 `issue`，并附上 `site`、`source_ref` 和同一连接回读的 `current_user`。REST 仅补查缺项时，按上文将原值放入 `field_readbacks`。采集脚本只组装证据，保留字段的原始表示，不把回读与 `expected_fields` 逐字比较、不改写接管时间，也不根据比较结果提前退出。

`complete` 将接管时间统一到 UTC 后按分钟比较，忽略秒和小数秒。跨分钟仍不一致，版本、工位及 run 严格匹配。水印记录校验及摘要发送前复核使用相同规则，原始时间、写入载荷及其摘要和实际回读值原样保留，不修改时间生成或用户指定的授权期限。当前连接器没有同时写评论和字段的操作，因此先整体写标记并回读，再写摘要。没有全局并发锁，两个工位可能先后写入并各自回读成功，须在后续工作段及关键写入前回读发现覆盖，不宣称互斥。

支持写入回执的版本可通过 `jira_watermark.py complete --outcome succeeded` 保存原生编辑成功响应。它绑定 `takeover.markers.operation_id` 与原 `native_request` 的摘要，阻止重发。接管摘要与依赖归属的动作仍等待同一连接对当前四项标记的观察；写入响应包含足够的实际保存值、身份和来源时，可复用为该观察。

同工位、同 run 恢复保留原版本和 Begin At，包括产品升级后；新 run 在旧运行处置已核实后整体更新。旧版单字段意图先沿原 complete 回读；残缺字段由 Agent 核实人工修复，整体四项同 run 回读后 prepare 保留旧记录并采用，不能把旧 verified 当作四项成功。未知写入先回读原意图，不重新生成；只有已核实原写入未生效、当前四项仍与原写前值一致时，才用新快照的 `not_applied_ref` 给出依据并再次 prepare 原载荷。字段失败暂停依赖归属的写入，独立只读准备继续。原操作曾核验成功后，远端清空或变化不再解释为“原写入未生效”；保留首次核验来源，禁止重新发起该标记写入。类型错误、来源冲突和不可读均撤销当前 verified 结论，保留原载荷和历史核验事实。

### 摘要发送与防重

复用接管及对应 Jira 回写的有效授权，按待办稳定 id 执行 `draft`、`confirm`、`prepare_write`。接管摘要的 prepare_write 必须携带新读取的 `takeover_snapshot`（site、source_ref、含 ID 的 issue 及 current_user）；程序核对四项标记和登录身份仍与原意图一致，再允许生成评论发送意图。标记已被其它工位/run 改写时，不发送过期摘要。独立协调评论已停用，旧记录先核实退役；本评论列出预检全部仓库来源，不重复技术标记，不宣称源码准备完成。评论后紧接着处理适用的 Jira 状态同步，再恢复源码准备。

取得评论 ID 后记 `receipt result=created`，回读目标、ID、完整正文和作者；`readback` 的 `author_account_id` 必须匹配原 Jira 登录用户。已验证评论不重发；发送意图、超时或结果不明时保留原 id、正文和 operation_id，查全相关评论并唯一定位原评论，不重新生成正文或新 id。无法唯一定位时保留未知，不能把“暂时没查到”当作未发送；不承诺跨服务严格恰好一次。旧版已发送评论仍按其原正文和回执回读，不因升级补发新版摘要。明确更正来源分支后按新来源生成替代说明，普通重试不新增评论。

已知未发送可用 `receipt result=deferred` 说明原因；未知结果记 unknown。deferred 或未发送的过期草稿由待办返回标准正文及 draft_command，重新按当前事实确认；标记或预检来源未就绪时只给出补齐步骤，不附带 confirm/prepare_write。未知评论只给出原 operation 的 readback；回执已冻结则交接维护，不输出不可执行命令。字段成功但评论失败只恢复评论，不刷新四项标记。回执保存失败保留远端评论 ID 和来源，不回滚或重跑已成功接管，不用 Q1 评论替代摘要，也不阻止无依赖分析。

## 工位自动工时登记

本节描述源码候选的工时能力，实际工位须核验绑定安装是否含 `workflow/jira_worklog.py` 及其帮助；源码验证不等于已发布或 Jira/Tempo 联调通过。Agent 按任务授权自动调用计时和原生 Jira 写入，不要求研发逐笔填报或确认；不使用工具 Hook，不监听平台会话，不把工作段耗时冒充人工投入。现有接管四项字段、摘要、阶段评论、Issue Analysis/Fix Details、版本和状态同步、测试及 PR/CI 证据继续保留。

### 分类与等待

工时分类为 `takeover`（接管）、`plan`（分析与方案）、`environment`（环境准备）、`development`（开发）、`test`（测试）、`pr`（PR 与交付），分类不新增 Workflow 阶段。按实际工作切换，不用现有阶段、评论或 Jira 状态时间相减；同一时段只归一个分类。构建、启动和测试本身执行计时，等待用户确认、等审查、纯排队/等 CI、停工及其它任务处理不计；等 CI 时继续编码，应先切回开发分类。

接管读取与预检前可在空闲工位开始 `takeover`，成功建 run 后由接管入口幂等绑定原工时记录（含已暂停段），沿原段按实际工作结算；未接管成功的工作段保留原任务身份，不伪造 run 或成功。准备源码属于接管，构建装配与启动属于环境。切换、等待或返回用户前 `pause`；恢复工作另开工作段。正常阶段推进会结算已有活动段，但不根据阶段自动补算。新会话、升级接续或异常退出后，先以 `recover` 将原未结尾段保留为未计量，再开新段；同一会话隔夜恢复也执行此步骤，不从活动时间推断离线时长。明确等待边界由 Agent 发起，程序不能保证任意平台异常时自动停表。

### 计时与原生登记

TapData Profile 的 `jira.worklog_reminders=true` 在正常待办中提示未启动计时、暂停及其它会话未结段；其它项目默认不启用此提醒。`task next`、`quality status` 和 `external_sync status` 复用工时模块的只读投影，不创建计时材料，不把缺记录认定为已漏记多少时间。继续实际工作才按返回指引 start/resume，等待仍保持暂停；新会话或异常恢复先 recover。已有待登记或未知发送段附原 issue/run 与工时查询入口，未知发送只回读。已完成或已归档任务不产生新的计时提醒，清理仍只保全已有材料；提醒不参与质量门禁。

使用绑定安装的 Python 入口，`--dir` 为工位。每个工作段生成一次稳定 `segment-id`（8—80 位小写 ASCII 字母、数字及连字符），重试复用；建 run 后所有写调用带 `--expected-run-id`，空闲接管前省略。说明使用简洁单行本次工作，不包含版本、工位、run、用户名、起止时间或登记 ID。

```sh
python3 <agenticops-root>/workflow/jira_worklog.py start --dir <工位> --issue-key <JIRA-KEY> --expected-run-id <run-id> --segment-id <稳定段ID> --category plan --summary '定位缓存阻塞并确定修复方案'
python3 <agenticops-root>/workflow/jira_worklog.py pause --dir <工位> --issue-key <JIRA-KEY> --expected-run-id <run-id> --segment-id <稳定段ID>
python3 <agenticops-root>/workflow/jira_worklog.py status --dir <工位> --issue-key <JIRA-KEY>
```

在接管完成、检查点、暂停返回及退出前主动处理已结算段；不等整个任务结束，也不为每条工具调用建一条工时。同一工作尚未发送时可 `resume --segment-id <原段ID>`，累计实际执行片段并排除中间等待；已发送或返工另开段。零秒段不登记，不向上取整虚增耗时。Worklog 使用原生开始时间和耗时，说明仅为“环节｜本次工作”，如“测试｜并发回归通过，12 项”。作者由当前 Jira 登录用户产生，不冒充任务经办人；防重元数据只存 Worklog property，不进入说明正文。

默认复用现有 MCP，无需另配 API Token 或新增 Jira 客户端，沿用 Jira 登记时自动扣减剩余预估的行为，不自动加回。发送前沿接管入口核验当前归属，再用同一连接读取站点、任务 ID/key、当前用户、四项标记及完整 Worklog 列表，作为 `prepare --snapshot <文件>` 输入。快照保留 `site/source_ref/issue/current_user`、`worklogs_complete=true/worklogs`，实际核验工具后声明 `capabilities.worklog_create=true`、`capabilities.worklog_property_edit=true`。程序保存创建意图、既有 ID 和精确目标后，输出 `addOrEditJiraIssueWorklog` 调用，说明只含分类和本次工作。

实测当前 MCP/Jira `timeSpent` 不接受秒单位，小数分钟会成为整分钟，因此 MCP 载荷只用向下取整的整数分钟：不足一分钟保留原段，继续同一工作时用 resume 累计；已登记段的秒级余量仍保留在原记录和保全材料，不冒充全部登记。REST 秒级能力与 MCP 分开，不用小数分钟或上取整补差。

创建后立即保存返回的 Worklog ID，再读完分页并展开 `properties`，用 `bind --snapshot <文件>` 核对原作者、目标、开始时间、整数分钟对应的秒数及正文；快照保留原 `site/source_ref/issue/current_user`、`worklogs_complete=true/worklogs`，成功响应的 ID 放在 `created_worklog_id`。只有绑定到唯一新工时后，才输出 `editJiraEntityProperty`，写入 `atlassian-mcp.agenticops.worklog`（MCP 允许的属性命名空间）。已有其它归属不覆盖。再次回读属性和工时，用 `complete --snapshot` 置为 verified。MCP 可返回 Markdown 正文，按当前表示校验，不要求伪造 ADF。

创建响应丢失时，bind 仅从创建前不存在且原作者、目标、开始时间、秒数和正文全部匹配的记录中定位；没有或不唯一就保留未知，不能再次创建。已绑定 ID 后的属性失败只恢复同一 ID 的属性，不新建 Worklog；补写相同属性值可幂等收敛。两步写入不是跨服务事务，不承诺全局强互斥或跨工位严格恰好一次。verified 不再发送；已产生意图后再次 prepare 不输出创建载荷。“没有查到”不等于未写入。只有原创建明确返回 400/401/403/404/413/422 且能证明未生效时，才用 retry 导入原 `rejected_request_digest/http_status/rejection_ref` 和完整列表恢复同一意图；已发现新工时或已绑定 ID 禁止重建。

已有 REST 原子属性意图仍沿原载荷回读；拥有直接 API 能力时可声明 `capabilities.worklog_properties=true`、`capabilities.adjust_estimate_leave=true` 使用秒数和 `agenticops.worklog` 属性，不将旧意图改为 MCP 模式或改变原预估策略。没有适用原生能力时 defer 保存已知未发送原因，继续无依赖工作。输入来源和能力由 Agent 实际核验，程序不认证外部事实；普通评论不能冒充 Worklog。

MCP 工时创建响应已包含原任务身份、工时 ID、开始时间及实际耗时时，可直接向 `bind` 提交 `receipt` 来绑定工时并准备属性写入。属性响应明确返回该键已创建或更新时，向 `complete` 提交 `receipt` 即可结算。两处回执均提供 `site`、`segment_id`、发送前返回的 `request_digest`、原生 `response` 及 `source_ref`。重复导入创建回执不会重新生成属性请求；原响应缺项或未知时沿绑定工时定向恢复。

REST 原子创建的 201 响应若确实返回已保存工时和原操作属性，可将原响应工时放入 `receipt.response.data.worklog`，附 `http_status=201` 及同样的操作绑定字段，直接提交 `complete`。响应缺值、实际时长差异或属性未返回时沿原工时定向核验。REST 开始时间使用 Jira 接受的毫秒及无冒号时区格式。若真实请求和回读证明服务端按分钟向下取整，在快照声明 `capabilities.worklog_precision_seconds=60` 并提供 `worklog_precision_ref`；新请求只发送完整分钟，不足一分钟保留累计。旧意图也只沿原属性唯一定位、核对作者/任务/时间/正文，并仅接纳该精度下的精确向下取整值，记录 `logged_seconds` 与 `unlogged_seconds`；不改原载荷、不重发差额。没有精度证据、其它时长差异或归属变化仍拒绝。真实已登记时间与未登记余量分别披露并保全。

### 恢复与保全

工时功能拥有 `evidence/jira-worklog-<JIRA-KEY>.json`，只存计时、待发送内容及回执；Jira Worklog 是工时事实源，不建立分析台账。缺文件表示尚未启用，不从旧任务历史补造工时；残缺或未知格式保全后核实，不手改状态。原 run 恢复不重置段，旧 run 记录不能直接作为新 run 的发送依据。归属改变先暂停受影响同步，新会话不接续旧计时尾段。

待登记、未计量和未知写入进入既有 `sync_actions`、警告及接续材料；归档可保留已有 JSON 状态，跨工位从 Jira 接续点核对原属性和载荷后续办，不重新推算时间。清理前停止计时，先同步或把剩余段和原发送线索保存在可回查的接续材料；未知操作按既有 `unresolved_operations` 要求定位，不能随本地文件删除丢失。completed 后只核对已有发送意图，不新增工时；应在完成前结算和同步，剩余警告如实交接。计时和同步失败只影响工时记录，不作为质量通过、业务阶段完成或系统级阻塞的替代判据。

## 同步待办与有限回执恢复

TapData 的 `publication_mode=collaboration` 启用接管摘要和协作信息评估；历史 `checkpoint` 模式仍按原合同恢复。`takeover` 完成视图及恢复边界见[工位合同](../architecture/single-task-station.md#接管完成视图与恢复)。水印命令也返回相同待办，标记核验后直接提供摘要 draft_command；按实际返回的下一步继续。接管成功、阶段推进、quality apply/status、task next 及 external_sync status 返回 `sync_actions`；它覆盖已确认但未发布的历史检查点，不只看下一阶段。查询不写状态，不代表已获得外部写入权限或同步已完成。接管摘要只说明准备事实，不冒充 Q1 通过；Q1—Q6 保留有效确认；协作模式由 Agent 判断新增信息，同轮相关进展合并为普通草稿，不要求逐检查点发布。

Agent 在当前授权内处理动作；缺少授权时先询问对应动作范围。评论按现有 draft/confirm/prepare_write、原生调用、receipt/readback 顺序处理。稳定 id 复用原记录；尚未发送的过期草稿重新生成确认，已经发送或结果不明的记录只先回读原目标和原正文。新确认不授权重复发送。`refresh_required` 只表示当前材料变化，不撤销原外部调用事实。

状态、水印和字段按各自入口核验，不自动改写任务描述或猜填审批字段。接管状态同步允许在 task_intake/design_review/implementation 补查；更晚阶段交接人工，不回退 Jira 状态。同步失败明确原因及后续动作，不阻止无依赖的本地工作；unknown 或无法证明未写入的 failed 先核清。安全退出判定不消费容错展示结果。

completed 后可通过原 quality receipt/readback、jira_status complete、jira_watermark complete 核对已有意图；不新建或重发。恢复窗口与限制见[工位合同](../architecture/single-task-station.md)：epoch 28 在冻结前可回读已确认范围内的原意图；归档草稿、冻结证据或发布意图已绑定时交维护侧，不改状态绕过。无原意图的字段仅作只读观察，不记录终态同步成功。水印回读原版本不等于当前产品版本已同步。

已知未发送事项在结束前列入总结与接力；归档后不自动跨 run 补写。`sync_diagnostics` 表示待办展示失败，应查询原操作；若返回 `local_write=committed`，质量记录已保存，不得重复 apply。兼容旧 `deferred-summary` 配置；`checkpoint` 生成逐检查点评论，`collaboration` 生成协作信息评估和字段同步动作。

## 源码定位与实时核验

同类实现证据保存仓库标识、仓库内相对路径与完整 Git SHA。源码位置由工位既有 `source/<owner>/<repo>` 规则即时解析，并核对当前任务登记、源码准备状态和冻结仓库身份；不接受质量事件提供的绝对路径，也不在新质量事件中保存 `source_path`。原始证据、用户正文和报告引用仍按项目规则扫描，不增加内部路径白名单。

历史重放仅恢复记录，不重新执行同类实现的 Git 查询；当前报告、方案确认、实施授权及相关阶段推进必须执行实时核验。核验能力或源码缺失不能解释为通过。临时定位与核验结果不进入业务确认摘要；方案、仓库或引用版本变化仍使相关确认失效。此边界只针对同类实现查询，不表示其它验证材料不再复核。

当前报告的方案检查点返回 `source_issues`：包含类别、引用序号、问题、责任人、补齐动作和受影响检查点。`evidence_gap` 要求研发与 Agent 修正或补齐依据；`tool_failure` 要求恢复工具后重试，无依赖工作继续。不回显本机路径或 Git 原始错误。Q2 核验失败阻止对应确认与实施授权，不阻止 Q1 合规记录和既有评论回执、回读；不新增强制通过入口。其它阶段仍按原配置检查实际输出。

发送准备按当前规则重新扫描已保存的完整正文，拒绝时不增加质量 revision、不生成发送意图。历史外部写入结果未知时先核对原操作，不因新扫描规则或方案核验故障盲目重发。归档继续执行原有脱敏。

旧版本不能重放无 `source_path` 的同类实现确认，新版读写语义使用 epoch 18。旧事件不改写，不承诺全部旧摘要不变，也不在线继承旧 run 或确认；按[更新与回退](update-and-rollback.md)先由原版本保存材料、核对未知外部结果、退出任务并显式 purge，再更新和初始化。该操作不由质量工具自动执行。

## PR 正文发布与回读

PR 与 Fix Details 共用[交付文案内容](#交付文案内容)的事实组织方式。PR 面向单仓审查，说明触发条件与修改前后行为、本仓实际变更及依据、当前验证结果、风险和跨仓依赖；其它仓成果只作为明确标注的依赖，不串用 SHA、报告或通过结论。按目标仓库已有模板组织内容，没有模板时可用“问题与变更、验证、风险与依赖”三个短段，不要求固定标题或空章节。Draft 如实保留未完成项，正式提审仍按现有 PR Ready 条件。

本轮源码同步按[PR 前同步检出来源](task-authorization.md#pr-前同步检出来源)在正式验证前完成。Draft 总结注明候选完整 SHA、已完成结果和待验收事项；最终提审总结注明本轮已纳入的目标提交 T、当前 PR Head H，并保留本地、人工验收的独立结果及 CI 证据入口、缺口与处置；正常 CI Checks 流水不重复，实际结果和报告仍按原验证合同核验。Q4 通过不能写成 CI 通过，未执行、失败、未知或跳过不能写成 PASS；总结只是现有证据的摘要，不另建验收记录。

推送新候选时更新正文的版本与待验证状态，保留旧报告的原执行版本，不能让旧候选的“全部通过”继续描述当前 Head。必要验收和 CI 结果齐备后再更新最终总结；符合现有具体缺口处置的，保留真实结果和处置依据。写前与写后均核对当前 PR Head 与总结中的候选一致，Head 漂移时重新整理，不把正文比对成功当成验收版本匹配。正文写入失败或结果未知时先核查原 PR，保持总结待同步，不能报告提审总结已完成。

PR 正文使用 UTF-8 Markdown 文件和真实换行，通过文件编辑能力生成，不把完整正文拼入 Shell 命令。CLI 创建和更新使用 `gh pr create --repo <owner/repo> ... --body-file <正文文件>` 或 `gh pr edit <编号> --repo <owner/repo> --body-file <正文文件>`；API/MCP 直接传递真实多行字符串，由客户端序列化一次。不要用 `echo -e`、`eval` 或全局反转义转换正文；双引号中的美元符号、反引号及命令替换可能被 Shell 解释，字面 `\n` 也不等于真实换行。

每仓独立准备正文，核对变更、验证结果和未执行项；文件放入当前任务已有证据位置，使用 `task.py interaction-path` 分配。不得将敏感日志或本机绝对路径写入对外正文。纯正文修正不改变源码，不触发来源分支 Merge、代码重验或重新创建 PR；原有代码交付和验收要求保持不变。

```sh
python3 <agenticops-root>/workflow/pr_body.py preflight --body-file <正文文件>
gh pr view <编号> --repo <owner/repo> --json number,url,body > <回读.json>
python3 <agenticops-root>/workflow/pr_body.py compare --body-file <正文文件> --readback <回读.json> --repository <owner/repo> --pr <编号>
```

先预检再由 Agent 在已有授权内原生发布；发布后重新取得包含 `body` 的当前 JSON 并比对。显式检查原生回读的退出状态，不使用失败调用、旧文件或人工拼造的快照证明成功。API/MCP 回读整理成同一对象 `{number, url, body}` 时保留原始来源，不对 body 二次解码。企业 GitHub 通过 `--host <主机名>` 指定目标站点。正文匹配仅证明传输完整，不证明 Markdown 渲染效果、技术内容或验收结论正确，发布前仍需审阅正文。

工具仅本地读取指定文件，不联网、不写状态、不发送或修正正文。返回 0 表示预检有效或正文匹配，3 表示正文或目标不匹配，4 表示输入不可读取或格式无效。空正文、非法 UTF-8、NUL、孤立 CR、BOM 不通过；疑似用字面 `\n` 拼接标题和列表只返回 warning 及行列，合法代码示例可以保留，不能自动替换。比较只规范化 CRLF 为 LF，不裁剪空白或末尾换行，不解释反斜杠转义；JSON 表示的真实换行与正文中的字面转义分别处理。输出只含诊断与摘要，不回显正文。仓库、主机及 PR 编号必须与回读 URL/number 一致。

编辑已有 PR 前保留最新原文，与拟修改正文比较，保留其他人的更改；写前再次回读确认原文未变，变化时重新整理，不能覆盖。普通 CLI 编辑不提供原子条件更新保证，短窗口内并发仍可能发生；已知有同时编辑者时先协调，写后核对并披露冲突，不声称消除了并发风险。

正文回读不匹配时，只暂停相关描述发布/修正及“描述已核验”的结论，不阻塞无依赖编码、测试或 CI 观察；PR 存在、正文匹配、代码与 CI 通过分别报告。调用超时或结果未知先定位原 PR 并回读，不重建 PR 或盲目重发。通用正文传输比较不认证快照来源；TapData 的测试总结、版本标识和补测关联另按下述项目合同进入 PR Ready 预检，不能以传输成功替代质量核验。

### PR 内容模板与兼容发布

PR 总结面向当前候选。按目标仓库模板组织“变更说明、IT 用例与覆盖、风险与依赖、尾部信息”，简单改动可以合并短段，不保留空章节；不修改目标仓库模板文件来满足本合同。问题说明给出触发条件和修改前后行为，技术解释由 Agent 核对真实 diff 后撰写。

IT 区块按本次应测场景与逐用例计划展示新增、修改、复用及实际定位，删除用例时由 Agent 从真实 diff 说明删除原因及替代覆盖；现有计划没有删除类别，不为文案添加质量状态。已有测试类或通过数量不等于场景覆盖率，不推算百分比，不强行补齐所有测试层级。没有 IT 变更也须解释复用覆盖或不适用依据。区分应写未写、已写未执行及框架不支持；手动替代保留真实用例、结果和跟进。

正常 CI Checks、计数和流水不再复制到自动覆盖区块，CI 仍按原合同分析和核验；未触发、跳过、零用例、缺报告、失败和具体处置必须可见。本地独立复现、旧实现失败/修复后通过、实际环境验证等 CI 无法表达的证据可简要保留。充分 IT、Manual Test、Q4、当前 Head、PR Checks 与具体例外要求不变。

```markdown
## 变更说明

具体触发条件、修改前后行为及本仓关键实现。

## IT 用例与覆盖

本次用例变更及应测场景映射，使用 required_pr_summaries 的当前覆盖区块。

## 风险与依赖

具体未覆盖或未完成事项、关键跨仓依赖、兼容性及适用回滚方式。

---

关联任务：任务链接
关联 PR：需要时填写
验证代码：当前完整 Head
AgenticOps 版本 本次实际版本
```

普通任务链接、完整 Head 与 AgenticOps 版本统一置尾一次；影响评审或交付的依赖和阻塞须在正文说明，不因置尾而隐藏。`required_pr_summaries` 以分隔线区分覆盖区块和尾部版本信息，允许在两者之间插入风险与依赖，保留人工正文；发布检查仍严格核对当前区块、版本和必要关联，不把自由文案当作自动语义证明。沿用旧式长总结且当前事实与本次发布版本仍匹配的 PR 可继续核验，不因排版切换追加新总结；更新正文时采用新式区块，不能同时追加新旧两套。旧式接纳仍核对当前 Head、证据和实际版本，不复活过期材料。

## 共同验证材料

使用现有 `quality.py apply --issue-key <key> --expected-run-id <run> --expected-revision <当前revision> --input <json> --dir <station>`，输入为 `{"action":"verification","payload":{...}}`。每个仓库分别提交材料，内部自动绑定源码版本与仓库登记；不是新任务类型或执行引擎。新 source_sync 仅绑定所属仓，local/ci/review 仍绑定全部任务仓。写前先 `quality.py status`，source_sync 还会实际读取已准备的任务工作树并核对包含关系。原生报告的真实性、依赖清单和语义分析仍由 Agent 核对，工具不认证来源或判断断言含义。

TapData 的 [IT（Integration Test）](../glossary.md) 指 TapData 集成测试。功能与缺陷在同一次 Q2 方案确认中分别把 `integration_tests` 写入 `implementation_plan` 或 `fix_plan`，不增加确认轮次。每项给出 repository、scope（稳定的模块/行为范围）、level（从 Wiki 和源码判断的单一级别，如 `L1`；不适用写 `N/A`）、knowledge_ref（文章路径）、rationale（源码判定依据）、case_strategy（该场景的覆盖思路）、framework_supported（框架是否支持）、framework_ref（Wiki、方案与任务源码核验依据）、cases（逐用例计划）和 execution_plan（入口、环境、定向调试、模块回归、CI 触发与报告验证安排）。每个任务仓库至少一项；同仓库同 scope 涉及多个级别时拆行，`repository + scope + level` 不重复，不再填写 `L1,L2`。级别定义查询 Wiki 并用任务源码核验，工具不判断语义或固化 Wiki 分级。

每行的 `cases` 列出 `id`、`change`（reuse/modify/new，分别表示复用/修改/新增）、`reason`；复用与修改还提供 `baseline_ref`，引用原用例位置、版本及断言依据。用例 id 复用既有引用或质量 item 标识，在该场景/级别内唯一，不建立另一套编号台账。同一级别允许混合三类用例，不能只用一段文字把整个任务归为“新增测试”。适用级别必须列出用例；`N/A` 使用空 cases 并说明不适用依据，框架不支持不能写成不适用。

项目 `verification_plan` 配置选择方案事实、字段、方式、材料种类及字段形状。TapData 的 CI 材料按 scope/level 精确对应方案，每个结果标记 `method=integration` 和单一 `level`；一个级别 PASS 不替代另一级别，普通单元测试或 lint 不充当 IT 结果。`required_scope` 仍是去重的场景列表；同一 scope 下的多个 results 按 level 区分，不需要拼接或制造新场景名。实际验收继续复用 item/execute，逐用例材料引用其结果或原始报告。本地验证沿用既有合同，不因某级测试只适合 CI 或完整部署而增加本地免测确认。

方案内容（含用例分类与清单）变化使旧 CI 材料及缺口决定失效；源码版本或 CI 观察变化仍按既有绑定失效；报告内容变化须重新分析登记，工具不凭引用自动检测远端报告变化。维护 schema 约束材料完整性，真实行为覆盖仍需 Agent 审查。

所有材料提供 kind、repository、target_revision（当前完整 SHA 或首轮本地源码指纹）、source_ref。其余内容如下：

| kind | 材料 |
|---|---|
| local | analysis_ref（变更/用例缺口判断）、case_review_ref、case_version、dependency_analysis_ref；required_scope 列出全部应测模块及场景，results 对每项给出 scope、result、report_ref |
| ci | local 的相同范围及报告字段，加 run_ref、attempt 正整数、head_revision（本次 PR Head）、checkout_ref（实际测试源码及该 Head 的对应依据）；完全未触发运行使用下述 not_triggered 形式 |
| source_sync | source_branch（登记的检出来源）、source_revision（刚回读的来源 SHA）、before_merge_revision、observed_at、impact_analysis_ref；sync 由工具实际生成，用户输入不能代替 Git 核对 |
| review | complete=true 表示已完整分页回读；items 逐项记录 id、source_ref、reason、status（fixed/not_applicable/accepted_gap/pending），fixed 必须有 verification_ref；无意见使用空列表并保留回读来源 |

results 中 result 使用 PASS/FAIL/UNKNOWN/NOT_RUN/SKIPPED。PASS 另需报告中的 tests、failures、errors、skipped 非负整数，tests 必须大于零，其余必须为零。非 PASS 保留原结果；若研发明确接受该项缺口，提供 decision，包含 reason、uncovered（精确等于该 scope）、follow_up、proof（actor/source=user_message/reference/at）。TapData IT 的执行决定还须提供 `level`，精确等于该行级别；不能借用其它场景或级别的确认。review 的 accepted_gap 也提供这组明确处置。

没有 CI 运行时，CI 材料使用 `run_status=not_triggered`、当前完整 `head_revision`，`source_ref` 引用 PR/触发配置的真实回读，所有 results 保持 `NOT_RUN`，不得填写 run_ref、attempt、checkout_ref。已有运行但未执行集成测试仍使用该运行的真实信息；未触发、跳过、零用例、缺报告分别写入 report_ref 引用的缺口分析，使用 NOT_RUN/SKIPPED/UNKNOWN，不能借其它 Checks 成功填写 PASS。完全未触发时仍需记录真实观察；是否提审按下述 PR Ready 具体 Checks 例外决定，不能改写为 PASS。

发现这些缺口时主动请求研发明确本次仓库/PR Head、具体未覆盖场景、原因及补测/延期/风险处置；待回复时可保存无 decision 的原始材料，工具提示缺口未处置。研发决定仅解除该范围的材料缺口待决状态，不修改原始结果，不替代选定用例验收、失败修复、PR Checks 或 Jira 服务端条件。TapData IT 编写及执行闭环按下节处理；缺口决定仍保留原结果，不能代替要求的自动或手动验证。

### 测试编写缺口与 PR 总结

TapData 功能与缺陷统一按需求、实施方案、Wiki 和目标版本源码判断测试级别、框架能力及逐用例覆盖。Wiki 描述不等于代码已支持；没有用例不等于框架缺失；存在用例文件不等于断言覆盖或执行通过。资料冲突时做最小验证，关键依据不明保持待核实，不能把临时环境故障归为框架不兼容。框架与覆盖判断由 Agent 分析，Workflow 检查计划、证据、关联和版本，不认证外部报告真实性或语义去重质量。

先选择足以覆盖本次行为和风险的最小测试组合，再判断所选用例的框架支持情况。L1/L2 已充分覆盖时不额外增加 L3；完整验收不等于每个层级都要执行。确有跨组件缺口时说明现有测试未覆盖的具体交互，补充最小验证，不把 L1 改名为 L2，也不把项目对已选 L3 的手动路径要求解释为所有任务必须选择 L3。

```mermaid
flowchart TD
    A[Q2 确定应测场景及逐用例计划] --> B{框架支持？}
    B -- 支持 --> C[复用、修改或新增自动化用例并执行]
    B -- 不支持或当前 L3 --> D[关联 Jira Manual Test 与质量检查项]
    D --> E[完成手动验证并按现有验收确认结果]
    D --> F[按场景去重，复用或新建兼容任务]
    F --> G[关联手动用例及业务任务，回读核验]
    E --> H[Q4 检查手动证据及 Jira 关联]
    G --> H
    C --> I[CI 核对逐用例自动化结果]
    H --> J[PR Ready 汇总自动覆盖、手动结果和 Jira 跟进]
    I --> J
```

项目 `verification_plan.case_coverage.mode=jira_manual` 启用当前合同，`manual_levels` 声明当前不支持的级别（TapData 为 L3），`assignee_account_id` 声明框架兼容任务负责人的已核实账号（TapData 当前为 Hardy），`jira_base_url` 声明站点，`acceptance_checkpoint` 复用 Q4。L1/L2 不支持与当前所有 L3 必须采用手动路径。功能任务正常自动化路径仍不强制独立 Jira Test；手动路径始终需要。

Q2 每个适用级别列出逐用例计划。框架不支持的每个 case 通过 `manual_item` 引用已有质量 item，方式为 `manual`、本仓修复后 Q4、预期 PASS；可先使用 proposed 创建意图，不要求未来的 Test key 和执行结果。创建或关联真实 Manual Test 后，补入 item 的 `case_ref`（Jira key）及 `case_version`，沿现有 item/execute/decide 记录当前完整 SHA 的执行证据与真实用户确认。没有手动执行、失败、跳过、风险接受均不等于手动闭环完成；继续无依赖工作，只停止受影响验收。

兼容任务先按被测行为、前置条件、预期结果和缺失能力检索去重；已有任务覆盖同一场景则复用，否则新建。新建时显式指派给项目配置中的负责人，复用时核实实际负责人是否符合配置。说明框架缺失原因，关联全部对应 Manual Test 和原业务任务。跨仓可共享同一兼容任务，不逐仓建卡。关闭的历史任务须核查能力是否真正交付；泛化的 L3 建设任务不自动等于覆盖具体场景。外部写入未知先回读，不重复创建。取消每仓 GitHub Issue 及 PR/Issue 双向链接要求，历史 Issue 不自动删除或关闭。

兼容任务是交给 IT 测试框架维护者的研发工作，不是业务验收过程的摘要。标题应直接说明“IT 测试框架”、受影响能力及拟补齐的行为，例如“【IT 测试框架】补齐 PostgreSQL 视图轮询到目标更新的组件集成测试支持”；仅写“兼容跟进”“自动化覆盖”无法识别工作归属。无需固定前缀或用标题关键词替代内容判断。

正文面向未参与原会话的维护者，先说明需要完成的工作，再给必要依据。按任务复杂度用连贯段落或列表讲清以下内容，不要求另建表单或复制全部现场日志：

- **能力缺口及证据**：待验证的输入、调用链与预期行为，现有测试入口能覆盖什么、不能覆盖什么，以及实际核查的源码版本和位置。只有缺用例时沿业务测试开发补齐；只有环境暂不可用时处理执行缺口。未找到入口只能说明尚未核实，不能断言框架不支持；现役手动路径要求跟进时，应将最小能力核验和随后复用或补齐的分支写入任务，不能虚构缺失模块。
- **研发动作与交付物**：明确需要复用或增加的组件装配、fixture、驱动/适配、断言、数据库供应、清理或运行入口中哪些与缺口相关。说明要交付的最小框架能力、代表性自动化用例、运行配置/说明和报告；不要只要求“评估并实现”“完善覆盖”，也不为凑清单要求改动所有部分。源码落点已核实时给位置，未核实时给排查入口和待确认点，不猜造仓库或接口。
- **完成标准**：用具体数据或场景描述正确结果和应被发现的失败，给出可重复执行方式、非零用例报告及代码/制品版本依据。复用现有 CI，不把配置文件存在、建票成功或业务合并当成完成；按实际需要覆盖隔离、退出清理和失败诊断。
- **输入与边界**：关联业务任务和 Manual Test，说明各自提供的候选制品、步骤及预期，明确依赖就绪前能做什么。区分框架维护、业务功能实现和当前人工验证的责任，不把产品功能开发或代做人工验收无意转给框架维护者。

创建前由 Agent 按上述内容做语义复核，创建后回读标题、正文、负责人和关联，确认维护者不读原聊天也能回答“补什么、从哪里查、交什么、怎样算完成”。只有指派、链接和缺失原因非空不证明任务质量合格；该复核不新增审批或 Workflow 状态，也不要求程序判断自然语言质量。

例如，已有真实数据库连接器用例但缺少轮询到目标匹配的交互覆盖时，任务应要求核验现有组件装配、复用或补齐真实轮询与目标写入链路、添加“新增记录到达且原记录按键更新不重复”的自动化断言，并交付执行入口和报告；仅复述业务目标或写“请支持 L3”不足以交接。若最小验证证明已有框架可直接编写该用例，就复用它，不继续宣称框架缺失或机械建设更高层级。

Manual Test 以内容完整性为要求，不强制标题、Markdown 排版或 Jira 字段布局。定义必须说明测试目标、前置条件、操作步骤、输入数据、预期结果和必要清理；没有特殊数据或清理时明确写“无”。Agent 从 Jira 原生字段或正文逐项核对，`definition_refs` 保存各项对应的可回查来源位置（goal、preconditions、steps、input_data、expected_result、cleanup），无需另抄整份用例。检查点核对来源完整性，内容是否足以执行由 Agent 与研发评审，不能用非空字段冒充语义验证。

创建 Manual Test 前读取当前 Jira 操作用户，创建请求显式使用该用户的 accountId 作为 Assignee，创建后回读核验。分派不一致或写入结果不明确时，先核对并修复原任务，再继续依赖步骤。复用已有用例时保留其负责人。该创建规范由 Agent 使用原生 Jira 工具执行，本地检查点不冒充 Jira 创建接口。

每次执行的执行人、时间、环境、代码版本、实际结果和证据保存在执行记录中，通过既有 execute/decide 关联用例与确认，不回写用例定义。用例版本应引用定义版本或定义内容摘要，不使用会随评论、执行或负责人变更而变化的整个 Jira updated 时间；只有定义发生变化才更新用例版本，并重新核验受影响的执行证据。重复执行追加记录，保留历史结果。

Jira 回读沿现有 `verification kind=local` 保存 `it_followups`，每个元素对应唯一 `scope + level`，包含 `tests` 和 `task`。它属于当前 run 的验证证据，不是新任务台账；方案或代码变化后重新核验，归档和恢复沿现有质量材料处理。

| 回读对象 | 必需内容 |
|---|---|
| tests 每个手动用例 | key、url、test_type=Manual、case_version、definition_refs（六项定义内容的核验来源）、business_issues（关联的业务 key）、source_ref、observed_at（带时区） |
| task 兼容任务 | key、url、assignee_account_id、reason（缺失原因）、dedup_ref（检索与场景比对来源）、manual_tests（实际关联 Test key）、business_issues、source_ref、observed_at |

上述列表必须来自原生 Jira 回读，不能把拟写入内容当作事实。Q4 集中核对用例映射、当前版本手动 PASS 和 accept、Jira 关联、负责人及去重依据；同场景重复回读拒绝，多个场景可引用同一实际兼容任务。恢复只复用仍有效材料，不重复建卡。Q2 不要求未来执行和回读；Q4 不要求未来 CI 材料。缺项、不可用和未知写入保持具体待办。

CI `case_coverage` 继续描述自动化覆盖，cases 与本场景/级别计划 id 精确对应。框架支持时，所有用例须 written，提供 case_ref 和真实报告；新增/修改另需 change_ref。测试闭环完成要求实际 PASS 及有效计数。框架不支持时保留 missing/NOT_RUN，所有自动化用例均为 missing/NOT_RUN；手动证据由既有质量 item 引用，不将自动化改成 PASS，也不额外索要一次缺测决定。N/A 使用空 cases，不得冒充 PASS。框架支持但未写仍须补齐。用例已写但因环境或 CI 问题未完成时，保留研发对当前场景、级别的明确执行缺口 decision，允许按既有流程继续提审，但 PR 必须标明“测试闭环未完成”及实际结果、原因和后续处置。原始 FAIL 只有报告明确归因为环境问题（result.failure_kind=environment）才适用该例外；断言失败或归因未知不能当作环境/CI 未完成例外。决定不能替代手动路径的验证，也不将非 PASS 改写为 PASS。非 IT 质量处置与 PR Checks 具体例外仍沿原合同。

例如 L1 自动化通过、L3 手动通过且兼容任务已指派给项目配置中的负责人：两行分别保留 L1 covered/PASS 和 L3 missing/NOT_RUN；PR 同时显示 L3 的手动用例、版本、PASS 证据与兼容 Jira 链接。框架兼容任务后续补齐自动化并回归后关闭，原业务合并不自动关闭它。

PR 创建和每次更新正文都包含可见的 `AgenticOps 版本 XXX`。版本通过 `python3 <agenticops-root>/bootstrap/product_version.py --product-root <绑定的安装根>` 读取，不使用业务版本、接管时旧版本或人工猜值。安装版本无法核实时保留待同步，不填占位版本冒充完成。

PR Ready 复用 `interactions/pr-ready-input.json`：`pull_requests` 每条回读包含 body、repository、number、url、headRefOid、state、isDraft、source_ref、observed_at；允许 Draft 通过预检，真正 ready 仍要求原生退出 Draft。不再需要顶层 GitHub issues 回读列表；Jira 兼容关联使用上述本地验证材料。

`pr_ready.py` 的 `required_pr_summaries` 返回当前逐仓可见 Markdown 总结：当前 Head、框架支持与依据、逐用例复用/修改/新增、自动化完成与执行情况；手动路径另展示手动用例版本、实际结果、证据及兼容 Jira 链接。原样纳入 PR 正文并回读，不隐藏在注释或代码块。缺完整材料的 Draft 如实披露待办；最终提审重新核验手动闭环和自动化报告。代码、方案、用例或执行变化使受影响材料和确认失效；CI 观察变化沿已有规则处理，不重复运行未受影响测试。

历史事件仍使用事件内原规则重放，包括旧 GitHub Issue 合同，不改写历史 PASS 或补造关联。当前项目检查使用新合同；旧计划缺 framework_supported/framework_ref、缺手动映射或回读时由 Agent 核实后通过既有入口补齐，并重新确认受影响方案与证据，不手改日志、不因本变更强制重建 run。状态采用遵循工位功能校验合同；本功能未改变数据目录或清理接口。

跨仓 Jar 材料使用 jars 列表，每项包含 built_sha256、consumed_sha256（必须相同）和 loaded_from（实际加载证据）。local 另给 built_path、consumed_path 绝对路径，写入及检查点复核内容哈希；这两个路径仅保存为本地恢复元数据，不进入 Jira 摘要，其它材料仍按项目规则扫描。没有 Jar 时省略列表，但 dependency_analysis_ref 仍须说明分析依据。CI 使用运行内文件与加载证据，不冒充本地文件核验。报告引用、版本及统计从实际执行取得，不能为满足字段填造数字。

TapData 功能和缺陷使用相同配置：Q3、Q4 要求 local/source_sync，Q5、Q6 再要求 ci/review；PR Ready 要求 local/source_sync/ci，同时保留现有 PR Checks 和人工验收规则。local/ci/review 在任一任务仓代码或登记变化时失效；CI 重新观察后需重新核对并登记 CI 材料。本地 Jar 变化也失效。遗漏范围、未处理失败或待处理审查意见阻止对应检查点，人工接受的缺口保留原结果。

新 source_sync 的 `binding_version=2` 由工具生成，禁止调用者指定。仅所属仓的源码版本、repository/base_branch/work_branch/base_sha/catalog_digest/approved_scope/verification_method 变化使它失效；无关仓变化不使该来源事实失效，新增仓仍需自己的材料。旧事件缺少版本时继续全仓绑定，未知版本拒绝，不复活历史确认或授权。记录只证明 observed_at 时核对的 source_revision 包含关系；来源刷新时机遵循[PR 前同步检出来源](task-authorization.md#pr-前同步检出来源)，不保证远端以后不再变化，也不因 PR 元数据更新强制刷新材料。该语义改变须按[更新与回退](update-and-rollback.md)跨 epoch 退出重建，不在线迁移。

源码同步后已解决问题只需无修改重验时，`failures.py` 使用 revalidate，参数同 finish，不消耗修复轮数；失败则回到 unresolved，后续修改仍须 start 记账。每次重新验证都保留事件，不能改写历史。旧 `ci.py record-fix` 已移除，CI 观察不再维护另一套预算。

研发已手工处理未解决问题时，使用 manual_result，提供 finish 的实际结果/版本/报告字段，并附 reason 和真实用户消息 proof；不消耗自动修复轮数。仍有 running 轮次时先 finish 保留当时实际结果，再记录人工处理。没有明确人工来源或实际验证，不能声明恢复成功。

当前工位 epoch 以机器契约为准；材料只属于当前 run。旧状态由原版清理，新版本不迁移历史确认。生成/清理与跨版编排的顺序见[更新与回退](update-and-rollback.md)。发布、清理和业务验收分别授权。

### 历史重放与清理收尾读取

历史事件必须按其记录时的规则、上下文和确定性绑定归约，只验证结构、身份、事件顺序、摘要、版本与原始决定，不读取当前 Git、制品文件或网络。删除当时已验证的 Jar 不应使同一历史日志变成“损坏”；损坏 JSON、非法事件、错 run 或摘要失配仍应拒绝。此边界同样适用于 checkpoint 与 auto_checkpoint 重放，不只适用于 verification 事件。

新验证写入、当前质量报告、PR Ready 和阶段推进仍须实时核验当前代码、实际制品及有效范围。历史结果可读不代表本轮仍可复用；制品缺失、Head 或范围变化应显示当前证据不可用，不把历史 PASS 改成当前 PASS，也不提供用户可写的跳过实时核验开关。接口内部区分历史归约和实时判定，历史模式不进入持久事件上下文或改变原摘要。

已完成任务归档/清理使用原完成证明、确认计划和实际步骤回执，不重新生产已清理的 Jar 或重跑验收以满足日志读取；未完成任务可以按真实结果受控 clean，不补造 completed。该历史读取缺陷的原版兼容修复与下一版退出默认分开，实施和验收边界见[统一退出优化目标](../architecture/single-task-station.md)。

清理的外部结果核验只读取既有意图和回读，并按原安全分类识别未知操作；不为该判断生成当前质量报告或新增待办正文。当前与旧 run 的未知写入仍须回读，损坏记录仍拒绝，明确未发送的同步待办按既有规则披露；实时质量报告及阶段准入的制品检查继续保留。两处解耦必须一起验证，不能通过忽略同步异常、返回空清单或复造 Jar 达到收尾效果。

## PR 审查返工

合并冲突退回沿原 Jira 和已有 PR 进入下一轮：回读退回原因与代码 → 按[来源同步](task-authorization.md#pr-前同步检出来源)处理当前目标提交 → 分析影响并更新失效验收 → 推送候选、核对 CI → 更新并回读提交总结 → 再次提审。普通冲突处理在有效授权范围内继续当前 run；方案、范围或验收预期改变时使用[同周期方案返工](task-authorization.md#同周期方案返工)。工位已释放时按[从 Jira 任务接续](task-authorization.md#从-jira-任务接续)恢复已有分支和 PR，旧报告不自动变成新 run 验收。PR Ready 后仍按[完成预检与等待合并](task-authorization.md#完成预检与等待合并)核对实际合并与 Q5/Q6，不以总结更新或冲突解决代替结项。

Agent 原生回读当前 PR Head、审查结论、普通评论和行内审查线程，读取完整分页；只读 PR 总体状态或只看最新一条评论不算意见收集完整。每条必要意见保留原始链接/ID、审查所针对提交、处理结论（已修复/说明不采纳/待研发决定）、理由、对应修改和验证。过时线程仍核对问题是否在当前代码存在，不能仅因 outdated 或线程已关闭就判为已解决。

在已确认预期和授权范围内直接修复、补用例并重验；不同意意见时给出代码/预期依据。验收含义改变、范围扩大或无法确定时交研发决策。只有具备明确外部评论授权时才回复 PR；本地可以先准备回复及证据，不擅自替审查人批准、关闭讨论或撤销请求修改。

审查指出与已有失败相同的问题时，使用 `failures.py` 的原 problem_id 和 stage=review 累计轮次，不新建预算。修改结束后重新核对检出来源、最终差异、本地测试及当前 PR CI；此前提交的批准或测试结果不能证明新提交仍满足要求。推送仍受当前任务授权限制。

Q5 前回读所有必要意见处理结论、当前 PR Head 的审查状态和 CI 报告。未决意见与研发接受的具体缺口分别记录，不能用一条总体“已处理”代替。缺少审查事实时保留未知，不能直接将 Q5/Q6 推进当作交付完成。研发处理后从当前环节继续，保留原提交、意见及验证记录；Jira 测试/处理总结引用对应意见和报告。

## 失败归因与有限修复

Agent 用原生工具分析失败。只有证据指向当前变更才自行修复；已有失败、环境问题及归因不明由研发决定。使用 `workflow/failures.py status --issue-key <key> --dir <station>` 回读当前 run 的失败记录，随后以 `apply --expected-run-id <run> --revision <读取的 revision> --input <事件.json>` 记录操作（同样携带 issue-key、dir）。输入保存在当前 run 的受控交互路径。

| action | 必需内容与含义 |
|---|---|
| observe | repository、稳定 check_id、label、attribution（current_change/preexisting/environment/unknown）、evidence；创建或更新问题，返回 problem_id |
| start | problem_id、stage（local/ci/review）；修改前占用一轮，包含本轮分析、修改、重验 |
| finish | problem_id、result（PASS/FAIL/UNKNOWN/NOT_RUN/SKIPPED）、source_revision、evidence；使用实际版本及报告，未执行如实说明 |
| decide | problem_id、decision、reason、proof；continue 另给 additional_rounds 正整数，accept_gap 另给 uncovered 与 follow_up |

`proof` 使用已有用户消息来源字段 actor、source=user_message、reference 和带时区 at，引用研发真实决定，不是身份认证。人工追加明确限定从当前累计次数起可再试几轮；接受缺口保留 accepted_gap，不写 PASS。环境问题由研发授权 Agent 处理时，也明确续修轮数。

同一问题以首次关联的 repository/check_id 定位，label 改名不改变身份；本地、PR CI、审查和恢复共用累计三轮，不因成功后再次出现而清零。Agent 必须将相同根因的后续失败关联原检查项，不能通过新建 check_id 绕开次数；工具不猜测语义上是否为同一根因。源文件或用例改名时仍使用原 check_id。中断中的轮次先以真实结果（包括 UNKNOWN/NOT_RUN）finish，不重开不记账；事实或范围变化则重新 observe 并核对人工决定是否仍适用。

记录按任务 run 隔离、带 revision 并持锁更新；重放保留归因、每轮来源及结果、决定和报告。新增失败文件不改写已有任务或 CI 文件；接入阶段检查点前，记录本身不代表流程已经强制检查全部失败，也不代替 PR Checks 或 Q4 验收。

质量检查采用“必须核对、用户决定处置”的方式。Agent 提议验收用例及验证方式，用户选择；测试工具提供执行结果，用户决定是否验收、补测、不适用、延期或接受风险。接受风险不会把失败或未执行改为通过。

本文说明稳定操作方式。项目标准来自 `projects/<project>/quality.json` 和 `admission.json`，输入及恢复契约来自 `contracts/quality-action.schema.json`、`quality-state.schema.json`。工作项与最终证据仍在 Jira；本地记录只是任务 run 的执行及恢复材料。[任务授权](task-authorization.md)和[安全边界](../security/permissions.md)独立生效。

Agent 为 Jira/MCP 调用和质量动作准备的 JSON 输入、草稿、回执、回读或日志，先通过下列命令取得当前 run 的受控路径，不要直接写入 `.agenticops/` 根目录：

```sh
interaction_file="$(python3 <agenticops-root>/workflow/task.py interaction-path \
  --issue-key "$task_key" --expected-run-id "$task_run" \
  --name jira-snapshot.json --dir "$project_station")"
```

文件名使用 lowercase-kebab-case，可选扩展名 json/jsonl/log/md/txt。interaction-path 返回 `.agenticops/evidence/interactions/` 内路径，仅当前 run 可写；归档尽力记录已有结果，不停止开发；release/clean 收尾移除活动副本，记录缺项不阻塞退出。不用根目录文件名前缀模拟任务归属。

原 run 在新会话恢复时，先核实停写并完成本地执行接管，再在上述命令追加 `--purpose takeover`，为四项标记原生回读或旧协调退役准备输入。该用途只分配本地材料路径，核验当前 run、未结束状态、本地会话占用和路径边界，不要求先有本会话的远端归属证明；随后仍由 coordination retire、jira_watermark prepare/complete 核验实际输入。它不授予开发或外部写入权限，普通 development 用途及业务动作仍要求有效归属。首次预检接管的既有输入路径保持兼容。

旧状态不在线迁移或猜测归属；退出当前任务后，明确 station purge 注销受管状态，再按新版本生成。未知残留阻止清理；需保留材料先导出核验。见[更新与回退](update-and-rollback.md)。

## 任务类型与质量配置

任务类型可在 Project 的 `admission.json` 中声明 `quality_profile`，值为当前项目目录内的 JSON 文件名，例如 `quality-feature.json`。未声明时沿用 `quality.json`，保留现有缺陷规则及摘要算法。显式声明的文件缺失、配置无效或未启用当前任务类型时，相关质量检查拒绝推进，不回退到缺陷规则。质量配置选择统一用于授权、阶段、证据、PR Ready 及同步告警。

专用配置复用现有质量合同，通过 `task_classes` 声明适用类型，通过 `intake_fact_keys` 和 `plan_fact_keys` 声明参与确认的事实。实施前必须包含人工决定的 `q1-intake` 与 `selection_checkpoint`。未使用既有 `structured_fix_plan` 检查时，必须以 `plan_contract` 声明方案对象的 `fact_key` 和非空 `required_fields` 列表；该事实同时列入 `plan_fact_keys` 并登记为准入配置中的已知事实。`task.py record --key <方案事实> --input <JSON文件>` 可以记录此对象。这里只检查必要内容存在和确认有效性，方案合理性及测试预期仍由 Agent 与研发核对。

任务专用方案摘要绑定任务类型和配置指定的方案事实；授权签发、续签及推进使用同一选择。已确认的方案、验收或规则实质变化后，重新核对相关确认；未参与确认的展示备注不影响方案。没有启用质量检查的任务不能签发方案授权，不能通过空配置代替检查。增加配置支持不等于功能任务已完成 Jira 或真实测试接入。

本次能力扩展不增加本地状态字段、路径或事件格式，`station_state_epoch` 保持 1。未启用专用配置的旧缺陷任务继续使用原规则及相同摘要；旧事件按记录的规则重放。给已有任务切换质量配置属于规则变化，旧确认不会自动迁移为新规则下的确认。专用配置须部署在支持此能力的产品版本；回退旧产品前结束或停用这些任务，不能将新能力下的任务当作已验证的旧版续办路径。

## 流程与检查点

TapData 功能开发使用 `quality-feature.json` 与 `implementation_plan`，Q2 绑定目标、实现变化、验收场景、风险、回滚及范围；不要求缺陷根因。CI 用例在功能任务内维护，不要求独立 Jira Test；实际关联的 Test 仍按当前用例版本与方式核对。Q4 必须有当前代码的验收证据，不能因为无独立测试任务而省略验证。下图中的修复方案和修复步骤，对功能分别对应实施方案与功能实现。

功能 Jira 协作遵循“先读事实、处理过程中补充、按阶段回填、流转后回读”，见[项目任务引导](../../projects/tapdata/skills/tapdata-task/SKILL.md#功能任务的-jira-协作)。Story 与缺陷复用 `jira_status.py prepare/complete`，项目 `status_sync.by_task_class` 分别配置流转和字段采集提示，避免套用缺陷规则。已知未发起转换的预检缺项可补齐后重检；已发起写入的 failed/unknown 先回读，不自动重放。现有状态格式不变，旧记录继续保留。配置支持不等于真实完整交付已验收。

```mermaid
flowchart TD
    A[接管 Jira：读取任务事实] --> Q1[Q1 盘点 Jira 事实、缺失信息]
    Q1 --> B[受控仓库准备与源码分析]
    B --> Q2[Q2 修复方案和验收计划：用户选择用例与方式]
    Q2 --> J2[确认方案及检查点评论回写并回读]
    J2 --> AUTH[核对任务级实施授权]
    AUTH --> DEV[实施修复及选定的首轮验证]
    DEV --> Q3[Q3 自动记录首轮事实]
    Q3 --> PR[有意义变更：Draft PR]
    PR --> CASES[用户与 Agent 创建/复用 Jira Test 并建立关联]
    PR --> Q4[Q4 验收关联用例：补充验证或用户处置风险]
    Q4 --> J4[验收处置评论回写并回读]
    J4 --> Q5[Q5 核对审查、CI、目标提交及合入事实]
    Q5 --> Q6[Q6 交付证据核对：未完成项明确说明]
    Q6 --> J[评论草稿 → 用户确认 → 写入意图 → 外部发送 → 回读]
    Q2 -.有缺口.-> D[补测或返工 / 调整方案 / 不适用 / 延期 / 接受风险]
    Q3 -.有缺口.-> D
    Q4 -.有缺口.-> D
    D --> R[记录事实、理由、决定者、责任人及后续动作]
```

| 检查点 | 核对内容 | 当前阶段强制点 |
|---|---|---|
| Q1 接管与盘点 | Jira 任务事实和缺失信息；接管不要求预先存在 Test | Q1、Q2 的用户处置在进入 `implementation` 前检查；缺普通信息可先分析，仓库基线与权限仍须可靠 |
| Q2 方案与验收 | 已验证事实、根因假设、缺失输入、修复范围、验收场景、每项预期和方式，以及 Test 复用/创建关联意图 | 只有无关键缺口且用户确认后才可签发并进入 `implementation`；Test 的定义和编写由用户与 Agent 处理 |
| Q3 首轮验证与 Draft PR | Q2 已选的全部修复后检查项在最终完整 SHA 上的首轮结果、可审阅变更和风险 | 自动事实检查点，不再重复要求用户接受首轮验证；任一结果不符合预期、证据不完整时停止相应验收；评论回读不明仅记警告 |
| Q4 关联用例验收 | 编码后 Jira「已链接工作项」中的 Test、Test Type、用例版本、当前代码、执行证据和用户逐项确认 | 进入 `ci_validation` 前；Manual/Unit 按执行证据验收，TapTest 按状态判定后可尝试 Tests Passed |
| Q5 审查及 CI | PR 仓库与 Head、检查结果、目标用例是否运行、审查或合入的回读事实 | Q5、Q6 在本地 `completed` 前 |
| Q6 交付证据 | 已完成和待完成事项、风险责任、Jira/发布事实及后续接力 | 本地完成仅代表本轮执行结束，不能据此声称 Jira Done 或已发布 |

首个有意义提交并完成第一轮针对性验证后建议创建 Draft PR。若验证受阻，披露现状并按 TapData 标准中首个有意义提交／一个工作日要求处理；不等待全量验证全绿。正式提审与 Jira `PR Submitted` 仍遵循 `Tests Passed` 等外部条件。

## 非阻断修复策略

规范化类型为 `defect_fix` 的任务在 Q1 只读显示当前修复策略，健康默认配置为“最小充分修复（默认，可在 Q2 前调整）”。默认路径不要求用户选择、确认、执行命令或填写 Jira 字段。Q2 前先读取 `task.py checklist --json` 或 `task.py next` 返回的 `repair_strategy`，用其中 `planning_guidance` 生成方案，并在现有 Q2 确认内容中说明策略如何影响修改范围；策略定义以 `policies/defect-repair-strategies.json` 为通用事实源，项目只可通过 `projects/<project>/planning.json` 覆盖默认选择。

修复策略只是 advisory 调优：配置缺失或损坏、任务覆盖失效、Agent 未记录应用情况或方案偏离都只形成 warning，不进入 `quality.py` problems、`task.py advance` blockers、Gate 或 Authorization 必填绑定。公司目录无法读取时停用本次调优并继续原缺陷流程，不在代码中复制另一份策略正文。功能、技术及未知类型任务不解析、不展示也不保存修复策略。

用户可在 Q2 确认前使用 `task.py repair-strategy list/show/set/clear` 查看或调整当前 run；`set/clear` 必须绑定 `--expected-run-id`。Q2 已确认后不能只改偏好而保留旧方案，需要让新策略作用于当前任务时，更新 `fix_plan` 并沿用现有重新规划、Q2 确认和授权流程。此时重新确认由实际方案变化触发，不是策略门禁。

以上是现有 `task.py advance` 的强制检查点。Q2 的 `fix_plan` 必须以 `structured-v1` JSON 记录：每个问题现象及来源、可回查证据、可证伪假设、未取得的关键输入、修改范围、风险、回滚以及每个验收项的 Test 关联意图。缺输入时只输出一次性材料清单，不得签发授权或将假设称为根因。`case_status=existing` 表示复用已回读的 Test，必须保留 Jira 来源；`case_status=proposed` 表示确认创建并关联的意图，必须提供步骤、预期、方式和责任人。Q4 才回读真实关联、版本和执行结果；计划创建的 Test 在创建后补入真实 key/version 不会推翻 Q2 的创建意图。Q3 只在全部已确认的修复后检查项满足证据合同（TapTest 按状态，其它方式按当前完整 SHA 的预期结果）时使用 `auto_checkpoint` 记录事实并回写 Jira。它不等同于用户验收，也不能在失败、跳过、未知、计划变化时推进。原生工具由平台权限处理；Workflow 只保证不满足条件不能推进。advance 需要 expected-run-id 和 expected-stage；Jira prepare/complete 需要 expected-run-id，均从当前 task.py status 固定。不要跳过 Workflow，也不要因本地处置而绕过服务端 Validator 或保护分支。

## 非阻断 Jira 状态同步

项目配置按消费者分工：`profile.json` 的 `jira.status_sync` 由 `jira_status.py` 消费，约束可准备的同步节点；`jira.transitions_config` 引用的字段与人工接力规则由 `jira_collect.py` 消费。`workflows_by_issue_type` 仅供 `project_rules.py workflow` 按事务类型查询，返回的 `stage` 是只读参考，不驱动本地阶段。Jira 回读为 Done、完成或 Tests Passed 均不等于本地任务完成；本地阶段仍由 Workflow 检查点及成果验收推进。未配置自动执行的原生转换只形成交接决策包，不生成自动写入意图。

初始化后先用 `task.py snapshot --issue-key <issue> --expected-run-id <run> --input <snapshot.json> --dir <station>` 保存已读的 issue/source_ref。该入口同 run 幂等，独立于水印、Jira 权限和产品版本查询；后续本地普通事实由 record 维护，在相关检查点确认。

接管标记按[四项接管标记](#四项接管标记)处理；字段回读成功后才发送摘要。失败或未知结果不阻止无依赖的 task_intake，本地初始事实不随恢复覆盖。

缺陷进入 `task_intake` 后，Agent 立即读取当前 Jira issue、当前用户和可用 transitions，以 `takeover` 节点执行一次 `jira_status.py prepare`。当前状态已是 `In Progress` 时直接记录；当前状态为 `Analyzed`、Assignee 为当前用户且 Jira 返回配置的 transition 时，工具生成精确 transition 意图，Agent 当场调用原生 Jira 工具一次并用 `complete` 导入回读。状态不匹配、必填字段缺失、权限或外部调用失败只记录和提示，不回退本地阶段、不重试。

Q4 有效确认并进入 `ci_validation` 后，以 `tests_passed` 节点执行相同步骤。接管阶段不要求创建 Test；编码完成后先核对下述充分 IT 验收路径；不满足该路径时由用户与 Agent 根据已确认的验收方案创建或复用 Test，并通过「已链接工作项」关联缺陷。只有当前状态为 `In Progress`、Q4 总体处置为 `accept`、Manual/Unit 有当前完整提交 SHA 的 PASS 证据及逐项 `accept`，TapTest 满足项目状态条件、并且 Jira 返回目标 transition 时才生成意图。`Pull Request Submitted` 不自动执行。

输入由 Agent 从 Jira 实时读取，至少包含任务、字段、当前用户、可用 transitions 和可回查来源：

```json
{
  "source_ref": "可回查的 Jira 读取来源",
  "current_user": {"accountId": "当前 Jira 用户 accountId"},
  "issue": {"key": "TAP-123", "fields": {"status": {"id": "状态 ID", "name": "Analyzed"}, "assignee": {"accountId": "当前 Jira 用户 accountId"}, "issuelinks": []}},
  "linked_test_details": [
    {"key": "TAP-TEST-1", "test_type": "Manual", "case_version": "定义版本或定义内容摘要", "source_ref": "该 Test Details 的可回查 Jira 来源"}
  ],
  "transitions": [{"id": "421", "name": "Start Investigation", "to": {"id": "目标状态 ID", "name": "In Progress"}, "fields": {}}]
}
```

项目可在 `jira.status_sync.allow_accepted_it_without_test` 显式启用充分 IT 验收路径（默认关闭，TapData 启用）。仅原生回读确认无关联 Test，且全部计划场景框架支持、无需手动替代、当前完整 SHA 的本地和 CI 材料有效、逐场景及逐用例全部 PASS（非零用例，无失败/错误/跳过）、同仓同 scope 的 Unit 或 integration 检查项及 Q4 有效接受时，不要求额外创建 Test。复用现有计划、执行和用户决定，不新增豁免登记。已有 Test、未知或损坏链接仍完整核验；不适用、风险接受、缺测和失效材料不能替代充分 IT。该条件只作用于当前准入，不改质量规则快照或历史事件，原 run 的有效确认继续复用；PR Checks、Jira 转换表单及服务端 Validator 仍独立核验。

正式工位与外部成果清单使用同一充分 IT 判定。修复前复现仍按其原验收预期审核，充分 IT 采用修复后检查项覆盖当前候选。TapData 的 `Tests Passed` 另按项目配置反映 Jira 服务端 Test 关联要求。Story 需要关联 Test，带 `T3` 标签的缺陷需要关联 Test 或具备已批准且符合条件的例外。需手动验收的场景继续核对 Manual Test、实际执行和研发确认。字段补录仍可独立处理，Jira 流转成功以原生回读为准。

`linked_test_details` 在存在关联 Test 的 Tests Passed 或 PR Ready 核对时必需：它是 Agent 从 Jira/Xray Test Details 读取的事实，不由 AgenticOps 推断或写入。无法读取时，工具会要求用户提供关联 Test key、Test Type、用例版本引用和 Jira 来源。`Manual`、`TapTest`、`Unit` 是当前受管类型；`TapCE` 显式忽略但不算通过。若只有 TapCE、类型不支持、关联缺失或 Jira Validator 仍要求 TapCE，用户调整 Jira 或验收方案后重新读取并重做预检；不得盲目重放已经发起的 Jira 状态转换。

```sh
python3 "$agenticops_root/workflow/jira_status.py" prepare --expected-run-id "$task_run" \
  --issue-key "$task_key" --trigger takeover --operation-id <op-id> --input "$jira_snapshot" --dir "$project_station"

python3 "$agenticops_root/workflow/jira_status.py" complete --expected-run-id "$task_run" \
  --issue-key "$task_key" --trigger takeover --operation-id <op-id> --outcome failed \
  --input "$jira_readback" --message "Jira 原始错误摘要" --dir "$project_station"
```

`prepare.outcome=ready` 时只使用返回的 `transition_id` 调用一次原生 Jira transition；这是 Agent 协作约定，Workflow 不拦截原生调用。调用超时或结果不明时先回读；已到目标状态由 `complete` 记为成功，否则按 `unknown` 记录，不盲目重放。同一 run 的同一节点再次 prepare 只返回原记录。

转换 metadata 标记的必填字段为空时，`prepare` 不尝试写入，按 Project `field_mappings` 输出字段名、采集时机、本地来源是否已具备、可否自动填写和处理方式。根因、Module、Tester、测试设计结论、Xray 和测试例外等专业事实不能由 Agent 猜测；可从本地已确认方案和证据形成填写依据，但必须由责任人确认后在 Jira/Xray 补齐并回读。当前节点不重新尝试，最终在 PR Ready 输出人工待办。

| Jira 目标状态 | Jira 属性或关系 | 本地任务映射 | 处理时机与边界 |
|---|---|---|---|
| `In Progress` | Assignee / Engineering DRI | 无可替代的本地事实 | 接管前核对当前 Jira 用户与 Assignee；不一致不改派，跳过转换 |
| `Tests Passed` | Issue Classification、Root Cause Category | `facts.fix_plan` 仅提供已确认根因依据 | Q2 形成；Jira 枚举值由责任人选择，不从文本猜测 |
| `Tests Passed` | Module | 任务 `repositories` 与问题归属证据 | 目标仓库确认时形成；映射不唯一时人工选择最终一级 Module |
| `Tests Passed` | Issue Analysis | `facts.fix_plan`、已确认方案和依据 | Q2 将实施方案写入字段；评论只引用阶段结论，不作为方案全文来源 |
| `Tests Passed` | Fix Details | 实际代码变更、提交及 Q4 验证 | 实现与验收后写入修复总结、结果、边界和限制；计划不能冒充完成事实 |
| `Tests Passed` | Tester、Test can be automated | Q2 验收方案及实际责任人 | 由责任人确认；手工用例可选 `No`，但不等于免测 |
| `Tests Passed` | Fix Version | `facts.issue_version_plan` 只提供版本与修复线依据 | Tests Passed 前选择实际交付版本；不得把分支名或影响版本猜成 Jira 选项 ID |
| `Tests Passed` | Xray Test 关联 | Q1-Q4 检查项和 Jira「已链接工作项」中的 Test 任务 | 正常路径至少关联一项正式 Test 任务；每项均需以 PASS 执行证据获得用户 `accept` 确认，本地检查项不能替代 Jira 关联 |
| `Tests Passed` | Test Coverage Decision / Exception Details | 无默认本地自动值 | 仅在合规 T3 低风险例外获批后人工填写；否则不能借例外绕过测试 |

转换面板实时返回的 required fields 是本次尝试的最终事实源；上表用于提前采集和解释，不覆盖 Jira Workflow。若本地来源已具备，Agent 引导责任人据此回填；若来源缺失、值需专业判断、选项 ID 无法可靠解析或写后回读不一致，就跳过本节点转换，保留具体字段和 Jira 原始错误的脱敏摘要，在 PR Ready 一次列全人工事项。

## PR Ready 核对

TapData 逐线修复的缺陷在 PR Ready 前核对飞书客户在用版本覆盖记录、实时 Jira `fields.versions` 和本轮影响版本回执。缺项或存在未回读的版本操作时，预检返回 `affected_versions_todo`。按[项目回写步骤](../../projects/tapdata/runbooks/build-test-and-local-run.md#jira-回写与换线)补齐后，以新快照复查。

PR Ready 的定义以[术语表](../glossary.md)为准：所有目标 PR 已原生推进到 GitHub Ready for review，并回读确认。`pr_ready.py` 不执行外部写入，`preflight_ready=true` 仅表示提审前置条件满足；`ready=true` 还要求每个 PR 的身份、当前完整 Head、OPEN 和 isDraft=false 均已回读确认。`submission_status` 返回 blocked/pending/confirmed，`remaining` 只列未完成项。未发起或未回读时不能报告“已发起审查”或“等待审查”。GitHub Ready 不保证已存在审查人，回读后按已授权安排核对并补齐，不提前要求所有仓人工指定。

原生工具使用现有任务授权执行 ready，结果未知先回读同一 PR；确认已退出 Draft 的仓库不重复写入，其余仓逐个处理。回读证据使用 `task.py interaction-path --name pr-ready-input.json` 在当前 run 分配的文件，根字段为 schema_version=1、issue_key、run_id、checks_exceptions、pull_requests。`pull_requests` 每项提供 repository、number、url、headRefOid、state、isDraft、source_ref、observed_at（带时区）。工具只验证提供的证据，不认证来源或保证之后外部状态不变；Agent 在执行前及最终报告前取得实时原生回读。保留历史原始回读，在该输入文件更新当前观察；不新增状态账本。退出码 0 表示已回读 Ready，3 表示未完成（看 preflight_ready 区分阻塞与待执行），4 表示输入错误。

先核对当前 workflow/run/Head 与触发条件，区分预期未运行、真实缺口、失败或未知。预期 SKIPPED 不是失败，也不自动改成 success；复用覆盖同一 Head 与实际检查集合的已有精确例外，仅在缺口变化或没有有效决定时补充决策，不重推或重跑已核验 CI。

用户明确接受本次具体 Checks 缺口并要求提审时，将决定放入 `checks_exceptions`：repository、pr、完整 head、checks_digest、decision=accept_checks_and_submit、reason 和原有 proof（决定者、真实决定来源、带时区时间）。checks_digest 使用 `pr_ready.checks_digest` 对当前 CI history 最新项的 head/verdict/checks/failing 生成；每次重新观察后核对实际集合，时间戳变化不单独使同一决定失效。仅接纳 none/start_timeout、skipped、failure；pending/finish_timeout、未知事实及缺少当前 Head 的观察不支持例外。未取得真实来源、权限不足或外部写结果不明时停止受影响操作。原始 Checks 不改成 success，例外不豁免关联用例、必要质量验证、服务端保护或合并授权。Head 或实际缺口变化需要新决定；已有精确决定覆盖提审时不重复询问。

TapData 功能任务按实际变更仓库核验 PR 和 CI：完整基线 SHA 与实时洁净源码版本完全相同时，该仓库不要求空 PR 或对应 CI；本地验证、审查、来源同步和既有失败处置仍保留。缺少基线、源码未知、未提交修改或新提交均恢复完整交付要求。所有仓库都无变更不能完成普通功能交付；仅已配置允许无源码修改方案的通用事项可以不需要 PR。

正式提审前，先为每个需要交付的任务仓库记录 PR，并使用 `ci.py watch` 取得当前 PR Head 的最新 Checks。Agent 同时从 Jira 读取当前任务 `fields.issuelinks` 与每个关联 Test 的 Test Details：只接受 Project 配置的关系（TapData 缺陷侧为 `tests`）指向、且任务类型为 `Test` 的关联项，输入 `pr_ready.py`：

```json
{
  "source_ref": "可回查的 Jira 读取来源",
  "issue": {
    "key": "TAP-123",
    "fields": {
      "issuelinks": [
        {
          "type": {"outward": "tests"},
          "outwardIssue": {
            "key": "TAP-TEST-1",
            "fields": {"issuetype": {"name": "Test"}}
          }
        }
      ]
    }
  },
  "linked_test_details": [
    {"key": "TAP-TEST-1", "test_type": "Manual", "case_version": "定义版本或定义内容摘要", "source_ref": "该 Test Details 的可回查 Jira 来源"}
  ]
}
```

```sh
python3 "$agenticops_root/workflow/pr_ready.py" \
  --issue-key "$task_key" --jira-input "$jira_test_tasks" --dir "$project_station"
```

工具按当前 Project 核对 Test 要求：显式不要求独立 Test 的流程，或满足[充分 IT 验收路径](#非阻断-jira-状态同步)的无关联 Test 场景，不强制补建；已有 Test、缺失或损坏的链接事实仍完整核验。其它要求独立 Test 的流程须从 Jira「已链接工作项」取得非空受管 Test。对实际关联的每个 Test，Test Type 与用例版本须可回读，Manual/Unit 在 Q4 到期范围内以同一 `case_ref`、当前 Jira 用例版本和对应方式核验检查项，并由用户基于当前 SHA 的 PASS 证据逐项 `accept`（可复用已在 Q3 登记的修复后检查项，不要求重复新增 Q4 项）；TapTest 使用下述 Jira 状态判定；每个任务仓库都记录 PR，最新 Checks 为 `success` 或存在上述有效具体提审例外，且 Head 等于当前任务代码；Q1-Q4 及其检查项均有效，Jira 评论同步仅列警告。Jira Test 工作项本身不要求为 Done。适用流程要求关联却没有符合关系和类型的 Test、实际关联项未逐项确认、Head 漂移、`defer/accept_risk/rework` 都会列为待办；Checks 缺失、跳过或失败按具体例外核对，未知或等待不能据此放行。`Test Coverage Decision / Exception Details` 只能记录合规例外，不能替代 Test 关联。Jira 状态同步失败单独列入 `jira_status_todos`，不改变三类验收事实；Engineering DRI 处理待办后重新核对，并手工执行 `Pull Request Submitted`。

## 影响版本与优先修复线

任务开始保留一次 Jira 初始快照；本次采用的版本由用户确认并记录在本地，后续读取不覆盖它。版本名称不映射 Git 分支。先核验 develop，存在同一缺陷时优先在 develop 修复；否则独立确认一条真实实施分支。每轮核验优先分析分支与实际选择分支。TapData 缺陷的开 PR 前回写及逐线接续，见[Jira 回写与换线](../../projects/tapdata/runbooks/build-test-and-local-run.md#jira-回写与换线)。

用 `task.py issue-versions --issue-key <issue> --expected-run-id <run> --input <json> --dir <station>` 导入；source_ref、完整 SHA 和确认来源必须来自实际记录：

```json
{
  "issue": {"key": "TAP-123", "fields": {"versions": [{"id": "1001", "name": "v4.22"}]}},
  "source_ref": "Jira 初始读取来源",
  "develop": {"status": "present", "revision": "完整 SHA", "source_ref": "源码或复现证据"},
  "effective": {
    "versions": [{"name": "4.22.0"}],
    "execution_branch": "develop",
    "release_follow_up": "其它影响版本的合并与验证待确认",
    "proof": {"actor": "实际确认人", "source": "user_message", "reference": "真实用户回复", "at": "2026-09-07T10:00:00+08:00"}
  }
}
```

effective.versions 无需 Jira ID。省略时采用初始版本，但仍需用户确认实施分支及来源。相同 run 的再次导入保留初始 observed，可在设计阶段修正版本；已准备的分支和 base_sha 必须保持一致。实际修复线改变仍需归档清理后重接并重新确认。版本差异进入同步警告，下一次 Jira 评论说明；不能把本地修正声称为 Jira 字段已更新。

用输出的 `primary_branch` 进行产品分支对齐，模块按其对齐结果准备，不把主仓分支名套给所有模块。TapData 的 `--tapdata-root` 指包含模块仓库的产品目录；`hazelcast` 固定参与并使用 `release-v5.5.0`。版本核验不改变 source 或当前分支。

## 检查项、执行及决定

一个检查点可以有多个检查项；一个检查项只能对应一个用例和一种验证方式。需要两种方式时建两个检查项。同一用例可用于修复前、后两个检查项，各自写明预期，保留独立证据。

- `plan`：稳定检查项 ID、检查点、`before_fix/after_fix`、用例引用及版本、`existing/proposed`、单一方式、仓库、目标代码版本、范围、预期及 `expected_result`。
- `executions`：可有多次执行；每次保留唯一编号、用例与代码版本、环境、来源、报告引用、观察时间 `observed_at`、观察内容和原始结果。重试用新编号，不覆盖历史。
- `selection`：用户选择了该用例和方式的来源记录。先展示用例、预期、时机、成本与可行性，再记录用户选择；摘要哈希不是用户审批对象。
- `decision`：用户针对当前证据的处置、理由和确认来源。通过需明确选择当前用例及代码最后一条适用执行；计划变更及新证据使相关旧确认失效。
- `auto_checkpoint`：仅供 Project 标记为自动的检查点使用；它不接受伪造的用户确认，要求全部已选修复后项满足各自证据合同，TapTest 按 Jira 状态，其它方式按当前完整提交 SHA 的原始结果。TapData 的 Q3 据此记录首轮事实；Q4 中 Manual/Unit 仍需用户最终验收，全部修复后项均为合格 TapTest 时自动汇总状态接纳。

Q2 前通过 `task.py record --key fix_plan --value "根因、范围、修复方式、风险及回滚"` 保存实际方案，使确认和 Jira 回写包含修复内容而不只是测试清单。手工用例必须提供可操作 `steps`。修复后计划可先填 `target_revision: pending`，执行前用 `item` 更新为精确代码；只更新该字段不使已选用例失效，但会使该项旧执行处置失效。步骤、用例、方式、预期或范围实质变化仍需重新选择。

手工执行导入不接受分支名、短 SHA 或工作区占位符，必须绑定完整提交 SHA。首轮本地 Maven 自动验证允许 `git_revision` 的精确工作区指纹，以支持提交前测试；Q4 起的通过处置必须绑定完整提交。提交后须重新核对/执行，不能仅把旧报告版本字段改成新 SHA。实际测试在旧 SHA 时保留原证据并明确缺口，不能冒充当前提交已验证。

撤回可选仓后，受影响检查项采用新范围的实际执行证据时，须同时提供原报告或执行记录中的实际完成时间 `executed_at` 和本次取证时间 `observed_at`，两者均须带时区。实际完成时间须晚于修订生效时间，且不晚于取证时间。取证时间须不晚于工位接收时间。重读旧报告时保留原执行时间，这类记录可留作历史。按 Jira 状态接纳的 TapTest 继续使用 Jira 回读时间，须在相应范围修订后重新回读。

修复前不能执行时可以保留 `NOT_RUN`，解释原因并由用户延期、调整计划或接受风险。修复后项在 Q2 是 `not_due`，不能误报为缺失或失败。修改时机通过 `item` 更新并写理由，原计划保留在事件日志，新计划需要重新选择。

`PASS / FAIL / SKIPPED / NOT_RUN / UNKNOWN` 是原始执行结果。修复前复现可预期 `FAIL`，但必须是已确认符合目标故障的断言失败；环境失败不能算复现成功。用户认可复现不会把原始 `FAIL` 改名为 `PASS`。

| 处置 | 必需内容与效果 |
|---|---|
| `accept` | 理由、确认来源、`evidence_id`；实际结果满足预期，不能选过时、跳过或未知执行冒充通过 |
| `rework` | 理由、责任人、后续动作；当前检查点保持未解决 |
| `not_applicable` | 理由及确认来源；明确不适用，保留已有结果 |
| `defer` | 理由、责任人、后续动作及晚于确认时间的带时区期限；到期再推进时须重新处置 |
| `accept_risk` | 理由、责任人、后续动作及确认来源；允许带风险继续，保留失败／未执行事实 |

每个已到期项都要有处置，不能用一句“全部同意”隐去未解决项。检查点也要确认整体事实与缺口。没有任何用例时，Q2 之后不能声明验收通过，需要明确不适用或风险决定。用户最终决定验证方式，但无权通过本地质量记录绕过独立权限、合并、发布或 Jira Validator。

## 与测试结果联动

TapData 代码变更以 CI 集成测试为主要验证路径，按适用 Wiki 规范和任务源码完成用例判断、编写及验证。Jira「已链接工作项」中的 Test 检查继续保留，CI 通过不能替代关联用例验收。用例需要开发时由用户决定是否在当前会话处理；外部处理保留责任、所需结果和未完成事实，不放宽 Q4、Tests Passed 或 PR Ready 条件。处理选择复用既有方案确认及授权，不新增状态字段或确认环节。

| 验证方式 | 执行来源 | 关联方式 |
|---|---|---|
| `taptest` | `taptest` | 保留关联 Test 和 Jira 状态核验；用例是否在当前会话开发由用户决定，仅选择当前会话开发或执行时读取 TapTest 指引并按 Wiki 规范处理。本地执行证据关联具体 Xray Test Execution、报告、版本与单用例结果，不替代项目 Jira 状态接纳 |
| `unit` | `local_maven`、`local_node` 或 `ci` | 对应 Jira Test Type `Unit`；已有覆盖则复用，新覆盖在所属产品模块工程实现。核对具体用例、报告、产品提交和测试版本。`local_node` 记录实际 `node --test` 命令、Node 版本，并绑定完整提交 SHA；CI 记录 run/attempt |
| `manual` | `manual` | 用户选定的真实手工用例、执行人、环境、步骤预期及观察结果，关联可回查附件／评论 |
| `other` | `external` | 用户批准的其它方式；用例中明确方法细节，并导入其执行证据 |

AO 不新增测试执行器或测试平台客户端。Agent 用现有工具读取结果，或记录用户提供的证据，再通过 `execute` 导入。导入是对来源的记录，不能独立认证外部结果；验收时必须展示来源并请用户确认。报告不能映射到具体用例时保留 `UNKNOWN`。

本地 Maven 与 CI 是同一集成测试方式的不同执行来源。`ci.py watch` 只观察 PR 返回的检查，绿色不证明目标集成用例运行；必须核对路径过滤、矩阵、跳过条件及测试报告。未知、空检查、跳过均不会被当作成功。CI 记录按任务、run、仓库和 PR 隔离，旧版无身份记录不作为当前证据。

`ci.py watch` 的启动/完成预算仅限制一轮观察：默认 300/600 秒耗尽返回 exit 5 和 outcome=pending，保留 issue/run、仓库、PR、完整 Head、原检查结果与 resume 参数；状态文件继续保留兼容的 start_timeout/finish_timeout，不记为成功或失败。Agent 沿同一运行用平台等待或原 watch 继续查询，不因观察时限到达结束任务、重新触发 CI 或要求研发确认等待。Head 改变后核对新候选及检查运行，旧报告不能冒充新结果；无变化的轮询不重复打印完整进度。无 Checks 时有限核查触发配置、路径过滤和真实运行，不能无限重查同一缺口；缺少适用 CI、权限、明确跳过/未知结果或需接受风险时集中交接具体问题。exit 3 继续表示需要处置的未知/跳过事实；它与仍运行的 pending 分开。

公司 wiki 索引在项目 `quality.json`；目标分支的代码、POM 和 CI 是实现事实源。Failsafe 项目在核对配置后可使用 Project Runbook 指定的 Maven 命令运行 `test-compile failsafe:integration-test failsafe:verify -DskipITs=false`，指定用例用 `-Dit.test=Class#method`；Runbook 指定任务本地仓库时不得退回裸 `mvn` 或共享缓存。`mvn test` 或仅编译成功不能证明该集成用例已执行，先核对实际模块及报告。

## 操作接口

首先使用 `task.py` 建立任务、登记仓库，再读取质量快照：

```sh
python3 "$agenticops_root/workflow/quality.py" status \
  --dir "$project_station" --issue-key "$task_key"
```

`status` 返回当前 `run_id/revision`、项目方式、缺失事实、各项计划及证据、检查点的 `due/not_due/problems`、具体 `handoff`、评论是否 `published` 和确认所需 digest。`task.py next --issue-key <issue> --dir <station>` 汇总下一阶段门禁、检查点和待回读评论，只读且不授予权限。每次写入从最新快照取得版本，避免覆盖别人的决定：

```sh
python3 "$agenticops_root/workflow/quality.py" apply \
  --dir "$project_station" --issue-key "$task_key" \
  --expected-run-id "$run_id" --expected-revision "$revision" \
  --input "$quality_input"
```

`quality_input` 是普通 JSON 文件，格式为 `{"action":"操作名","payload":{...}}`。完整字段、枚举和必需内容见契约；不接受未声明字段。以下是单项用户选择，`proof` 必须来自真实用户回复，不能由 Agent 编造：

```json
{
  "action": "select",
  "payload": {
    "item_id": "regression-1",
    "digest": "status 返回的该项 plan_digest",
    "proof": {
      "actor": "实际决定者",
      "source": "user_message",
      "reference": "可回查的用户回复引用",
      "at": "2026-09-03T10:00:00+08:00"
    }
  }
}
```

| action | payload 主要字段 |
|---|---|
| `item` | `plan`、变更 `reason`；更新同 ID 需重新核对受影响确认 |
| `select` | `item_id`、`plan_digest` 对应的 `digest`、`proof` |
| `execute` | `item_id`、`execution`；导入一次实际执行或未执行说明 |
| `decide` | `item_id`、当前项 `digest`、`decision` |
| `checkpoint` | `checkpoint`、当前检查点 `digest`、`decision` |
| `auto_checkpoint` | 自动检查点、当前 `automatic_digest`、事实理由；不携带用户 proof |
| `draft` | `id`、准确 `body`；检查点回写还需 `checkpoint`，正文必须是该点的 `publication_body` |
| `confirm` | 草稿 `id/digest/proof`；确认完整正文及目标 Jira |
| `prepare_write` | 草稿 `id/digest`；成功保存后返回 `operation_id` 与 `intent` |
| `receipt` | `id/operation_id/result`；`created` 必须有 `comment_id`；已知未写入记 `deferred` 并给 `reason`，不明结果记 `unknown` |
| `readback` | `id/operation_id/site/issue_key/comment_id/body/source_ref`；匹配后才为 `verified` |

`proof.source` 支持 `user_message/jira_comment/review`，必须包含决定者、来源引用和带时区时间。该记录提供审计出处，不提供用户身份认证或密码学签名。平台和服务器权限负责外部操作，Workflow 在检查点核验记录。

## 回写和恢复

### 交付文案内容

Fix Details 面向任务交付，PR 面向单仓审查。Agent 使用同一批已核验的源码、diff/提交、方案和验证材料，写清实际改了什么、改变了什么行为、依据和验证是什么、哪些未完成或受限。技术解释必须有代码依据，不能把计划改成过去时，或从提交标题和 PASS 推导根因已修复。有实质方案偏离时说明，风险与回滚按实际适用范围记录，不以“无风险”代替分析。项目 Skill/Runbook 和仓库模板负责项目差异，引用本合同，不复制公共规则或新增内容状态。

`fix_details` 建议提供验收处置及逐仓证据素材，不是完整发布正文。Agent 核对当前 diff 后补充实际变更、作用及限制，形成完整 `proposals`，沿现有字段采集、确认、原生写入和回读发布。没有字段映射的项目不生成该建议；未明确适用验收节点时只提示待核验，不猜测 Q4 或通过结论。建议不新增阶段门禁，材料缺失只暂停依赖它的结论或发布。

验收处置沿项目已有检查点判定：有效确认不等于接受验收，返工、延期、接受风险、不适用和事实记录均按原处置表达；关联 Test 状态接纳不冒充本地执行 PASS。已有相关 CI/审查材料在建议中独立展示，不能改写此前的验收结论。过期或未确认的执行仍保留原版本和结果，不作为当前通过依据；未到期的未来材料不因展示范围扩大而成为新缺项。阶段评论继续使用原阶段摘要。

字段 `confirmed` 只证明现有完整值、选项、配置依赖及责任人的确认有效，不保证代码或证据仍新鲜。发布前 Agent 回读远端原文，复核当前代码、检查点及材料，与拟写全文比较；事实或结论变化时修订 `proposals`，按现有摘要确认完整值。仅尚未采用的建议发生展示变化、实际拟写值未变时可复用有效确认；实际值变化不能以“语义相同”绕过确认。保留人工修改；原写入结果未知时先回读原目标和原文，不把新建议替换进旧意图或自动重发。历史字段确认、评论正文和有限回执恢复协议保持不变。

例如同一份变更材料可写成：“在发现逻辑中补齐视图类型识别，使原来被过滤的视图进入元数据结果；未修改增量订阅。版本 X 的用例 Y 验证了发现行为，报告为 Z；权限不足场景因环境缺失未执行，后续按已记录责任补齐。”这只是表达示例，各项内容必须由本任务证据支持。Fix Details 汇总各仓结果，PR 则说明本仓模块及其依赖。

发布前用正文和原始依据核对：读者无需返回方案即可理解变更、效果、证据及限制；每条完成声明可追溯代码，每条验证声明可追溯版本与报告/状态来源。无依据的完成声明、把计划当结果、隐藏未执行项均不满足内容要求；标题齐全、预检成功或回读一致不能代替这项核对。

### Jira 回写内容与字面 HTML 展示

回写按内容职责复用有限模板，不增加状态或独立发布链。接管及源码来源更正使用现有稳定正文；Q1—Q6 的确认记录与评论发布分离；新协作评论按下述简洁合同组织，旧已发送或结果未知的正文不得改写。Issue Analysis 展示问题依据、方案、范围和风险；Fix Details 展示实际变更、验证、限制及方案偏离。测试/CI/审查异常评论采用“现象与影响、版本及证据、归因与处置、剩余事项”，不堆全量日志。Manual Test 的定义与执行记录、兼容跟进、问题反馈分别沿[测试缺口合同](#测试编写缺口与-pr-总结)和[反馈合同](problem-feedback.md)，不复制字段规则。状态、人员、版本、接管标记和关联关系使用字段映射及精确回读，不套正文模板；归档接续载荷保持原协议。

正文适用短标题、段落和列表；真正需要映射或比较时才用小表格。关键风险和未完成项直接可见，不藏在折叠区。必要证据实际可访问；仅本机材料说明保全位置与恢复限制。原操作版本、当前安装版本和本次文案使用版本分别表述，不能把升级后的版本覆盖为故障发生版本。

对已核验为字面文本的新草稿，沿原 draft/confirm，在 `prepare_write` 的 payload 增加 `comment_transport`，填入 `format=literal-html-v1` 与同一连接原生回读的 `author_account_id`。已确认正文、格式版本和作者随原操作保留。仅本次成功准备返回 `native_request`。支持 HTML 的连接器使用其中的 `body`，显式选择 HTML 格式；直接使用 Jira REST v3 时，以 `rest_body` 对象作为请求体。两个表示由同一确认正文生成，使用相同 `site`、`issue_key` 和末尾的 `delivery_marker`；状态查询提供编号和回读线索。连接器参数以其实际工具说明为准。

仅告知已发生事项、且正文不会作为接管、检查点发布或成果接续证据的评论，可在 `draft` 声明 `delivery_only=true`。收到原生写入成功后提交 `receipt`，提供 `result=created`、原 `operation_id`、`comment_id` 和 `source_ref`。状态记为 `delivered`，该通知完成收尾。检查点评论和接管摘要始终需要核验正文；`delivered` 的评论不能关联为检查点发布证据。缺省使用正文核验，已有操作按原意图继续。纯通知的成功响应丢失时，只有原请求带稳定投递编号、且在同一任务中查全相关评论并按原作者与完整编号唯一定位，才可用取得的评论 ID 和查询来源提交原 `receipt result=created`。仅适用于原草稿已声明 `delivery_only` 的情况。

需要正文核验时，若成功响应已返回保存后的完整正文、评论 ID、作者及可核对的站点和任务，且当前节点无需更晚时点的状态，可直接把该响应作为 `readback` 的来源，省去再次查询和单独记录 `created`。如果响应只给 ID、缺字段或仅回显请求，按 ID 补查。响应丢失时在原站点和任务分页回读，按原作者的 `accountId` 和完整编号唯一定位。无匹配或多个匹配时保留未知。MCP 评论列表须选择能返回 `author.accountId` 的视图，Atlassian MCP 使用 `view=full` 和 `responseContentFormat=html`，将原生 `body` 以 `body_representation=literal-html-v1` 提交。直接使用 Jira REST v3 时，以 `body_representation=literal-adf-v1` 提交原始 `body` 对象；`renderedBody` 可能加入任务链接等展示元素，不能用来核验原始文档。两条路径均核对站点、任务、作者、已知评论 ID、正文和结构。找到评论但正文变化时保留原操作待核对，继续无依赖工作。编号用于回读定位，Jira 不提供据此防重的保证。

旧操作若已经通过字面 HTML 辅助发送，沿当时保存的 `jira-html-<operation_id>.txt` 原意图比较。以下 `render` 是旧方式的载荷生成入口，现有在途操作直接使用保存的原文件。

```sh
python3 <product-root>/workflow/jira_literal_html.py render --body-file <原确认正文> > <HTML原意图>
python3 <product-root>/workflow/jira_literal_html.py compare --body-file <原确认正文> --expected-html-file <HTML原意图> --readback <原生回读.json> --site <Jira站点> --issue-key <任务> --comment-id <原评论编号>
```

回读 JSON 保留实际 `site/issue_key/comment_id/body/source_ref` 及可取得的 `author_account_id`，body 为原生 HTML，不能先反转义或自己拼回期望文本。compare 核对目标、来源、保存的 HTML 与原确认正文，并比较 HTML 结构和文本；只接纳本展示合同生成的 h3/p/strong/br，规范化字符实体及无语义 data-local-id，未知节点、属性、链接、媒体、代码块或注释拒绝。成功输出是经核验的 exact-text 材料，沿原 publication_id/operation_id 进入已有 readback；所属接口继续核对原操作、作者和状态，compare 成功不等于 verified 或业务验收。

原已确认纯文本评论的 Markdown 回读若存在本合同未接纳的转义差异，可只读取得同一评论的原生 HTML，再用 `compare-plain --body-file <原确认正文> --readback <原生回读.json> --site <站点> --issue-key <任务> --comment-id <原编号>` 核验。该模式仅接受无格式 p 段落、text 和 br 换行，按原段落及换行逐字核对；文本节点中的 CR/LF 不当作正文换行，必须由 p/br 明确表达。标题、强调、链接及其它格式语义均拒绝，不依靠扁平文本相等忽略它们。不生成或要求补造旧 HTML 发送意图，不调用 render，不修改 literal-markdown-v1；成功输出仍沿原操作进入既有 exact-text 回读。新 HTML 展示模板仍使用上文保存原意图的 compare，不能用此模式代替。正文确有格式、原生表示不可得或文本不一致时保留待核对，不手工改字符串或重发。

有格式语义、链接、表格、提及或媒体的正文使用双方一致的受支持原生表示严格核验，编辑前保留远端人工内容。连接器明确不支持 HTML 且尚未发送时，可在原授权下沿已有字面 Markdown 路径准备。结果未知时沿原操作及其表示回读。旧版 intent/unknown/created 沿原正文、原操作及原编号接续；原已确认纯文本可按上文 compare-plain 核验同一评论的无格式原生表示。旧操作的 HTML 原意图与必要回读属于执行恢复材料，归档或清理前按现有材料保全合同保存可靠副本与定位信息。丢失原意图时暂停受影响的回读，继续其它无依赖工作。

### 字段与阶段同步

实施方案（功能的 implementation_plan、缺陷的 fix_plan）写入 Issue Analysis；实际提交、执行结果、验收决定和剩余限制形成 Fix Details。`jira_status collect` 在对应阶段提供人读字段提议，不自动确认或覆盖 Jira 已有内容；已有内容需合并人工修改，确认完整字段值后原生写入并回读。字段写入失败只留下同步待办，不重复在评论发布全文。Story Test Design Review Result 在 design_review 随方案一次确认实际审批选项，acceptance 复用有效决定；方案、选项或责任人变化后重新核对，不根据 PASS 猜填审批结论。

TapData 评论面向研发、测试和审查人。首次接管、方案确定或实质变化、需协作的阻塞、验证/提审/交付形成新结论时发布；同轮相关信息合并，无变化查询、等待及纯内部检查点推进不发评论。阻塞即时告知。正文按“结论、必要依据、后续动作”组织，通常一至三段或三至五项，约 200 字为参考而非截断限制。保留未执行、跳过、失败、未知及覆盖限制，风险接受不等于 PASS。优先链接 PR、具体提交和可访问报告，不堆内部状态码、运行编号、AO 标识和重复基线；详细方案及修复结论进入专用字段。历史结论变化追加简短更正，不静默改写历史。

`publication_body` 是简短素材。Agent 结合真实事实形成普通 `draft`（不绑定单一 checkpoint），复用有效授权沿 confirm/prepare_write、原生写入及 receipt/readback；同一条正文已核验的评论可覆盖多个有效确认。每个确认沿 quality apply 的 `publication_decision` 保存 `checkpoint`、status 返回的 `publication_snapshot`（输入键为 `snapshot`）、`reason`、`source_ref`，合并已发布评论时另带 `publication_id`。无新增信息省略该 ID，记录具体理由和可核验依据；它表示无需新评论，不冒充 published。确认或证据变化后重新评估；用于正文核验的在途评论必须先核实原操作；仅投递通知的未知结果单独保留同步待办。内部记录继续使用原质量日志，不新增台账。

方案确认后、实施前同步 Issue Analysis；修改形成且首轮验证后同步阶段性 Fix Details，明确待验收，最终验收或 CI 结论变化后更新。字段采集不是同步成功：先读取完整原值，保留人工内容并形成 proposals，复用有效决定 confirm，再执行 `jira_status prepare_fields --checkpoint <节点> --input <文件>`。输入复用 snapshot/proposals，增加稳定 operation_id；返回 native_request 后由 Agent 原生写入，保存原操作并执行 `readback_fields`，输入带原 operation_id 和原生 snapshot。所有入口均带 issue-key、expected-run-id、dir。明确未写入时可向 readback_fields 提交 result=not_written，snapshot.operation_result 须包含原 operation_id、effect=not_written 和 source_ref，并核验原写前值；只有明确拒绝才能解除未知，不能从未查到推断。回读仅验证原全文，不将旧操作成功解释为当前方案已同步；待办按当前材料判断新鲜度。字段缺值、仅 ID 或无法表示完整富文本时先补查，不当空值覆盖。普通文本保持真实原生值；含媒体或格式结构的字段须使用可保留结构的原生表示，不自行扁平化。

由状态转换的缺项接续字段确认时，在 `collect`、`confirm` 和 `prepare_fields` 的输入 JSON 根层传入 `prepare` 返回的 `trigger`，使用同一原生转换表单和对应检查点。独立补齐其他字段时省略 `trigger`。

转换后回读原操作时，从 `prepare` 保留的 `request.inputs` 获取全部字段 ID，和任务状态一起读取。完成转换后原表单可能已不可用，不能从下一张转换表单推断原字段为空。补齐回读仍使用原 operation_id。

字段或评论失败只暂停依赖的同步，继续无依赖研发；创建响应丢失先按原意图、目标、作者、正文及返回 ID 定位，无法唯一定位时保留未知，不重发。新操作和旧记录沿所属入口恢复，不修改旧事件或旧正文。跨工位需要的当前方案、实际成果、源码与证据引用保存在 Jira 字段和既有持久接续材料，不能仅留本机路径；清理前核验可取回性。评论简化不改变 Q1—Q6、状态转换、PR Ready 或成果保全要求。

支持原生 REST 回执的版本中，单任务字段编辑返回 204 后，可沿原编号向 `readback_fields` 提交 `result=succeeded` 和 `receipt`，无需重新查询。回执包含 `site`、`operation_id`、`request_digest`（沿用 prepare 输出）、`method=PUT`、原 `path`、`http_status=204` 及可访问的 `source_ref`。Agent 必须根据原生请求与原响应填入，不能把工具外层成功当作 HTTP 204。仅发送 `transition.id` 的 REST 状态转换可用 `complete --outcome succeeded` 提交同结构回执，方法为 POST，路径为任务的 transitions 入口，摘要来自实际发送的转换载荷。仅发送转换 ID 的 MCP `transitionJiraIssue` 也可用 `complete --outcome succeeded`，提供工具名、原转换摘要及保留原生 `data` 包络的 `response`，核对原转换 ID 与实际到达状态。AgenticOps 准备的状态转换只发送已准备的转换 ID。字段变更沿字段写入入口单独准备和结清。结果未知时，当前状态达到目标且原转换依赖字段均匹配，记为 `satisfied`，表示当前条件满足。字段缺失或不匹配时保留原操作的结果和待补查字段，不以目标状态归因本次写入。MCP `editJiraIssue` 的普通字段更新可以用同样的字段入口，回执提供 `tool=editJiraIssue` 和保留原生 `data` 包络的 `response`。必须实际绑定完整字段请求；带排序等其它副作用的请求沿原入口核验。其它写入表示继续沿对应入口恢复。未知字段回读若确来自 MCP Markdown，可在原快照声明 `body_representation=atlassian-mcp-markdown`，供普通段落的硬换行等价核验使用。

字段回读按当前原生表单 schema 核对：选项/版本使用 ID，人员使用 accountId，级联选项同时核对 child；拟写值明确指定的展示属性仍须一致，回读补充的信息不等于写入内容变化。普通文本可与仅含 paragraph、text、hardBreak 的 ADF 严格核对换行及完整文字。Markdown 单层无序列表可与 bulletList/listItem 回读核对：每项仅一个无标记、无换行的非空段落，保留完整正文、顺序和项数；仅接受 `- `、`* `、`+ ` 列表标记及列表前一个或两个换行的排版差异。嵌套列表、多段列表项、有序列表、标记、链接、媒体、未知节点或属性继续拒绝，不降为纯文本。旧意图沿原编号恢复，不手工裁剪原生回读来制造等值；无法匹配的表示继续保留待核验。

方案确认时一并告知用户将同步确认方案、实际修复及新增协作结论。用户可在同一真实回复确认方案、验收方式、任务授权及合格 Q3 的自动回写/推送/Draft PR；该回复可被引用完成多项选择和评论确认，不要求逐条回复。Q4 的 Manual/Unit 仍须基于当前 SHA 的证据请求最终验收；全部为 TapTest 时按状态自动汇总。若内容、授权范围或风险发生实质变化，再请求缺少的决定；不能由 Agent 自行编造用户同意。每个步骤成功后继续已授权编码、验证、提交/推送、PR、CI 和回写，不把一次工具成功当作最终停点。合并、发布等独立授权边界不变。

确需停下时，必须解释当前检查点要核对什么，并把 `handoff` 转成用户可执行的说明：用例/步骤、预期、执行人、环境、仓库及完整 SHA，要求返回日志/报告与实际结果，列出可选处置和仍可继续的工作。缺少 SHA 的日志先补来源，不猜目标版本；恢复同一 run 时不重复问已有效确认的问题。

`evidence.py` 生成可审阅证据摘要。摘要按当前源码、验收计划和跨仓范围核对验证材料及执行结果。失效材料只说明失效原因，旧执行保留在质量日志。将准备发送的精确正文保存为草稿，展示给用户确认后，先 `prepare_write`，再由原生 Jira 工具发送，按上文导入成功回执或正文核验证据。`verified` 仅代表该评论的目标、编号和正文匹配，不代表 Jira 状态流转或任务发布完成。默认严格核对正文。若已核验原文是字面文本，且原生工具以 Markdown 返回，可在 readback 声明 body_representation=literal-markdown-v1，仅接纳 Jira 在字面 [, ], _、* 和 ~ 前增加反斜杠的转换；原文已有反斜杠、\n、Unicode 转义、链接、代码及其它正文差异不反转义。含 Markdown 格式语义或非文本 ADF 节点时不得使用此表示，需取得双方一致的原生表示后严格核对；不匹配保留现场，不重发。

发送前正文或关联质量快照变化，会使确认失效。检查点评论只绑定该点快照和处置，后续无关阶段不使它失效；普通汇总草稿仍绑定整体快照。拿到意图后发生超时或中断，先回读核对。旧评论未拿到评论 ID 时，通过可核实的原始请求与远端记录定位；多个同文评论无法消歧时人工接力。新字面 HTML 评论按上文操作编号恢复。

日志按当前 task/run 隔离，追加操作复用任务锁、revision 比对、原子替换和持久化。旧 revision、错误 run、损坏或未知版本不会覆盖原记录。实际代码变化、相关仓库 CI 当前检查事实变化或用例／方式／预期变化使相应确认失效；CI 只绑定最新候选 Head、结果和检查执行身份等事实，观察时间、历史追加及检查展示顺序不单独使确认失效；工作目录指纹只保存摘要，不保存源码。修复前复现仍绑定原版本，不因开始修复而丢失。

Q1 仅绑定准入事实和已到期项；Q2 绑定修复方案、稳定用例选择及修复前处置，不绑定修复后 SHA、执行结果或 CI。后续编码、验证结果、PR 编号和 verification 文本不会迫使用户重复确认 Q1/Q2；实质方案或准入事实变化仍使相关确认失效。验收点仍随目标代码及相应证据变化而失效。历史事件按其记录时的规则重放，新规则不改写旧证据；升级后旧规则下的确认需按当前快照核对，不能静默伪造迁移。

受控 cleanup 在成功移除干净工作树时保存 `final_revision`，质量快照继续核对该提交，避免仅因移除了工作目录便让验收确认失效。移除前代码已变化仍会失效；旧记录缺少最终 SHA 时不能猜测补齐。

清理后重接的新 run 不继承旧验收；旧未知评论只作为原档案证据，不借新 run 重发。恢复未知外部调用必须核对原操作，不删除账本消除未知结果。

接管进入 `task_intake` 后尝试一次 `Analyzed → In Progress`，Q4 验收完成并进入 `ci_validation` 后尝试一次 `In Progress → Tests Passed`。每次都先读取 Jira 当前状态、可用转换和转换必填字段；状态不匹配、字段补不了、权限不足或外部调用失败时记录人工指引并继续本地主流程，不重试，也不影响后续节点按各自事实再尝试。附件规定与线上 Validator 若不一致，应报告并以实时 Workflow 为准；手工用例仍是用例，不能冒充缺陷免测。`Pull Request Submitted`、实际合并、发布和 `Done` 仍分别以标准流程及外部事实人工确认。

本地 `accept_risk` 不等于公司的免测批准。T3 标准中的低风险例外仍需核对优先级、替代验证、责任和回滚措施，以及规定的模块负责人和审批人批准；P0/P1、数据安全、权限或高可用等要求不得据此自动豁免。发生冲突时先报告用户并确认后续处理，保留 Jira 的真实状态。

Jira 评论采用简洁可读文本，原生调用的输入与回读格式按绑定连接器实际能力选择；不能把 ADF 对象直接传给只接受字符串的接口，不增加重复 Jira 客户端。新字面草稿的有限 HTML 路径见[字面 HTML 展示](#jira-回写内容与字面-html-展示)，不推定旧安装或其它连接器支持。默认正文只规范化 CRLF 和行尾空白；已核验字面文本可按[回写和恢复](#回写和恢复)显式声明受限转换表示，仍核对完整可见文本与目标、评论编号。短标识用于定位，不独立证明内容正确；若工具返回 ADF，由无状态协议转换提取文本，不能靠猜测反转义伪造回读。

每个阶段均可运行 task.py next 查看 blockers 与 warnings，PR 提交后运行 evidence.py 汇总执行过程被跳过的处理与警告。外部同步失败只暂停该写入或重复尝试，完整测试、CI 和用户验收条件继续由检查点核验。

字段写入成功后，用 `external_sync.py status --issue-key <issue> --dir <station>` 获取本地 fact_digests，再以 `readback --expected-run-id <run> --input <json>` 导入 `{fact_key, expected_fact_digest, jira_field, issue, source_ref}`。issue 是实际 Jira 回读，字段必须与本地有效值一致；problem_version 按配置的影响版本字段核对版本名称，不要求本地有 Jira ID。同步回执单独持久化，不改变原始快照、方案确认和阶段；本地事实再次改变后旧回执失效。

## 质量输入预检

`python3 <agenticops-root>/workflow/quality.py validate --input <json>` 只校验单个 `{"action":"...","payload":{...}}` 操作对象的格式，不接受数组或批量 JSON，也不读取或修改工位；成功仅表示契约格式有效，不证明授权、测试证据或检查点已通过。错误包含所选 action 的具体字段路径；JSON 解析错误保留行列位置。

`apply --expected-revision` 使用 `quality.py status` 返回的质量日志 revision，不使用任务 current 的 revision。冲突诊断同时显示 expected 与 actual，并保持未写入。

新增 `execute` 操作的 `NOT_RUN` 必须提供 `execution.nonexecution_reason`，例如环境缺失的具体配置项；`failure_kind` 仍为 `none`，不能把未执行写成环境测试失败。原始结果与版本不改名，历史事件读取不补造原因。该字段引入时曾提升工位 epoch 至 10，这是历史兼容记录。当前升级与旧质量事件采用遵循[更新与回退](update-and-rollback.md)，由质量功能检查实际契约，不仅因 epoch 不同强制退出，也不补造历史原因或验证结果。


### TapTest 的 Jira 状态依据

使用 `quality.py apply` 导入 `{"action":"jira_status","payload":{"snapshot":{...}}}`。snapshot 必须有当前 `run_id`、`source_ref`、带时区的 `observed_at`、当前 issue 的 `issuelinks` 和 `linked_test_details`。每项 Detail 包含 `key/test_type/case_version/source_ref/updated/status`，status 为 Jira 原生 `{id,name}` 对象。先用原生工具回读，不能根据旧报告推断。

TapData 精确接受 `Tests Passed`、`PULL REQUEST SUBMITTED`、`MERGED`、`完成`；实际显示名 `Pull Request Submitted`、`Merged`、`已完成` 及稳定 ID 在项目配置中显式映射。Q3、Q4、Tests Passed 和 PR Ready 共用此判定。TapTest 无需额外本地 execute PASS、逐项 accept 或测试版本 SHA；Q2 的用例选择仍保留。仅含此类修复后项的 Q4 自动汇总，混合 Manual/Unit 等验收仍保留整体研发决定。

状态材料绑定回读时的代码指纹；代码改变后重新回读并导入 Jira，不要求为此重复变更 Jira 状态。真实 A 版本执行保持 A，展示本地旧报告未证明当前代码；这不是自动重测门禁，补测依据已确认方案及影响分析决定。每仓源码同步、CI 和其它验证要求独立保留。PR Ready 与 Jira 转换核对使用本次传入的实时快照，不能仅依赖之前导入的通过状态。

本次新增质量事件不能被旧版解释，工位 epoch 提升至 12；旧工位须在原版本结束并清理后切换，不在线迁移。


### Jira 全流程统一决策包

项目 `profile.json` 引用 `jira-transitions.json`，按任务类型声明字段 ID/别名、类型、来源、条件必填、采集节点、决策责任人和依赖。已核验状态目录及转换均标明来源；`coverage.complete_workflow_export=false` 表示没有管理员完整工作流导出，未见转换的拓扑、未来表单和 Validator 不猜填。Agent 可采集任意原生转换的实时表单，未获自动授权的转换只交研发处理。

在 intake、design_review、acceptance、pr_review、transition 的相关人工节点执行 `jira_status.py collect --checkpoint <节点> --issue-key <key> --expected-run-id <run> --input <json> --dir <station>`。输入包含 `snapshot`（原生 issue、transitions.fields、source_ref）与可选 `proposals`（字段 ID 到建议值）。输出按字段 ID 去重，保留所有转换用途，统一展示已有值、可复用确认、本节点待决、未来待采及动态未知项；建议值不是 Jira 已写事实。

字段确认保存已核验的字段 ID、逻辑名和元数据。同一 run 中字段离开当前转换表单后，只在当前 Jira 值已回读且值、依赖、责任人与原确认一致时复用；当前表单提供的新类型或选项优先核验。旧确认缺少字段身份，或值与依赖发生变化时，在 `snapshot.field_metadata` 中补充原生回读的字段 ID 到元数据对象（name、schema、allowedValues），再采集确认；不猜字段 ID，也不把历史选项当作当前可写表单。该补充不改变自动转换权限。

TapData 的 `Fix Details` 仅在采集到期或原生表单要求提前采集时，由已有质量记录生成交付总结素材，不使用完整仓库对象或实施计划作为修复结果的后备建议。`Module` 按原生字段选项由研发确认，不将仓库对象当作模块选项。内部工程定位数据（例如 `worktree.path`）不进入这两类字段建议；显式提议、Jira 原值及实际生成的交付材料仍接受完整敏感检查，不能借此隐藏不合格材料或自动确认字段。

TapData 功能与缺陷接管的经办人一致性由 Profile 的 `require_current_assignee` 对 Jira 和当前用户实时 accountId 核验，不重复索要人工证明。经办人字段安排在 `transition` 人工采集节点；原生转换表单若明确将其列为必填，则仍按该表单提前采集。缺少或不匹配的经办人继续拒绝自动接管流转；修改负责人不属于自动填写。该配置调整不改变工位持久状态格式，已有字段确认和尝试回执继续读取，已知未发送的预检缺项可沿原 operation 重检。

一次向研发展示全部本节点 pending。取得真实决定后，使用相同输入增加 `field_digests`（每个提议值对应 collect 返回的字段摘要）和 `proof`（actor/source/reference/at），执行相同参数的 `confirm`。确认绑定值、选项、依赖和责任人；无关评论及内部 revision 不导致重问。条件必填根据拟确认值计算，未来才知道的验收结果不在设计阶段索要。确认不执行 Jira 写入，Agent 按原生权限回填后仍须回读。

采集敏感检查分别检查 Jira 快照与生成结果，在当前对象内完整扫描后集中返回安全位置和原因；快照被拒绝时不生成结果，明确后续尚未检查。动态键用编号隐藏，键和值分别定位，不回显敏感原文；整体 JSON 检查保留，无法定位叶子的命中标注为整体检查。完整扫描指全部位置，不承诺同一行所有重叠规则逐一枚举。超过 50 项时展示首批及总数、未展示数，说明信息量过大，修正本批后重新检查剩余问题；展示限制不截断扫描。结构异常导致扫描中断时只报告部分覆盖。拒绝不产生可确认决策包，原始材料与原有拦截规则保持不变。

`prepare/complete` CLI 必须携带同一个 `--operation-id op-...`。新一次退回重进使用新编号，旧编号始终指向原尝试。ready、unknown、failed 的前次结果未消解时禁止换编号重发；状态仍未改变不能证明没有写入。明确未写入需在 complete 使用 `--outcome not_written`，快照增加 `operation_result={operation_id,effect:"not_written",source_ref}`，来源为原调用的明确失败/回查事实。到达目标即回读为 succeeded。

`--trigger native:<实时转换ID>` 仅返回人工交接与统一决策包，不返回自动执行许可。审批、PR 提审、合并、发布和终止不因字段齐全而获得新授权。缺项只暂停本次转换，继续无依赖准备。持久确认和尝试账本语义变更使工位 epoch 升至 13，旧工位须由原版本退出。


## 功能方案完整性与一次决策包

TapData 功能方案仍使用 implementation_plan，项目 quality-feature.json 的 plan_contract.review 定义 Q2 必需结构。保留 objective、changes、acceptance、risks、rollback，同时提供：

| 字段 | 内容与检查 |
|---|---|
| reference_implementations | found：repository、path、完整 source_revision、difference；检查本地 Git 对象中的文件。not_found：search_scope、source_revision、evidence_ref、difference，说明实际检索未发现，不编造参考 |
| acceptance_mapping | 每行 criterion 原样对应 acceptance_criteria 文本或文本列表的一项，并填写 behavior、repository、module、case_ids、expected；所有 AC 均有映射，用例 ID 必须是已登记的 after_fix 验收项 |
| scope_rationale | changes 每行 repository、module、layer（local/shared）、necessity、impact；non_changes 列明确不改范围；blocking_inputs 列尚待研发决定的冲突。公共层修改同样必须说明必要性和影响 |
| delivery_dependencies | 每仓 repository、depends_on（仓库 ID 列表）、delivery、test_relation、state（ready/planned/unresolved）、source_ref；登记仓不能遗漏，不要求尚未创建的 PR 已存在 |
| environment_readiness | config_source、checks（name/source_ref/result/detail）、blocking_inputs；检查结果 ready/not_needed/missing。checks 可声明 required_for=implementation（缺省）或 verification；后者必须用非空、无重复 item_ids 关联已选后续 after_fix 验收项。已知 missing 与未决输入一次列全，不以空列表隐藏 |
| verification_plan | commands、scenarios、invalidation_conditions、evidence_ref；不是执行报告，实施后仍需真实验证 |

acceptance_criteria 多项建议保存为文本列表；单个文本按一个完整 AC 精确映射，不由工具猜测自然语言的拆分。作用域模块须与 AC 实现映射对应。结构检查和 Git 文件存在均不能证明参考恰当、公共层修改必要或断言有效；Agent 必须比较源码与预期，研发确认实质方案。完整方案中没有阻塞项后才允许 Q2 通过与授权；旧简略方案须补全后再确认，不在线迁移或伪造确认。配置变化使旧确认摘要失效，工位兼容边界以[机器清单](../../contracts/station-state-compatibility.json)为准。

TapData 功能配置显式启用 `plan_contract.review.environment_version=2`。环境行缺省是实现前置，missing 仍阻塞 Q2；只有明确仅用于验证、且 item_ids 全部指向已选择的 Q2 之后 after_fix 检查项，才能在同一 Q2 决策包确认后允许无依赖编码。detail/source_ref 说明适用范围、补齐责任与方式，不另造表单。未知阶段、未选择/不存在/提前到期的引用不能延期；影响权限、事实可信度或实现正确性的缺项必须按 implementation 或 blocking_inputs 保留，不得仅改标签来放行。Workflow 不判断自然语言是否真实，Agent 与研发仍需核实依赖。

延期不等于已就绪或免测：环境最迟在关联项第一次实际需要执行前补齐，沿用现有执行/验收合同；当前 Q3 自动首轮验证已要求全部 after_fix 项的有效结果，因此不能把所有环境拖到 Q4。计划中的 missing 保留为当时观察，实际环境与运行结果写现有 execute/verification；不回改为 ready，也不因补充执行结果重问未变化的 Q2。改变 required_for/item_ids/范围则重新确认。未声明版本的历史 rules 仍按全部 missing 阻塞解释，未知版本拒绝；新旧客户端不兼容，升级按原版收尾、归档及 purge 后切换。

Q2 前先补齐 Agent 可查事实，读取当前 Jira 字段与 transitions.fields，然后一次展示：

```sh
python3 <agenticops-root>/workflow/quality.py review --dir <station> --issue-key <issue> --input <原生Jira快照.json>
```

此命令只读，返回方案、验收检查点、全部方案缺口和 jira_status collect 的当前/未来字段包；未来验收结论不提前索取。用户一次答复可作为质量确认和 Jira 字段确认的共同来源，按各自摘要记录，不再重复询问相同事实。Jira 动态未知表单如实显示；Jira 字段未齐只暂停相关转换，不新增整个研发流程的同步门禁。已确认后改变实质方案，使用[同周期返工](task-authorization.md#同周期方案返工)。

例如 MySQL 视图功能，先读取目标分支现有表/视图发现、元数据映射和执行用例，再决定在连接器局部扩展还是修改共享层。将“可发现视图”“可读取视图数据”“权限不足/不支持时的行为”分别映射到实现模块与用例；没有源码依据不能预设必须修改引擎或 sql-core。

### 通用事项与 Jira 类型分流

Project Profile 的 `jira.routing` 使用真实 Jira 类型 ID 选择专用流程，`default_task_class` 承接其他已读取的类型；快照缺失、配置错误及专用流程失败均不能降级。新接管固定类型和流程到当前 run 的事实，类型变化须核实接续，不静默切换。旧运行和在途操作保留原类别与请求。

TapData 的 `general_task` 通过 `quality-general.json` 的单层 `extends` 复用 `quality-feature.json` 的工程质量合同，保留原功能配置内容及其确认摘要，按实际成果适用检查，不放宽缺陷和故事要求；四项接管标记、评论防重、源码基线、授权和交付核验沿用原能力。通用流程的自动 Jira 状态转换只读取 `status_sync.by_issue_type_id` 中与真实类型一致的映射；未配置时不产生转换待办，评论记录成果和未处理的 Jira 状态。映射要求精确类型 ID、阶段、来源和目标状态及转换 ID，执行前核对实时可用转换与字段，未知结果先回读。源码验收不代表所有 Jira 类型的字段和转换已联调。

通用质量配置可声明仅源码变化时适用的来源同步、CI 和 PR。判定来自实时工作树指纹与完整基线 SHA 一致，不接受人工布尔标志；脏源码、未知版本和新提交仍要求原检查。本地验证、审查及成果确认不因此豁免，缺陷和故事未声明此规则时保持原行为。

通用配置通过 `allow_no_source_change_plan` 允许无源码修改方案：`implementation_plan.changes` 和 `scope_rationale.changes` 必须均为显式空数组，且至少有一个已登记任务仓库、所有登记仓库的实时源码均与完整基线 SHA 一致。仅允许这两个列表为空，并免除验收行为必须映射到源码修改模块的要求；目标、范围、交付成果、验收用例、环境、风险、恢复说明及本地验证和审查仍须完整。Agent 评审方案时核对无源码修改意图与目标、范围一致，不能因尚未开始编码、当前 Git 干净就自动采用空方案。字段缺失、源码未知或发生变化时恢复原要求，通过现有方案和授权入口补齐后继续；历史失败和确认不改写，受影响确认须重新核验。
