# 会话启动与配置管理简化 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 新旧会话只选「默认」或一个 Profile，发送前看清默认模型和来源；项目与全局分开管理，多个平台不用改代码即可接入。

**Architecture:** 单一启动解析器只接受会话选择；旧继承算法仅供升级对比。预览与真实启动共用来源快照，但展示结果不参与启动。沿用现有配置目录、API 和 SPA，由服务端提供统一的模型列表、确认状态和脱敏摘要。

**Tech Stack:** Python 3.9+、标准库 unittest、uv、Jinja2、原生 JavaScript、Node 内置测试。无新运行依赖。

**Spec:** [已确认设计](../specs/2026-12-27-session-profiles-design.md)

## Global Constraints

- 「默认」只是不注入 Profile。项目、全局是展示来源，不是会话选项；不假定官方直连，不根据历史回复猜模型。
- 不读取真实凭据、不改真实原生设置或调用模型。测试使用隔离 HOME、USERPROFILE、CLAUDE_CONFIG_DIR、模拟 CLI 和 `.invalid` 域名；时钟用 `util.now_ts()`。
- 保留配置根与真实目录检查、选择版本、启动版本、每次交付前复核、原子写和写入票据；不得改变 Hosted → Monitor 锁序或持 Monitor 全局锁做文件 I/O。旧设置不主动覆盖。
- 不输出 Token、完整接口 URL、原始设置、Hook 正文或父环境。Profile 仅限 v2 白名单；不转换协议，不实现供应商专用代码。
- 中文界面与说明。保留现有工作区改动 `src/capy/util.py`、`tests/test_util.py`；未获授权不提交。各任务最后检查限定路径差异，获授权时才按任务路径提交。

## Review Focus

1. 只有全局模型、项目仅设插件时，不能把模型标为项目来源；不同字段来源不同要逐项显示（任务 2）。
2. URL 用户信息、查询参数、路径密钥及非法模型名不能经预览、错误、SSE 或 DOM 泄露（任务 2、5）。
3. 升级后迟到发现的老转录和刚创建的外部会话都没有选择记录，不能用扫描时间区分（任务 3、4）。
4. `/clear` 与目标 SID 已有偏好或在途消息相遇时不能覆盖偏好或把排队消息交给错误连接（任务 4）。
5. 快速切目录、切会话、切配置时旧响应不能带回旧模型、旧启动版本或可提交到旧目录的按钮（任务 6、7）。

---

## 分工与验证约定

按文件分四组：模型目录（1）、预览（2）、选择及服务端（3→4→5）、前端（6→7），组间按下列接口并行，同一文件只由一组写。主控负责 8 的联调、集中回归和偏差回写。每项先跑新增用例确认目标断言失败，再做最小实现并重跑；局部红灯不得是导入路径或夹具错误。以下命令用 Git Bash，在仓库根运行；Python 定向命令 `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_名称.py' -v`，每个列出的测试文件分别替换 `test_名称.py`，绿灯为 `OK`。

### Task 1：模型目录、模板与旧参数兼容

**Files:** 修改 `src/capy/model_catalog.py`、`src/capy/cc_switch.py`、`src/capy/resources/cc_switch_templates/profiles/gpt.json`、`src/capy/resources/cc_switch_templates/profiles/kimi.json`；测试 `tests/test_cc_switch.py`、`tests/test_terminal_snapshot.py`。GLM 仅验证。

**Interfaces:** `model_catalog.model_options(profile: dict) -> list` 返回 `[{"name": id, "model": id}]`；`CCSwitch.catalog()` 每个 Profile 增加 `ignored_fields: list[str]`，`profile_edit` 的 `content` 仅含可保存字段；`bundle`、`profile_save` 签名不变。

- [x] **1.1** 在 `CatalogTests` 添加下列断言，补 `test_legacy_options_read_only`（使用旧 v2 原文，读取不改字节、`bundle.env` 不含两键、编辑保存才移除、新写拒绝、旧文件手改后同步不覆盖）和 `SnapshotTests.test_undo_old_runtime_keys`（旧快照能还原原值）。

