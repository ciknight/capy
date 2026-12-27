# Capy 配置作用域与模型隔离 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 切换任何模型都不改变项目工作环境，允许用户独立查看、编辑和恢复各作用域设置。

**Architecture:** 用 v2 连接、严格的模型 profile 和原子选择记录取代任意 settings 合并。所有启动入口共享选择、预检和编译；原生文件操作独立预览提交，终端快照可以撤销。CLI、HTTP 和浏览器只消费同一套服务和安全投影。

**Tech Stack:** Python 3.9+、标准库、既有 Jinja2 SPA、unittest、Node 内置测试、uv。

**Spec:** [已确认的配置设计](../specs/2026-12-27-config-scopes-design.md)（各任务均须阅读，尤其是第 4、5 节）。

## Global Constraints

- 无旧格式兼容、自动搬迁或自动清理；不得改动真实 settings、凭据、注册、转录，不运行真实模型或用户 Hook。
- 中文代码注释与交互；不加依赖。沿用 `config.X`、`util.now_ts()`、`storage` 私有路径校验与原子存储。
- 不向 API、SSE、日志、异常、命令行预览、作业投影传递凭据、Hook 正文、配置原文或私有启动对象。
- Monitor 全局锁内禁止文件 I/O，嵌套只允许 Hosted → Monitor；原生写入和选择操作复用进程锁及跨进程写锁，禁止同一写锁重复获取。
- 分工按下述文件互斥。先完成 1–3 的接口，再并行 4–6，然后并行 7–10；各组只跑点名验证，最后集中审查和回归。接口有变动先同步消费者。未经用户要求不提交或推送，完成后回写计划偏差。
- 下文 `UT 名称` 指 `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_名称.py' -v`；每个任务先用指定命令验证新增断言失败且原因正确，再实施并重跑。替换失效的旧契约断言，保留安全、并发和无关回归覆盖，不通过跳过测试过关。

## Review Focus

1. 用户在 local 写 `false`，全局模板、profile、插件目录各有同名项：不覆盖、不重复提示（任务 3、5）。
2. 同一服务端参数含重复 settings、大小写别名或单独地址，不能把旧 Token 送往另一端点（任务 4）。
3. 选择继承期间上层换 profile，旧模型不能串入，异步 SID 绑定不能抢回新选择（任务 2、7）。
4. 快照写入后断电或用户改了受管键：恢复可判定状态，不覆盖手改（任务 6）。
5. 排队期间同名连接换 Token，或页面预览期间切项目：旧操作不执行到新目标（任务 7、8、10）。

---

## 集成约定

- 并行组按接口契约写独立单测；跨组接口尚未就绪时用测试替身，不在生产代码留兼容实现。任务 1 保留 `cc_switch.py` 的文件工具直到 5、6 接入，任务 2 移除旧类安排在所有调用者已替换之后。任务 5 先交付 `settings_write.py`，6 再串接；7、8、9、10 先锁定请求样例，联调按 7 → 8 → 9/10 验证。任务 11 的失败用例在接口替换前建立基线。
- 项目选择的 key 统一走 `cc_launch.project_root_cwd`。CLI 在线时从同一配置根的 `/config/state?cwd=` 取得归并根；离线只使用明确的项目根（worktree 用 `util.project_root`），展示最终目标，不猜看板中其他已登记祖先。原生编辑始终显示实际文件位置。
- `template_get` 的既有权限项返回绑定 revision 的占位 ID 与摘要，`template_save` 只接受保留 ID 列表及显式新增规则，服务端从原模板还原。不让打码文本写回文件。网页添加新凭据只通过连接接口，模板、原生设置、模型表单均不传凭据。CLI 和网页提交确认均复核预览时的相关来源版本。

## 第一组：各自独立的数据源

### 任务 1：连接、模型目录及严格编译

