"""配置 HTTP 边界及会话展示。只使用目录摘要和选择快照，不返回启动对象。"""
from pathlib import Path

from . import cc_launch, commands, config, environment_edits, native_settings, terminal_snapshot
from .cc_switch import SwitchError
from .launch_preview import safe_model
from .model_choices import public_choice, resolve_choice, session_choice
from .session_preferences import EFFORT_LEVELS, UNSET, validate_model
from .settings_write import sign_version


def _require(condition, message="配置请求字段无效"):
    if not condition:
        raise SwitchError(400, message)


def _fields(body, required, optional=()):
    _require(isinstance(body, dict) and set(required) <= body.keys()
             and not (body.keys() - set(required) - set(optional)))


def _text(value):
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def _project(mon, cwd, *, allow_root=False):
    """只接受实际登记的 cwd；预览允许使用归并根，不能据此扩大原生写入范围。"""
    _require(_text(cwd) and Path(cwd).is_absolute(), "目标目录无效")
    with mon.lock:
        pmap = mon.project_map()
        registered = {s.cwd for s in mon.sessions.values() if s.cwd}
        registered.update(h.cwd for h in mon.hosted.values() if getattr(h, "cwd", None))
    if allow_root:
        registered.update(pmap.values())
    _require(cwd in registered and Path(cwd).is_dir(), "目标目录不属于已监控项目")
    return cc_launch.project_root_cwd(mon, cwd, roots=cc_launch.normalized_project_map(pmap))


def _running_preview(host):
    """只投影进程上报的字段，不把下一次启动的接口当作运行中接口。"""
    if not host:
        return None
    model = safe_model(getattr(host, 'applied_model', None) or getattr(host, 'init_model', None))
    effort = getattr(host, 'applied_effort', None)
    known = getattr(host, 'applied_effort_known', False) and (effort is None or effort in EFFORT_LEVELS)

    def reported(value, confirmed):
        return dict(value=value if confirmed else None, source='claude' if confirmed else 'unknown',
                    state='confirmed' if confirmed else 'unknown')

    return dict(source='claude', model=reported(model, bool(model)), effort=reported(effort, known),
                host=reported(None, False))