```python
def test_models_keep_order_and_exact_ids(self):
    from capy.model_catalog import model_options
    p = dict(self.valid, models=['b', 'main', 'b', 'b[1m]', 'c', 'd', 'e'], families={'opus':'alias'})
    self.assertEqual([x['model'] for x in model_options(p)], ['main','b','b[1m]','c','d','e'])
    self.init()
    self.assertEqual({p['name']:len(p['model_options']) for p in self.cc.catalog()['profiles']}, {'gpt':4,'glm':3,'kimi':3})
    for bad in ('x', [None], ['a b'], ['-flag']):
        with self.assertRaises(SwitchError):
            self.cc.profile_save('invalid', dict(self.valid, models=bad), create=True)
```

- [x] **1.2** 定向跑 `test_cc_switch.py`、`test_terminal_snapshot.py`，确认旧代码不支持列表及废弃规则。
- [x] **1.3** `validate_profile(data, *, stored=False)` 校验数组及每个 ID；旧文件读取才容许 `subagentModel`、`options.API_TIMEOUT_MS`。`model_options` 主模型在前、非空数组优先，否则按四族顺序去重。保留 `model_env_key` 对两个旧键的识别；`compile_env` 仅输出允许项，不把 `models` 编译进环境。
- [x] **1.4** `CCSwitch._read` 允许旧 v2；从原始数据提取固定警告字段名，`profile_edit` 给清理后的副本，保留原始版本和同步清单比较；`catalog` 使用统一列表。模板仅删指定两项。修订旧模板断言，保留未知字段、疑似密钥、并发写、同步与快照防护测试。
- [x] **1.5** 重跑 1.2 全绿，检查两个模板差异和旧快照恢复。

### Task 2：只读默认配置预览

**Files:** 新建 `src/capy/launch_preview.py`；修改 `src/capy/cc_launch.py`；测试 `tests/test_cc_launch.py`。

**Interfaces:** `cc_launch.native_preview(context) -> dict`，输入 `launch_context` 已读的 `_LaunchContext`，调用 `launch_preview.summarize(layers, extra, env, defaults, *, uncertain: bool) -> dict`。返回 `{source,model,host,effort}`；后三项均为 `{value: str|null, source: str, state: str}`。来源枚举 `local/project/user/env/args/settings/claude/mixed/unknown`；状态 `estimated/unknown/confirmed`，本任务不产出 confirmed。`source` 汇总已知来源，两个以上不同来源为 mixed，无明确值为 claude，不能安全推断为 unknown。

- [x] **2.1** 在 `CcLaunchTests` 加以下测试以及 `test_mixed_preview_hides_url_and_token`、`test_preview_respects_setting_sources`、`test_ambiguous_preview_is_unknown`。分别断言不同字段来自本地与全局时为 mixed、合法地址只留主机名；含用户信息、疑似密钥、非法值一律隐藏；禁用层不参与；互斥来源不猜；额外 settings、别名、显式参数和无模型也覆盖。

```python
def test_preview_does_not_override_launch(self):
    (self.claude/'settings.json').write_text('{"model":"model-a"}', encoding='utf8')
    (self.cwd/'.claude').mkdir(exist_ok=True)
    (self.cwd/'.claude/settings.local.json').write_text('{"enabledPlugins":{}}', encoding='utf8')
    with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR':str(self.claude)}, clear=True):
        ctx = cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[])
        item = cc_launch.native_preview(ctx)
        self.assertEqual(item['model'], dict(value='model-a', source='user', state='estimated'))
        self.assertIsNone(self.plan(None, context=ctx).model)
```