**文件**：修改 `src/capy/cc_switch.py`、`src/capy/resources/cc_switch_templates/profiles/{gpt,glm,kimi}.json`、`src/capy/doctor.py`、`tests/test_cc_switch.py`、`tests/test_capy_storage.py`、`tests/test_doctor.py`；新增 `src/capy/model_catalog.py`。

**接口**：保留 `CCSwitch(claude_dir)`、`SwitchError(code,message)`、安全文件/锁/Git/备份工具。`CCSwitch.catalog() -> dict` 返回 `state`（`ready/uninitialized/legacy/invalid`）、`connections`（name、safe_url、token_set、revision）、`profiles`（name、connection、default_model、default_effort、model_options、revision）及 `issues`。`CCSwitch.bundle(name) -> ModelBundle` 仅内部，含 `name, connection, model, effort, env, fingerprint`；`model_catalog.model_key(key: str) -> bool` 识别所有当前及旧模型、身份、路由键。`CCSwitch.init(token,base_url)`、`sync()`、`profile_edit(name)`、`profile_save(name,content,create=False,revision=None)`、`connection_save(name,url,token,revision=None)`、`delete(kind,name,revision)` 共用写锁，content 是 v2 对象，不再是任意设置字符串。

- [x] **1.1** 新增测试并运行 `UT cc_switch`，先确认失败。`test_v2_strict_catalog`：`assertRaises(SwitchError, cc.profile_save, 'x', dict(valid,enabledPlugins={}), True)`，另测重复键、未知 options、无效连接、空令牌；`test_builtin_env` 断言三份内置映射逐项等于现有内置实际值，`assertNotIn('enabledPlugins', bundle.env)`。旧 private 或混合目录、损坏文件、路径链接、并发更新均不得被 init/sync 覆盖。
- [x] **1.2** 实现 v2 严格 JSON 校验及规范编译。`model` → `ANTHROPIC_MODEL`，四族 → `ANTHROPIC_DEFAULT_*_MODEL`，`subagentModel` → `CLAUDE_CODE_SUBAGENT_MODEL`，`effort` 用 `EFFORT_LEVELS`。options 仅 `ANTHROPIC_SMALL_FAST_MODEL`、`CLAUDE_CODE_AUTO_COMPACT_WINDOW`、`API_TIMEOUT_MS`、`CLAUDE_CODE_MODEL_CAPABILITIES`、`CLAUDE_CODE_SKIP_FAST_MODE_NETWORK_ERRORS`，分别校验模型、两项正整数字符串、非空无控制字符映射、`true/false` 字符串。连接仅接受命名 URL+Token 整对；改地址必须重给令牌。确保所有预览走允许字段投影。
- [x] **1.3** 改写初始化、内置 manifest 同步、诊断和目录状态，移除旧 patch/managed/activeProfile 组合；保留已改内置保护。独立验证旧 `base` 不阻挡模型初始化。不自动读取旧偏好。删除前在同一锁内核对连接、选择和有效/待恢复快照引用，范围冲突 409（任务 2、6 集成后验证）。
- [x] **1.4** `UT cc_switch`、`UT capy_storage`、`UT doctor` 通过；确认 `repr(bundle)` 及全部失败路径没有虚构秘密。

### 任务 2：同文件保存选择和模型绑定

**文件**：新增 `src/capy/model_choices.py`、`tests/test_model_choices.py`；修改 `src/capy/session_preferences.py`、`tests/test_session_preferences.py`。不改审批、effort、整理存储。

**接口**：`ChoiceStore(cc)` 读写 `.capy/data/model-choices-v2.json`。`snapshot() -> dict` 包含 `version:2, revision, global, projects, sessions`；`set(scope,key,choice,*,revision,bind=False)` 和 `resolve_choice(snapshot,root,sid,override=UNSET) -> dict`。记录 `{mode:'inherit'|'native'|'profile',profile:str|null,model:str|null,bound_profile:str|null}`，绑定由服务端产生，原生绑定为 null；key 为全局空串、规范化项目根或 SID。解析结果 `{mode,profile,source,model,model_source,ignored_model}`，source 为 `request/session/project/global/native`。`references(snapshot,name) -> list[str]` 供任务 1 调用。