class Projection:
    """每批在 Monitor 锁外读取一次；列表只做纯解析，缺失配置不回退。"""
    def __init__(self, mon, *, bundles=None):
        self.mon = mon
        self.issues = []
        try:
            self.snapshot = mon.choices.snapshot()
        except (SwitchError, ValueError, OSError):
            self.snapshot = None
            self.issues.append('模型选择不可读')
        self.revision = self.snapshot['revision'] if self.snapshot else None
        self.arg_issues = []
        try:
            model, self.cli_effort = cc_launch.launch_defaults(mon.claude_args)
            self.cli_model = safe_model(model)
        except SwitchError as exc:
            self.cli_model = self.cli_effort = None
            self.arg_issues.append(exc.message)

        self.catalog = None
        if bundles is not None:
            self._load_catalog(bundles)

    def _load_catalog(self, bundles):
        # 列表复用缓存的公开信息；只有需要生成所有候选时才一次读取私有连接。
        try:
            self.catalog = self.mon.cc_switch.catalog(bundles=bundles)
        except (SwitchError, ValueError, OSError):
            self.catalog = {'state': 'invalid', 'profiles': [], 'connections': [], 'issues': ['模型目录不可读']}
        self.profiles = {p['name']: p for p in self.catalog['profiles']}
        self.issues.extend(self.catalog.get('issues', []))

    def resolved(self, root, sid=None, override=UNSET):
        if self.snapshot is None:
            return dict(mode=None, profile=None, source=None, model=None, model_source=None, ignored_model=False,
                        default_model=None, default_effort=None, model_options=[], issues=list(self.issues))
        selected = resolve_choice(self.snapshot, root, sid, override)
        name = selected['profile']
        profile = self.profiles.get(name, {})
        missing = bool(name and not profile)
        return dict(selected, default_model=None if missing else profile.get('default_model') or self.cli_model,
                    default_effort=None if missing else profile.get('default_effort') or self.cli_effort,
                    model_options=profile.get('model_options', []),
                    issues=['所选模型配置不存在或不可用'] if missing else list(self.arg_issues))

    def _preview(self, cwd, root, sid, resolved, context, *, bundle=UNSET):
        if not self.snapshot or resolved['issues'] or context is None:
            return None
        try:
            plan = cc_launch.resolve_launch(self.mon.cc_switch, cwd=cwd, choice=resolved,
                                            args=self.mon.claude_args, context=context, bundle=bundle)
            if plan.profile:
                if self.profiles[plan.profile]['bundle_revision'] != sign_version('bundle', plan.bundle_fingerprint):
                    raise SwitchError(409, '模型目录已变化，请刷新后重试')
            else:
                # 预计值只用于显示，不写入启动计划或作为模型覆盖提交。
                summary = resolved['preview'] = cc_launch.native_preview(context)
                resolved['default_model'] = summary['model']['value']
                resolved['default_effort'] = summary['effort']['value']
            return self.mon.launch_revision(root, sid, self.revision, plan)
        except SwitchError as exc:
            resolved['issues'].append(exc.message)
            return None

    def context(self, cwd, layers=None):
        try:
            return cc_launch.launch_context(self.mon.cc_switch, cwd=cwd, args=self.mon.claude_args, layers=layers)
        except SwitchError as exc:
            self.arg_issues = [exc.message]
            return None

    def candidates(self, cwd, root, sid, context, *, bundles=None):
        choices = {'native': {'mode': 'native'}}
        if cwd:
            choices.update({'profile:' + name: {'mode': 'profile', 'profile': name} for name in self.profiles})
        options = {}
        for key, choice in choices.items():
            item = self.resolved(root, sid, choice)
            bundle = bundles.get(item['profile']) if bundles is not None else UNSET
            item['launch_revision'] = self._preview(cwd, root, sid, item, context, bundle=bundle)
            options[key] = item
        return options

    def session(self, sid, root, *, detail=False, cwd=None):
        snapshot = self.snapshot
        choice = public_choice(session_choice(snapshot, sid)) if snapshot else None
        # 全量列表（含 full=1）不逐会话读文件；只有单会话详情传入 cwd。
        change = self.mon.choice_change(snapshot, root, sid) if detail and snapshot and cwd else None
        bundles = {} if change else None
        if self.catalog is None or change:
            self._load_catalog(bundles)
        context = self.context(cwd) if detail and cwd and snapshot else None
        resolved = self.resolved(root, sid)
        name = resolved['profile']
        profile = self.profiles.get(name, {})
        h = self.mon.hosted_by_sid.get(sid)
        if h and not h.alive():
            h = None
        running_model = None
        if h:
            running_model = safe_model(getattr(h, 'applied_model', None) or getattr(h, 'process_model', None)
                                       or getattr(h, 'init_model', None))
        result = dict(choice=choice, resolved=resolved, revision=self.revision,
                      running_profile=getattr(h, 'profile', None), needs_rehost=bool(getattr(h, 'needs_rehost', False)),
                      selected_model=choice and choice['model'], selected_profile=choice and choice['profile'],
                      effective_profile=name, effective_profile_missing=bool(name and not profile))
        if detail:
            if sid in self.mon.unbound_sids:
                resolved['issues'].append('会话配置未绑定，请重新选择会话配置，不要重发首条消息')
            token = self._preview(cwd, root, sid, resolved, context, bundle=bundles.get(name) if change else UNSET)
            if change:
                token = None
                result['confirmation_options'] = self.candidates(cwd, root, sid, context, bundles=bundles)
            result.update(legacy_change=change, launch_revision=token, running_preview=_running_preview(h),
                          launch_warnings=getattr(h, 'launch_warnings', []),
                          profile_default_model=profile.get('default_model'), profile_effort=profile.get('default_effort'),
                          default_model=resolved['default_model'], default_effort=resolved['default_effort'],
                          default_effort_known=resolved['default_effort'] is not None, effort=self.mon.efforts.get(sid))
        result['active_model'] = running_model or (None if name and not profile else resolved['model'] or resolved['default_model'])
        return result