- [x] **2.2** 定向跑 `test_cc_launch.py`，确认缺少预览能力。
- [x] **2.3** 在 `summarize` 按生效层合并同名字段，顶层 `model/effortLevel`、`env.ANTHROPIC_MODEL/ANTHROPIC_BASE_URL/CLAUDE_CODE_EFFORT_LEVEL` 分别处理。启动参数明确指定的模型或档位优先；父环境、不同键或额外 settings 存在无法确定的竞争时只把有疑问的项标 unknown。识别项目仅有插件、空层和禁用层。别名保留为配置值但不解析成具体实际模型；读取不可靠不谎报来源。
- [x] **2.4** 模型复用 `validate_model`，档位限已有枚举，域名用 `urlsplit` 严格取 HTTP(S) hostname 并校验、脱敏，禁止用户信息、路径、查询、片段及异常原值外传。`native_preview` 只取已读快照，不重新读盘、不反写 `LaunchPlan`，不在输出里放 `context`。
- [x] **2.5** 重跑 `test_cc_launch.py`，比较预览前后同一上下文的计划与指纹相同。

### Task 3：仅会话选择与旧默认差异判断

**Files:** 修改 `src/capy/model_choices.py`；测试 `tests/test_model_choices.py`。

**Interfaces:** 保持 `resolve_choice(snapshot, root, sid, override=UNSET, *, project_key=UNSET) -> dict` 返回形状；新增 `session_choice(snapshot, sid) -> dict`、`legacy_change(snapshot, root, sid, *, first_ts=None, cutoff=None) -> dict|None`、`ChoiceStore.upgrade_cutoff() -> float|None`。差异返回 `{profile,model,ignored_model}`（旧目标，不含凭据）。仅存储记录可含 `confirmed: true`，外部输入禁止传此键及 `bound_profile`。

- [x] **3.1** 将历史夹具改为直接写隔离的旧 v2 原文而非调用新写接口，新增以下测试和 `test_cutoff_survives_restart`（重启值不变、损坏不重置）、`test_old_binding_does_not_revive`（旧绑定不匹配不能因回到默认复活）、`test_confirm_native_keeps_watermark`（空默认也落盘，迟到回填不覆盖）。

```python
def test_old_defaults_only_for_warning(self):
    from capy.model_choices import legacy_change
    s = self.store.snapshot()
    s['global'] = dict(mode='profile', profile='glm', model=None, bound_profile=None)
    self.assertIsNone(resolve_choice(s, self.root, 'old')['profile'])
    for ts in (None, 9, 10):
        self.assertEqual(legacy_change(s,self.root,'old',first_ts=ts,cutoff=10)['profile'],'glm')
    self.assertIsNone(legacy_change(s,self.root,'new',first_ts=11,cutoff=10))
```

- [x] **3.2** 定向跑 `test_model_choices.py`，验证旧解析仍自动选择 glm。
- [x] **3.3** 仅旧文件解析允许 inherit；把旧优先级封装为私有对照函数。新解析只读显式请求或 SID，回落 native；不跨绑定复用模型。`legacy_change` 对已确认记录、无差异或可信新外部 SID 返回 None；未确认时比对旧有效 Profile、模型覆盖和被忽略的绑定，包括固定 Profile 曾使用上层同名模型覆盖的情况。新建 `sid=None` 仅提供旧规则提示，不阻断。
- [x] **3.4** `ChoiceStore` 在存在旧默认时通过原有写锁与原子 JSON 写入独立 `data/session-choice-cutoff.json`，内容 `{version:1,ts:util.now_ts()}`；边界无效按未知处理。持久化保留原 global/projects；`set` 只写 session，写入确认标记，回填不覆盖已有值。提供 `public_choice(record) -> dict` 仅输出 mode/profile/model。旧默认不再占用删除引用，保留有效 SID 引用。跨进程冲突用两个不同 SID 测试。
- [x] **3.5** 重跑 `test_model_choices.py` 全绿，检查旧文件只读不变及版本冲突仍拒绝。

### Task 4：启动保护、升级确认和换 SID

**Files:** 修改 `src/capy/core.py`、`src/capy/hosted.py`；测试 `tests/test_model_execution.py`、`tests/test_hosted_races.py`、`tests/test_interactions.py`。