- [x] **2.1** `UT model_choices` 验证 `test_wrong_binding` 失败：项目 GLM+自定义模型、会话 GPT 时 `assertIsNone(result['model'])`；同 profile 可继承。`test_native_stops` 断言 native 中止继承、inherit 恢复；`test_bind_after_clear` 断言清空后迟到 bind 不恢复。再测两进程 409、外部修改、无效文件、Windows 路径大小写。
- [x] **2.2** 实现纯解析与锁内重读、版本校验、单文件原子替换；显式换 profile 清模型，绑定不匹配只提示不采用；新 SID 用提交时的绑定和目标是否已编辑判断，保留清空水位。新存储无法读取时拒绝代替用户选择。保留会话名、路径、模型校验与参数工具，移除被替代的旧三份选择读写实现（与任务 7、8 切换调用同步落地）。
- [x] **2.3** `UT model_choices`、`UT session_preferences` 通过，断言文件无 env、URL、令牌。

### 任务 3：原生来源和插件命令

**文件**：新增 `src/capy/native_settings.py`、`tests/test_native_settings.py`；修改 `src/capy/commands.py`、`tests/test_command_scan.py`。

**接口**：`read_layers(claude_dir,cwd) -> NativeLayers`，提供内部 `layers`（有序 scope、实际 path、原始对象、文件版本）、`issues`、`fingerprint`、`plugin_enabled(full_id) -> bool|None`、`public() -> dict`；`scan_slash_commands(claude_dir,cwd)` 返回名称；`invalidate_commands(claude_dir,cwd=None)`。

- [x] **3.1** `UT command_scan`、`UT native_settings` 先失败：`test_disabled_market_plugin` 断言 `assertNotIn('demo:task', names)`，local 恢复继承后立刻重扫；用户同名 skill 保留。测 project/local 安装跨项目不可见、不同市场同短名、无记录、无效文件、未初始化、worktree 子目录和 Windows 目录规则。
- [x] **3.2** 按设计所引官方路径规则解析用户、共享、local，区分文件缺失、损坏和来源不确定；实际启动 cwd 与归并根分开。按完整 ID 做布尔覆盖，不合并整份文件。只投影路径、插件分层、语言、权限摘要及索引、Hook 事件/数量及索引、问题类型；不返回原始 env 或命令。静态扫描按 scope 和路径匹配后过滤；缓存键含来源版本及安装记录版本，不能仅靠 30 秒 TTL。
- [x] **3.3** 两条 UT 通过；`assertNotIn(secret, json.dumps(layers.public()))`。

## 第二组：共享编译、原生编辑与可恢复快照

### 任务 4：统一启动计划和冲突检查

**文件**：修改 `src/capy/cc_launch.py`、`tests/test_cc_launch.py`。消费任务 1–3。

**接口**：`resolve_launch(cc, *, cwd, choice, args, effort=None, terminal=False, hook=None) -> LaunchPlan`，含 `model, effort, args, settings, env, fingerprint, host_fingerprint, public()`；`materialize(plan,claude_dir) -> (argv,env,temp_path)`，沿用 `remove_temp_settings(path)`。`check_sources(bundle,layers,*,extra=None)` 复用于终端快照。保留项目根映射及过期临时文件清扫。