def _state(mon, cwd):
    root = _project(mon, cwd, allow_root=True) if cwd is not None else None
    bundles = {}
    view = Projection(mon, bundles=bundles)
    cc = mon.cc_switch
    layers = native_settings.read_layers(cc.claude_dir, cwd)
    environment = environment_edits.environment_view(cc, cwd, layers=layers)
    snapshots = {scope: terminal_snapshot.snapshot_view(cc, cwd, scope, bundles=bundles, layers=layers)
                 for scope in (("user", "local") if cwd else ("user",))}
    context = view.context(cwd, layers)
    options = view.candidates(cwd, root, None, context, bundles=bundles)
    resolved = options['native']
    change = mon.choice_change(view.snapshot, root, None) if view.snapshot and cwd else None
    issues = view.issues + environment.get('issues', []) + resolved['issues']
    return {"catalog": view.catalog, "revision": view.revision, "root": root, "cwd": cwd,
            "launch_options": options,
            "config_root": config.config_root_fingerprint(cc.claude_dir),
            "legacy_change": change,
            "resolved": resolved, "environment": environment, "snapshots": snapshots,
            "issues": list(dict.fromkeys(issues))}


def get(mon, action, query):
    if action == "state":
        _fields(query, (), ("cwd",))
        return _state(mon, query.get("cwd"))
    if action == "profile":
        _fields(query, ("name",))
        _require(_text(query["name"]))
        return mon.cc_switch.profile_edit(query["name"])
    if action == "template":
        _fields(query, ())
        return environment_edits.template_get(mon.cc_switch)
    if action == "user-settings":
        _fields(query, ())
        return environment_edits.user_settings_get(mon.cc_switch)
    raise SwitchError(404, "配置接口不存在")


def _invalidate(mon, scope, cwd=None, profiles=None):
    if scope == "profiles":
        affected = mon.mark_affected_hosted(profiles)
    else:
        # 原生文件可能由同一工作树的多个 cwd 共用；不要只清通知来源的命令缓存。
        commands.invalidate_commands(mon.cc_switch.claude_dir)
        target = cwd
        if cwd:
            try:
                target = str(native_settings.project_dir(cwd))
            except SwitchError:
                pass  # CLI 通知到达时目录可能已经移除，仍按原路径失效。
        affected = (mon.mark_hosted_for_cwd(target) if target else mon.mark_affected_hosted(all_hosted=True))
    mon.emit(None, "config_changed", {"scope": scope, "cwd": cwd}, transient=True)
    return {"ok": True, "affected_hosted": affected}


def _notify(mon, body):
    _fields(body, ("scope", "config_root"), ("profiles", "cwd"))
    fingerprint = body["config_root"]
    _require(_text(fingerprint) and len(fingerprint) == 64 and all(c in "0123456789abcdef" for c in fingerprint))
    if fingerprint != config.config_root_fingerprint(mon.cc_switch.claude_dir):
        raise SwitchError(409, "配置根不匹配")
    scope = body["scope"]
    if scope == "local":
        _require("profiles" not in body and _text(body.get("cwd")) and Path(body["cwd"]).is_absolute())
        return _invalidate(mon, scope, body["cwd"])
    if scope == "profiles":
        names = body.get("profiles")
        _require("cwd" not in body and (names is None or (isinstance(names, list) and all(map(_text, names)))))
        return _invalidate(mon, scope, profiles=set(names) if names is not None else None)
    _require(scope == "global" and "profiles" not in body and "cwd" not in body)
    return _invalidate(mon, scope)


def _set_choice(mon, body, *, launch_revision=UNSET):
    if isinstance(body, dict) and body.get('scope') in ('global', 'project'):
        raise SwitchError(409, '已停用项目和全局默认配置，请刷新页面后在会话中选择')
    _fields(body, ('scope', 'sid', 'choice', 'revision'), ('confirm', 'launch_revision'))
    scope, key, choice = body['scope'], body['sid'], body['choice']
    _require(scope == 'session' and _text(key) and body['revision'] is not None)
    _fields(choice, ('mode',), ('profile', 'model'))
    _require(choice['mode'] != 'inherit', '已停用继承，请刷新页面后重新选择配置')
    confirm = body.get('confirm', False)
    _require(type(confirm) is bool and confirm == ('launch_revision' in body))
    if confirm:
        launch_revision = body['launch_revision']
        _require(_text(launch_revision))
    code, result = mon.set_choice(scope, key, choice, body['revision'], launch_revision=launch_revision, confirm=confirm)
    if code == 200:
        with mon.lock:
            h, sess = mon.hosted_by_sid.get(key), mon.by_sid(key)
            cwd = h.cwd if h and h.alive() else getattr(sess, 'cwd', None)
        root = cc_launch.project_root_cwd(mon, cwd)
        detail = Projection(mon).session(key, root, detail=True, cwd=cwd)
        result['detail'] = dict(detail, id=key)
        if result.get('changed', True):
            mon.emit(None, 'config_changed', {'scope': scope, 'cwd': None}, transient=True)
    return code, result