**Interfaces:** `Monitor.choice_change(snapshot, root, sid) -> dict|None` 封装任务 3，初始化时缓存边界；`Monitor.set_choice(..., *, launch_revision=UNSET, confirm=False)` 只允许明确配置写入确认，变更需验证目标候选启动版本。原 `Monitor.launch_revision(root,sid,revision,plan)` 继续签名。

- [x] **4.1** `ExecutionTests` 用隔离旧文件构造目标变化，`test_confirmation_before_side_effects` 断言发送、恢复托管、续跑与只改模型均为 409，未启动进程、未消费台账、未写偏好。加入以下回填用例及 `HostedRaceTests.test_clear_conflicting_sid_blocks_delivery`：目标已有不同选择，保留原偏好、标记需重托管、未写消息不交付。

```python
def test_naked_new_session_binds_default(self):
    from capy.session_preferences import UNSET
    s = self.mon._selection(str(self.root), None, UNSET, UNSET)
    self.assertEqual(s.binding['mode'], 'native')
    self.mon._finish_new_binding('future', s.binding)
    self.assertTrue(self.mon.choices.snapshot()['sessions']['future']['confirmed'])
```

- [x] **4.2** 定向跑 `test_model_execution.py`、`test_hosted_races.py`、`test_interactions.py`，确认新建缺绑定或旧目标仍可发。
- [x] **4.3** 只在可信、回填完成且无歧义的转录上用 `Session.first_ts`，未知保守比对。`_selection`、`set_choice` 和 `resume_interrupted` 在启动、写偏好或销记录前统一拦截；未确认只允许任务 5 的显式确认，核对选择版本、候选 Profile/连接及根目录。托管存活时禁止切换配置，保留同配置改主模型。新建未指定也生成 native 绑定，保存时仅传可写字段。旧测试夹具改为显式指定 alpha 等配置，保留发送、入队、交付及版本变化断言。
- [x] **4.4** `Hosted._maybe_switch_after_reset` 与 `_bind_choice` 延续最新绑定；真实换 SID 和首次初始化区分处理，目标选择不同或写失败时阻断交付，不覆盖目标。保留相同 SID 常规 init、未绑定追发、已交付任务与启动失败恢复。更新内部从记录构建请求处，不能传回 confirmed。
- [x] **4.5** 定向重跑新测试；依赖 API 的现有用例在 5.5 一起跑。验证同一 Profile 换模型不需重托管，旧版本、连接轮换不能交付。

### Task 5：API、CLI 与安全投影联通

**Files:** 修改 `src/capy/config_api.py`、`src/capy/http_api.py`、`src/capy/cc_switch_cli.py`、`src/capy/cli.py`、`src/capy/app.py`；测试 `tests/test_config_scopes.py`、`tests/test_management_api.py`、`tests/test_api_projection.py`、`tests/test_cc_switch_cli.py`、`tests/test_capy_cli.py`、`tests/smoke_installed.py`。

**Interfaces:** 使用任务 1–4。`GET /config/state?cwd=…` 的 `launch_options.native.preview` 和详情 `resolved.preview` 采用任务 2 结构；详情另带 `running_preview`（无托管为空）。`legacy_change` 是旧目标或 null；有差异的旧 SID 无常规 `launch_revision`，详情提供 `confirmation_options`，键 native 或 `profile:<名称>`，值含各自的 `launch_revision`、`default_model`、`model_options`、`issues`。`POST /config/choice` 仅 `scope:session`，升级确认另传 `confirm:true` 及所选候选 `launch_revision`。

- [x] **5.1** `ConfigScopeIntegrationTests` 增加下列断言及 `test_confirm_candidate_version`（旧连接版本拒绝、选默认成功、重启不重复），`ManagementAPITests` 校验新建、详情、SSE 不出现私密路径、密钥和 Hook；`CCSwitchCliTests` 对 `self.default('glm')` 断言非零且无 HTTP 和写入。