- [x] **4.1** `UT cc_launch` 先失败。`test_no_cross_provider` 逐对验证内置组合，`assertNotIn('CLAUDE_CODE_SUBAGENT_MODEL', glm.env)`，原生遗留未覆盖键报冲突。`test_settings_identity_conflict` 覆盖 `--settings` 两种写法、单改地址、竞争认证、重复 JSON / flag、Windows 大小写、相对路径及 `--` 后文本。`test_plan_no_write` 预览不建文件，显式工作环境和 Hook 数组只追加一次。
- [x] **4.2** 实现唯一解析顺序（设计 §4）；选 profile 才清理继承的模型/认证变量，保留代理与 `util.child_env` 既有行为。核对实际来源、别名、`--setting-sources`、额外 settings，不能证明安全覆盖的阻止并仅报告来源和键。原生不依赖模型库；用户文件路径参数不得变成日志正文。托管 AskUserQuestion hook 不加入指纹，不修改既有 Hook。
- [x] **4.3** 对同一份解析内容生成内存指纹，只覆盖相关选择、连接和源，不含无关目录版本；托管基础指纹排除允许运行时切换的会话模型/effort，包含 profile 默认、连接与实际工作环境。物化只使用已核验对象，至多一份私有临时文件；失败和退出清理。`UT cc_launch` 通过。

### 任务 5：按字段编辑工作环境与全局模板

**文件**：新增 `src/capy/environment_edits.py`、`tests/test_environment_edits.py`；修改 `src/capy/resources/cc_switch_templates/base.json`。消费任务 1、3。

**接口**：`environment_view(cc,cwd) -> dict`；`environment_change(cc,cwd,operation,*,ticket=None) -> dict`。operation 包含 `scope:user|project|local` 和 `action:plugin|language|permission_add|permission_remove|hook_remove|template_apply`；按动作仅接受对应 `id/value`（null 表继承）、`kind/rule`、`kind/index`、`event/index` 或 `items/overwrite`。`template_get(cc)`、`template_save(cc,content,revision)` 只处理 v2 允许字段。无 ticket 为只读预览 `{target,changes,warnings,ticket}`，带 ticket 复核后提交 `{changed,target}`。

- [x] **5.1** `UT environment_edits` 先失败。`test_false_and_inherit` 断言 `assertIs(local['enabledPlugins'][pid],False)`，恢复后 `assertNotIn(pid, ...)`；`test_template_user_only` 验证不覆盖 `false`、权限只追加去重；`test_index_revision` 旧索引、换目标、换动作、链接、恶意字段拒绝写入。
- [x] **5.2** 新建共用预览票据与受限原生写助手 `src/capy/settings_write.py`：`preview_ticket(cc,target,versions,operation)`、`verify_ticket(cc,ticket,target,versions,operation)` 使用服务进程私有随机密钥绑定内容；`write_native(cc,target,data,expected,*,sensitive)` 限定目标、备份、Git 检查、替换前复核。任务 6 使用相同契约。CLI 同次进程内完成确认；禁止浏览器提交文件路径或整份对象。共享跟踪文件仅允许非敏感操作，避免临时副本泄漏。
- [x] **5.3** 实现本层叶子变更，索引只删对应条目，保留未知字段、空值和无关数组；拒绝旧或越界模板。敏感权限仅返回摘要及条目 ID，不回填原文。`UT environment_edits` 通过。

### 任务 6：终端快照与撤销

**文件**：新增 `src/capy/terminal_snapshot.py`、`tests/test_terminal_snapshot.py`；修改 `src/capy/storage.py` 的敏感目录识别。消费任务 1、3、4 和 5 的写助手。

**接口**：`snapshot_view(cc,cwd,scope)`、`snapshot_change(cc,cwd,operation,*,ticket=None)`，scope 仅 user/local，action 为 apply/undo/forget，apply 必须带 profile；返回遵循任务 5 的预览提交协议。`snapshot_references(cc,name)` 供任务 1 使用。记录存 `.capy/snapshots/<规范化路径摘要>.json`。

- [x] **6.1** `UT terminal_snapshot` 先失败。`test_restore_baseline` 执行 A→B→撤销，`assertEqual(restored, initial_with_unrelated_edits)`；区分缺失、空对象和 false。`test_recovery` 注入写前、原生替换后、记录确认前失败；`test_diverged` 验证未知摘要不重放、仅明确放弃后解除跟踪。
- [x] **6.2** 以首次原值为基线计算最终模型字段差异，跨快照切换也预检清除后可能暴露的下层冲突。只在目标受管键匹配时写入；持久写前记录含前后摘要及前后记录，重读按判定完成或取消。核对同一用户路径、链接、Git、私有权限；不向原生文件写任何 Capy 标记。有效、过期、外部修改、恢复冲突状态分别投影。`UT terminal_snapshot` 通过。