def set_model(mon, sid, model, revision=UNSET, launch_revision=UNSET):
    """仅修改会话模型，同时校验用户所见版本和读取到写入间的并发修改。"""
    try:
        model = validate_model(model)
        _, error = mon._preference_target(sid)
        if error:
            return error
        snapshot = mon.choices.snapshot()
        if revision is not UNSET and revision != snapshot['revision']:
            raise SwitchError(409, '模型选择已变化，请刷新后重新选择')
        record = session_choice(snapshot, sid)
        choice = {"mode": record["mode"], "profile": record["profile"], "model": model}
        code, result = _set_choice(mon, {"scope": "session", "sid": sid, "choice": choice,
                                         "revision": snapshot["revision"]}, launch_revision=launch_revision)
        if code == 200:
            result["selected_model"] = model
        return code, result
    except SwitchError as exc:
        return exc.code, {"error": exc.message}
    except ValueError:
        return 400, {"error": "模型无效"}


def _native(mon, action, body):
    _fields(body, ("operation",), ("cwd", "ticket"))
    operation = body["operation"]
    _require(isinstance(operation, dict))
    scope, cwd = operation.get("scope"), body.get("cwd")
    if "cwd" in body:
        _project(mon, cwd)
    else:
        _require(scope == "user", "缺省 cwd")
    if "ticket" in body:
        _require(_text(body["ticket"]))
    change = environment_edits.environment_change if action == "environment" else terminal_snapshot.snapshot_change
    result = change(mon.cc_switch, cwd, operation, ticket=body.get("ticket"))
    if "ticket" in body and result["changed"]:
        _invalidate(mon, scope, None if scope == "user" else cwd)
    return result


def post(mon, action, body):
    cc = mon.cc_switch
    if action == "choice":
        return _set_choice(mon, body)
    if action == "invalidate":
        return 200, _notify(mon, body)
    if action in ("environment", "snapshot"):
        return 200, _native(mon, action, body)
    if action == "template":
        _fields(body, ("content", "revision"))
        _require(body["revision"] is not None)
        environment_edits.template_save(cc, body["content"], body["revision"])
        mon.emit(None, "config_changed", {"scope": "template", "cwd": None}, transient=True)
        return 200, {"ok": True}
    if action == "user-settings":
        _fields(body, ("text", "revision"))
        _require(body["revision"] is not None)
        result = environment_edits.user_settings_save(cc, body["text"], body["revision"])
        if result["changed"]:
            _invalidate(mon, "user")
        return 200, {"ok": True, **result}
    affected = None
    if action == "init":
        _fields(body, ("url", "token"))
        cc.init(body["token"], body["url"])
    elif action == "connection":
        _fields(body, ("name", "url", "token"), ("revision",))
        cc.connection_save(body["name"], body["url"], body["token"], revision=body.get("revision"))
        affected = {p["name"] for p in cc.catalog()["profiles"] if p["connection"] == body["name"]}
    elif action == "profile":
        _fields(body, ("name", "content", "create"), ("revision",))
        _require(type(body["create"]) is bool and (body["create"] or body.get("revision") is not None))
        cc.profile_save(body["name"], body["content"], create=body["create"], revision=body.get("revision"))
        affected = {body["name"]}
    elif action == "delete":
        _fields(body, ("kind", "name", "revision"))
        _require(body["kind"] in ("profile", "connection") and body["revision"] is not None)
        cc.delete(body["kind"], body["name"], body["revision"])
        affected = {body["name"]} if body["kind"] == "profile" else set()
    elif action == "sync":
        _fields(body, ())
        result = cc.sync()
        if isinstance(result, dict) and "changed" in result:
            affected = set(result["changed"])
    else:
        raise SwitchError(404, "配置接口不存在")
    return 200, _invalidate(mon, "profiles", profiles=affected)