```python
def test_native_only_without_catalog(self):
    state = self.state(self.project)
    self.assertEqual(set(state['launch_options']), {'native'})
    candidate = state['launch_options']['native']
    self.assertTrue(candidate['launch_revision'])
    self.assertEqual(candidate['preview']['source'], 'claude')
```

- [x] **5.2** 定向跑 `test_config_scopes.py`、`test_cc_switch_cli.py`，确认原接口仍提供继承。
- [x] **5.3** `Projection.session`、`_state`、`_preview` 共用每次请求已读的启动上下文；不在全量列表对每个会话做磁盘预检。预览默认值与手选覆盖分开；托管实际回报优先，未确认不把预计域名当实测，旧进程需重托管时不挪用新环境。仅旧会话需确认才生成绑定真实 SID 的候选。`_set_choice` 验证确认、`set_model` 不得代确认；旧作用域写入与 inherit 参数明确拒绝。保留未绑定 SID 恢复、跨源检查、缺失 Profile 重选和版本错误及 SSE 通知。
- [x] **5.4** `default` 保留明确失败指引，不调用线上或离线写入；`status` 不再解析旧默认，`_env` 从指定 Profile 直接启动，不从旧项目选择附带模型。更新入口帮助和安装冒烟断言，原来依赖 default 的测试改用真实会话选择，保留隔离、临时设置清理和冲突断言。
- [x] **5.5** 定向跑任务 4、5 的全部 `test_*.py` 文件，确认绿灯。补同一模型 ID 通过两个不同连接启动、刷新后旧签名拒绝、未确认无法经 HTTP 续跑的集成用例。

### Task 6：会话选择、默认信息和升级确认

**Files:** 修改 `src/capy/templates/index.html` 的会话部分及 `tests/test_frontend_controls.js` 的会话夹具与用例。

**Interfaces:** 消费任务 5 字段。新增 `previewSourceLabel(preview) -> string`、`defaultPreviewHtml(preview, running, choice) -> string`、`confirmSessionChoice(key, value, model) -> Promise`；保留 `profileDraft`、`composerCcState`、`launchVersions` 原有面板隔离。

- [x] **6.1** 调整 `configState`、`launchDetail`、`seedLaunch` 为 native。增加以下断言以及「旧详情不回退默认摘要」「已确认运行值不污染默认项」「切换后不提交旧模型」「旧会话点使用默认也能确认」「新建成功后再开不沿用配置」；检查确认前发不出消息、旧候选版本失败后保留草稿。

```js
test('默认配置只读来源不生成层级选项', () => {
  const b = boot();
  assert.equal(b.run('previewSourceLabel({source:"local"})'), '默认（项目）');
  assert.equal(b.run('previewSourceLabel({source:"user"})'), '默认（全局）');
  assert.equal(b.run('previewSourceLabel({source:"mixed"})'), '默认（多来源）');
  assert.equal(b.run('previewSourceLabel({source:"claude"})'), '默认（Claude Code）');
});
```

- [x] **6.2** `node --test --test-name-pattern='默认|会话配置|新建|确认' tests/test_frontend_controls.js`，确认旧标签用例失败。
- [x] **6.3** `choiceOptions`、`configChoice`、`applyNewChoice`、`applySessionProfileDetail`、`bindProfile` 统一默认 native；已保存缺失项保留不可用提示。新建只在提交成功且草稿版本匹配后重置下一次选择；旧 SID 成功保存才换显示。主模型标签展示真实 ID，默认提示不写入选择值。用可点开、键盘可达的摘要分别显示预计/运行中、模型/域名/思考及来源，不确定显示「启动后确认」。（模型选择与默认标签后由 2027-01-02 调整取代，见文末。）
- [x] **6.4** 新建旧规则提示与旧会话确认分开；后者独立选择候选和可选主模型并显式确认，不靠触发下拉 onchange。正常保存和发送继续使用对应详情版本；迟到请求、重托管和后退导航不混用版本。窄屏保持发送区单行，点击可读全值。
- [x] **6.5** 重跑 6.2，预期 `fail 0`；和任务 7 串行处理同一模板及测试。