## 第三组：并行接入各入口

### 任务 7：消息派发、托管及运行态

**文件**：修改 `src/capy/core.py`、`src/capy/hosted.py`、`tests/test_model_execution.py`、`tests/test_hosted_races.py`、`tests/test_interactions.py`。消费任务 1–4。

**接口**：`Monitor.choices` 为 ChoiceStore；`Monitor.resolve_choice(cwd,sid=None,override=UNSET,roots=None)`、`Monitor.set_choice(scope,key,choice,revision)`；`Hosted.start(first_text,plan)`。请求字段 `choice` 表示选择记录的可写部分，省略保持、inherit 删除本层，模型单独切换仍经原有 model 操作写入相同记录。

- [x] **7.1** `UT model_execution` 先失败。`test_all_launch_paths` 用假进程捕获新建、恢复、一次性、托管、续跑，断言主模型、effort、env、临时文件内容与预览相同（托管 Hook 除外）。`test_queue_changed_connection` 换地址、令牌、默认选择后 `assertEqual(job['status'],'failed')`，无子进程；无关 profile 编辑不阻塞下一条。测迟到 SID、清空、进程退出和临时文件清理。
- [x] **7.2** 替换分散选择及 spawn 组装，原子绑定新 SID；队列只存提交意图、cwd 和指纹，不持久化私有计划。派发重算不匹配则「配置已变更，请确认后重新发送」，仍处理下一条。保留取消、超时、快速追发、强制中断与被打断恢复语义。
- [x] **7.3** 托管启动保存安全来源和基础指纹，发送前锁外复核，重新进入时复核托管身份。变更通知按影响范围标 `needs_rehost`，运行/排队时拒绝直接切换，不杀进程。在线恢复默认模型和 effort 与重托一致。`UT model_execution`、`UT hosted_races`、`UT interactions` 通过。

### 任务 8：HTTP 与展示投影

**文件**：修改 `src/capy/http_api.py`、`tests/test_management_api.py`、`tests/test_api_projection.py`；新增 `src/capy/config_api.py`。消费任务 1–7。

**接口**：`GET /config/state[?cwd=…]` 返 `{catalog,revision,root,cwd,global_choice,project_choice,resolved,environment,snapshots,issues}`，其中 resolved 为任务 2 结果加 `default_model,default_effort,model_options`。`GET /config/profile?name=`、`GET /config/template` 仅返回可编辑的安全字段和 revision。`POST /config/{init,sync,connection,profile,delete,template,choice,environment,snapshot,invalidate}`；原生操作 `{cwd,operation,ticket?}`，选择 `{scope,cwd?,sid?,choice,revision}`，其他写入同对应服务参数。`invalidate` 仅回环、校验配置根指纹。新建/托管支持 choice；详情和 SSE 返 `choice,resolved,revision,running_profile,needs_rehost` 及现有模型/effort 展示字段。移除旧 cc-switch 写路由与重复推断逻辑。

- [x] **8.1** `UT management_api` 先失败。`test_preview_not_commit` 断言预览文件不变，确认后变更，重放或换 cwd 返回 409；未知项目、跨源、非 JSON、任意路径和无效字段拒绝。`test_safe_projection` 断言所有响应无虚构秘密及原始命令；无 profile 仍可编辑环境。
- [x] **8.2** 接入服务，分离归并根与已登记真实 cwd；复用状态码 400/404/409/500、安全错误和 no-store。列表/详情/SSE 复用选择快照及安全缓存，不在持锁列表循环读文件。环境提交立即清命令缓存，发 transient `config_changed`（作用域、cwd，不带正文）。命令行通知与本地修改走同一失效路径。`UT management_api`、`UT api_projection` 通过。

### 任务 9：CLI

**文件**：修改 `src/capy/cc_switch_cli.py`、`src/capy/cli.py`、`tests/test_cc_switch_cli.py`、`tests/test_capy_cli.py`、`tests/test_config_isolation.py`。消费任务 1–6、8。

- [x] **9.1** `UT cc_switch_cli` 先失败。`test_default_not_snapshot`：`capy default --project glm` 不改 local，`capy local glm` 拒绝确认不写；`test_env_same_plan` 断言 `env --print` 不落盘、`env` 同一份 settings 且仅一次；`--apply-template` 无效。测试非交互缺确认、错误不泄密、配置根一致。
- [x] **9.2** 重接 init/sync/list/status/add/edit/remove；`connection set|remove <name>` 交互输入凭据，`default [--project] <name|:native|:inherit>` 设置 Capy 默认，`use/local <name>`、`use/local --undo|--forget` 预览确认快照。`environment <user|project|local> --edit` 用本机编辑器打开明确目标，`template apply` 单独预览确认全局操作；CLI 不直接写未经校验的 profile，编辑临时副本后走校验保存。写后通知 `/config/invalidate`。`UT cc_switch_cli`、`UT capy_cli`、`UT config_isolation` 通过。

### 任务 10：配置页、项目面板与会话选择器

**文件**：修改 `src/capy/templates/index.html`、`tests/test_frontend_controls.js`。仅依赖任务 8 的公开契约，可用固定响应并行开发。

- [x] **10.1** `node --test tests/test_frontend_controls.js` 新断言先失败：`assert.equal(op.value,false)` 与继承 null 不混淆；预览后导航不提交旧票据；切 profile 重置模型，native 与 inherit 不合并；409 保留输入并要求重预览；运行中与下次启动分栏；禁用插件不沿用缓存。
- [x] **10.2** 按设计 §6 的布局改现有 `/profiles` 和项目面板。命名连接、严格模型表单、全局/项目默认、独立环境和终端快照入口；明确实际写入路径、共享影响、落盘凭据与撤销；模板按项勾选不返回敏感规则原文，Hooks 只删及提示本机编辑。未初始化和旧版提示不遮挡原生入口。
- [x] **10.3** 新建和会话共用三态选择和后端来源；请求加面板代次、提交锁和 revision，失效事件清双层命令缓存、保留草稿。禁止在内联 JS 中引入 Jinja 表达式冲突。Node 全通过，另跑 Jinja 真渲染。

## 集中交付

### 任务 11：端到端、文档与回归

**文件**：修改 `tests/smoke_installed.py`、`src/capy/app.py`、`README.md`、`README.zh-CN.md`、`CLAUDE.md`、`docs/cc-switch/README.md`，新增 `tests/test_config_scopes.py`；回写本计划与设计状态。

- [x] **11.1** `UT config_scopes` 新增隔离全链测试，先验证旧契约失败。CLI 改项目默认 → 已运行网页看到变化 → 禁用插件 → 切三种模型 → 终端快照应用及撤销；`assertEqual(before, after)` 核对所有非模型字段，`assertEqual(raw_before, raw_after)` 核对非持久启动。含独立配置根、两个项目和 worktree。旧版样本不被修改。
- [x] **11.2** 更新安装冒烟、帮助和文档，写明旧版文件手动备份清单、从原生模式开始、快照冲突和撤销、命令和网页对应关系。检查旧路由/旧存储调用无残余；保留历史归档。
- [x] **11.3** 跑 `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py' -v`、`node --test tests/test_frontend_controls.js`、`uv build --wheel`，在独立环境安装后跑 `uv run python tests/smoke_installed.py --python <独立环境解释器>`。隔离启动验证 `/`、`/profiles` 和项目页 Jinja 渲染、桌面/窄屏浏览器流程，检查 `git diff --check`。记录实际结果与跳过项，不调用真实 Claude。
- [x] **11.4** 集中审查认证、作用域、并发、快照恢复和前端竞态，修复并重新回归；在下方记录偏差、未验证的平台和边界。用户未授权不提交。