### Task 7：全局三页签与项目设置

**Files:** 修改 `src/capy/templates/index.html` 的管理页、样式和 `tests/test_frontend_controls.js` 的管理用例。

**Interfaces:** `bindConfig` 的面板态加 `tab`（`profiles/connections/claude`），`renderConfig(c)` 仅渲染当前范围，`profileCopy(content) -> object` 返回 `{kind:'profile',content}`，不保留原名称、版本或密钥。

- [x] **7.1** 增加以下测试和「全局三页签只呈现当前内容」「项目切目录迟到响应不能跨范围写」「复制换连接使用创建语义」「模型映射和高级选项默认折叠」；保留原生操作预览、取消与错误可见性断言。

```js
test('配置复制不继承编辑身份', () => {
  const b = boot();
  const copy = b.run('profileCopy({connection:"default",model:"a",models:["b"]})');
  assert.equal(copy.name, undefined); assert.equal(copy.revision, undefined);
  assert.equal(copy.content.models[0], 'b');
});
```

- [x] **7.2** `node --test --test-name-pattern='配置|模型|连接|模板' tests/test_frontend_controls.js`，确认缺少复制、旧表单和页面不符。
- [x] **7.3** `ccHtml`、`renderProfiles`、`renderConfig` 移除旧默认表单与事件，区分「项目配置」「全局配置」。全局页分别展示模型配置、连接、Claude 设置；未初始化直达连接。项目只展示本地/共享，多个目录才出现目录选择，切换后旧响应和操作失效。按目标范围收起模板、快照、诊断，保留错误和共享警告、绑定预览票据的真实路径。
- [x] **7.4** `catalogHtml`、`modelForm` 提供新增、编辑、复制、删除、同步，列表显示去重数。编辑读取原始可选列表，逐行去空行，空列表不回填；无废弃字段，折叠四族和四项中文运行参数。所有文本与属性转义，连接表单不回填凭据。
- [x] **7.5** `node --test tests/test_frontend_controls.js`，预期 `fail 0`；检查现有发送、审批、模板和键盘交互没有退化。

### Task 8：集中联调与使用说明

**Files:** 修改 `README.md`、`CLAUDE.md`、本计划；补 `tests/test_config_scopes.py` 的串联验收。主控在 1–7 全部合入工作区后独占这些文件。

**Interfaces:** 使用 `ConfigScopeIntegrationTests.state(path)`、`self.request(route,payload)` 和隔离 HTTP 服务。复用现有网页和 `tests/fake_claude.py`，禁止真实调用。

- [x] **8.1** 先用旧版服务重现或对照原行为，增加 `test_preview_and_selection_leave_settings_unchanged`，对用户和项目设置文件逐字节断言以下往返：

```python
before = (self.user.read_bytes(), self.local.read_bytes())
s = self.state(self.project)
result = self.request('choice', dict(scope='session', sid='one', revision=s['revision'], choice={'mode':'native'}))
self.assertEqual(result['detail']['choice']['mode'], 'native')
self.assertIn('preview', result['detail']['resolved'])
self.assertEqual(before, (self.user.read_bytes(), self.local.read_bytes()))
```

- [x] **8.2** `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py' -v` 与 `node --test tests/test_frontend_controls.js` 集中执行，期望 Python `OK`、Node `fail 0`。逐项修复联调差异后复跑；如有环境原因跳过，记录原始错误及范围。
- [x] **8.3** 用隔离 HTTP 服务真渲染 `/`、`/profiles` 和项目路由，断言 HTTP 200，无 Jinja 解析错误。用本地浏览器在 1280×800 与 375×812 验证默认摘要、项目混合来源、启动后确认、确认旧会话、复制换连接、共享警告及页面无横向溢出；不接触真实服务。安装冒烟用 `uv run python tests/smoke_installed.py --python <已安装本次 wheel 的隔离解释器>`，期望退出码 0。（「启动配置详情」与「启动后确认」已由 2027-01-02 调整移除，见文末。）
- [x] **8.4** 更新用户文档、API 与维护约定：默认含义、升级确认、`models`、两项废弃、`capy default` 退役、`env` 与快照区别；本计划记录偏差和验证结果。执行 `git diff --check`、`git status --short`，预期无空白错误，用户既有改动保持原状；未授权不提交或重启服务。

## 实施记录与偏差

- 实施分支 `2026-12-27-session-profiles`，基于 `25afb36`。任务 1、2、3–4、6–7 文件隔离并行，任务 5 与 8 由主控集成；集中审查和回归，不逐项提交。用户原有 `util.py`、`test_util.py` 不纳入本次改动。
- 按原模板及完整 ID 去重，Kimi 有三个不同 ID：`kimi-k3.1-pro[1m]`、`kimi-k3`、`kimi-k2.7-code`。修正了原稿中误写的 2，不调整映射。保留同名跨平台配置和自定义 ID，未添加虚构供应商连接。
- 审查发现 `Session.first_ts` 不能证明转录首行有效，因此额外修改 `session.py`，持久化身份匹配、带时区的首行时间。旧缓存无此证据、首行损坏或 SID 不符时保守比对；确有旧目标差异才要求确认。此机制不验证已被人为改写的转录真伪。
- 预览在列表和失败路径也校验 CLI 模型名。原生快照同时写入同值 `model` 和 `env.ANTHROPIC_MODEL` 时按同一值展示，互相矛盾曾标未知（2027-01-02 已改为按 Claude Code 实际优先级解析，见文末）。升级候选共用单次目录读取。在线切模型、切思考及成功执行托管 Fast 开启命令后清除对应已过时的确认信息，等待 CLI 更新；运行中未报告的接口不伪装成实际值。
- 增加中文 README 的更新，修正独立执行 CLI 测试时延迟导入捕获旧 mock 的夹具问题。自建测试项目与用户配置分目录，避免重叠导致预览按设计保守隐藏。
- 浏览器：系统 Chrome 与 Edge 自动化启动报 `DevTools remote debugging requires a non-default data directory`，改用本地 Playwright Chromium Headless Shell 1259。1280×800 和 375×812 均通过：隔离 HTTP 实际渲染首页、项目、全局配置、新建及已有会话；共享警示、复制后换连接、混合来源和仅有全局接口、键盘展开、未知模型、窄屏旧会话确认及页面宽度检查。未使用真实配置或调用模型。
- 离线构建 wheel，以独立环境执行 `tests/smoke_installed.py`，输出「安装隔离冒烟通过」。前端 `node --test tests/test_frontend_controls.js`：311 项通过，0 失败。
- 最终 Python 全量：`Ran 1107 tests in 147.612s`，`OK (skipped=3)`，3 项为 `test_capy_storage` 的 POSIX 权限专用用例（`POSIX mode 验证；Windows 走 ACL`）。两个模拟子进程分别核对同名模型与独立连接的地址/凭据配对、临时配置清理；未连接真实模型平台。最终 `git diff --check` 通过，原有两个文件的差异校验值与开工前一致。
- 2027-01-02 按用户要求恢复旧版会话模型选择：`model_options` 改回按 `families` 生成「系列: 模型 ID」选项（相同 ID 的不同系列分别列出），移除 384f3d2 引入的 `models` 候选字段（已存文件读取时忽略、重新保存移除，新增/编辑拒绝）；默认模型未知时改回「默认（由 Claude 决定）」，来源未知显示「默认（未知）」，不再显示「启动后确认」。
- 2027-01-02 启动预览按本机 Claude CLI 实测优先级解析默认模型、接口域名和思考档位：`--model`/`--effort` 参数 > 设置层 `env`（local > project > user，额外 `--settings` 最高，空值也遮蔽父环境） > 父进程环境变量 > 设置顶层 `model`/`effortLevel`。修复全局顶层 `model` 与项目本地 `env.ANTHROPIC_MODEL` 不同导致预览标未知的问题；仅文件读取失败等无法核验场景保留未知。