## 实施记录

### 最终验证（2026-12-27）

- Python 全量 1,027 项，1,024 通过、3 项 POSIX 权限专属测试在 Windows 跳过，无失败；Node 前端 291 项全部通过。模拟 CLI 的排队审批、排队中断和思考档位控制失败场景另重复 8 轮，24 次均通过。
- `uv build --offline --wheel` 后在独立环境重新安装，运行 `tests/smoke_installed.py` 通过，包含 `/`、`/profiles`、`/p/demo` 的 Jinja 实际渲染。Chrome 在 1280px 和 375px 验证配置、项目和会话操作。`git diff --check`、新增文件空白检查及 117 个 Python 文件的 3.9 语法解析通过。
- 独立 wheel 实测同一插件：项目 local 禁用后，显式应用启用该插件的全局模板；GPT、Kimi、GLM 三种临时启动配置均不含插件键且 local 字节不变。连续应用三份终端快照、再撤销，仍为禁用；显式改回继承后才启用。保留 GPT 终端快照时临时启动 Kimi 会因未覆盖的 `API_TIMEOUT_MS` 等返回 409，撤销后预检通过。

### 实施偏差与边界

- 用户确认并行实施，工作分支 `2026-12-27-config-scopes`。按共同契约同时启动八组实现，2 与 7、3 与 5 分别合并为同一组，避免存储切换和原生路径判断跨组重复实现；主控负责 11。原有接口对新环境操作返回 404，已据此建立跨进程集成用例。
- 路径裁决：看板归并的项目根只用于选择。共享文件按实际 cwd，local 由原生层统一定位，Windows 不因 Git 父目录改变写入路径；非 Windows 考虑可信 Git 根、工作树与旧 cwd 文件。快照与命令行编辑复用同一定位。
- 执行偏差：按用户要求先按文件互斥并行实施、点测，再集中回归、审查和复审，没有逐项串行验收或提交。测试名和分组随接口落地调整；安装、服务停机、Hook、文件预览和监控不变量的现有用例也随之更新。保留原运行时依赖，不加载或自动搬迁旧模型配置。
- 接口补充：`ChoiceStore.set` 增加 `root` 用于会话绑定；继承时允许保留空会话记录，防止迟到绑定覆盖清空操作。`/config/state` 增加 `config_root`，CLI 仅采用同配置根的服务返回的项目归并结果。删除权限和 Hook 时操作本身也要带层版本；`write_native` 增加替换前的 `verify_sources` 复核。
- 集中修复：选择版本按相等比较，不按字典序排列；模型保存、新建、恢复和消息校验网页所见版本。上层有效模型不再被低层错误标为失配。通用预览、渲染及下载拒绝直接读取项目原生设置。区分原生顶层字段和模型环境变量，保留与模型无关的工具环境。
- 托管：同 profile 更改会话模型无需重托，已排队项仍保留各自的模型。首次绑定前追发沿用提交时选择，不允许提前改绑临时 SID；派发前及在线切模型后复核进程指纹，失效只终止尚未交付的消息。无法注册问答 Hook 时会话概览显示固定警告，不传递命令。模拟器队列开关只传子进程，思考档位失败测试在握手完成后注入控制错误。
- 恢复：在提交快照、网页编辑工作环境或 CLI 打开用户/local 编辑器前核对中断记录；能确定时提交或取消记录，不能确定时要求人工处理。外部编辑器由用户控制，不跨编辑器持锁，不能保证与绕过 Capy 的并发手改互斥。
- 验证边界：Windows 11、Python 3.13.6、Node 24、临时 HOME 和配置根、模拟 CLI、虚构凭据；未运行真实模型、用户 Hook 或真实登录服务。未在 Linux/macOS 实机及 Python 3.9 解释器上运行；3.9 仅做语法检查。工作环境展示基于可核验文件，不代表组织策略或第三方运行时的最终判定。

### 第二轮：会话审查后的修复（2026-12-27）

按原审查编号分四批，各领域并行、组内按批次处理，先复现与点测，最后集中验证。一次性结果发布和发送预约在同一 `core.py` 的不相交方法内分工。没有自动迁移、提交、合并或重启真实服务。

- [x] **目标与事务（01、02、03、07、08、09）**：选择文件 `revision` 与进程签发的 `launch_revision` 分开。后者绑定 SID、归并根、选择版本和启动来源指纹（实际 cwd、所选 profile 和连接、有效原生层、额外设置和子进程环境）。页面从单会话详情或 `launch_options` 的相应候选取得版本，未就绪不发送；保存后同步更新继承标签和版本。HTTP `/new`、`/hosted`、会话消息、续跑及模型保存要求两个版本，进程内调用可省略。发送先在内存生成候选，再校验和预约，托管在真正入队前提交；选择写锁内核对引用，删除与新增引用互斥。一次性新建预分配 SID，绑定完成再发布终态。归并根可读取候选，原生写入仍限实际登记目录。
- [x] **托管与恢复（04、05、06、10、14、15、18）**：`.write-lock` 改为不删除的文件，OS 随进程退出释放锁；旧同名目录不自动删除。fast 控制等待不持选择锁，返回后复核进程。在线 `default` 复用同根服务的选择事务，仅首次连接明确拒绝才离线保存。`/clear` 使用最新绑定；无实质变更不通知，收到变更按实际进程指纹复核。终端快照原子替换前再核对其他层、连接/模型、写前记录。实际启动只替换可确认为自有的旧问答命令。
- [x] **展示和诊断（11、12、13、16、17、19、20）**：失配模型不自动改绑；编辑与保存代次独立；启动和投影共享参数解析和候选默认值。双 local 展示路径、实际来源和可写层；原生遗留诊断不含值，跨层冲突不再显示快照已应用。公开模型字段拒绝可识别的密钥。新建命令缓存 30 秒，失败可重试，旧请求不覆盖新结果。
- [x] **成本（21–25）**：每批复用项目映射和规范键，目录核验移出全局锁，模板按权限类别用集合保序去重。目录摘要仅缓存公开值并校验版本，启动只读所选项，候选共用请求内的来源快照，真实派发和写前复核不省略。Windows 隔离抽样，1,001 个同项目会话从 2,003 次 cwd 解析降至 1 次（列表 33 ms）；12 个托管判断只建 1 次映射、解析 1 次 cwd；千项目选择快照约 18 ms，存量键不再逐条访问磁盘；21 份 profile 时状态/热详情的 `cc_switch._read_snapshot` 调用从 102/46 降至 53/7。耗时非跨机器承诺。
- [x] **集中复核与交付**：补测一次性超时、托管回填失败、转录进入 worktree、CLI 项目默认提交前重新归并、线程启动失败及重进新建页。超时未取到 SID 时按预分配 SID 防止隐式续发；失败阻断只保留在服务进程内，重启后须核对转录与所选连接。CLI `env profile -- -- ...` 的第二个分隔符保留给 Claude。未改变一次性队列派发时配置变化即失败的策略；静态命令仍是文件推断，不能代替运行时来源判定。
- [x] **结果**：隔离 Python 1,076 项（1,073 通过、3 项 POSIX 专属跳过），Node 302 项通过，无 `unexpected fetch`；Chrome 1280/375px，Jinja 实际渲染，离线新 wheel 重装与独立冒烟通过。冒烟的在线 `default` 改用已安装看板，不能用只接通知的假服务。另用独立 wheel 在快照原生替换后、确认前 `os._exit(73)`，重启识别 active、撤销和 sync 均通过。118 个 Python 文件通过 3.9 语法检查；平台与真实模型边界同上。
