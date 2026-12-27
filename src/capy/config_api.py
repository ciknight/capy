"""配置 HTTP 边界及会话展示。只使用目录摘要和选择快照，不返回启动对象。"""
from pathlib import Path

from . import cc_launch, commands, config, environment_edits, native_settings, terminal_snapshot
from .cc_switch import SwitchError
from .model_choices import resolve_choice
from .session_preferences import UNSET, default_project_key, validate_model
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
    """只接受实际登记的 cwd；仅项目选择允许使用归并根，不能据此扩大原生写入范围。"""
    _require(_text(cwd) and Path(cwd).is_absolute(), "目标目录无效")
    with mon.lock:
        pmap = mon.project_map()
        registered = {s.cwd for s in mon.sessions.values() if s.cwd}
        registered.update(h.cwd for h in mon.hosted.values() if getattr(h, "cwd", None))
    if allow_root:
        registered.update(pmap.values())
    _require(cwd in registered and Path(cwd).is_dir(), "目标目录不属于已监控项目")
    return cc_launch.project_root_cwd(mon, cwd, roots=cc_launch.normalized_project_map(pmap))


def _choice(record):
    return {"mode": "inherit", "profile": None, "model": None, **(record or {})}


class Projection:
    """每批在 Monitor 锁外读取一次；列表内只做纯解析，缺失配置也不回退到其他模型。"""
    def __init__(self, mon, *, bundles=None):
        self.mon = mon
        self._keys = {}
        self._projects = {}
        self.issues = []
        try:
            self.snapshot = mon.choices.snapshot()
        except (SwitchError, ValueError, OSError):
            self.snapshot = None
            self.issues.append("模型选择不可读")
        try:
            self.catalog = mon.cc_switch.catalog(bundles=bundles) if bundles is not None else mon.cc_switch.catalog()
        except (SwitchError, ValueError, OSError):
            self.catalog = {"state": "invalid", "profiles": [], "connections": [], "issues": ["模型目录不可读"]}
        self.profiles = {p["name"]: p for p in self.catalog["profiles"]}
        self.issues.extend(self.catalog.get("issues", []))
        self.revision = self.snapshot["revision"] if self.snapshot else None
        self.arg_issues = []
        try:
            self.cli_model, self.cli_effort = cc_launch.launch_defaults(mon.claude_args)
        except SwitchError as exc:
            self.cli_model = self.cli_effort = None
            self.arg_issues.append(exc.message)

    def _key(self, root):
        if root not in self._keys:
            self._keys[root] = default_project_key(root) if root else None
        return self._keys[root]

    def project_choice(self, root):
        if root not in self._projects:
            record = self.snapshot['projects'].get(self._key(root)) if root and self.snapshot else None
            self._projects[root] = _choice(record)
        return self._projects[root]

    def resolved(self, root, sid=None, override=UNSET):
        if self.snapshot is None:
            return {"mode": None, "profile": None, "source": None, "model": None,
                    "model_source": None, "ignored_model": False, "default_model": None,
                    "default_effort": None, "model_options": [], "issues": list(self.issues)}
        selected = resolve_choice(self.snapshot, root, sid, override, project_key=self._key(root))
        name = selected["profile"]
        profile = self.profiles.get(name, {})
        missing = bool(name and not profile)
        # 默认选项不含会话单独指定的模型；仍按同一绑定规则解析项目/全局模型。
        base = selected
        if sid and selected["model_source"] == "session":
            record = self.snapshot["sessions"][sid]
            without_model = {**self.snapshot, "sessions": {sid: {**record, "model": None}}}
            base = resolve_choice(without_model, root, sid, project_key=self._key(root))
        model = None if missing else base["model"] or profile.get("default_model") or self.cli_model
        effort = None if missing else profile.get("default_effort") or self.cli_effort
        return {**selected, "default_model": model, "default_effort": effort,
                "model_options": profile.get("model_options", []),
                "issues": ["所选模型配置不存在或不可用"] if missing else list(self.arg_issues)}

    def _preview(self, cwd, root, sid, resolved, **kwargs):
        if not self.snapshot or resolved['issues']:
            return None
        try:
            plan = cc_launch.resolve_launch(self.mon.cc_switch, cwd=cwd, choice=resolved,
                                            args=self.mon.claude_args, **kwargs)
            if plan.profile and self.profiles[plan.profile]['bundle_revision'] != sign_version(
                    'bundle', plan.bundle_fingerprint):
                raise SwitchError(409, '模型目录已变化，请刷新后重试')
            if not sid:
                resolved.update(default_model=plan.model, default_effort=plan.effort)
            return self.mon.launch_revision(root, sid, self.revision, plan)
        except SwitchError as exc:
            resolved['issues'].append(exc.message)
            return None

    def session(self, sid, root, *, detail=False, cwd=None):
        snapshot = self.snapshot or {}
        choice = _choice(snapshot.get("sessions", {}).get(sid))
        try:
            project = self.project_choice(root)
            resolved = self.resolved(root, sid)
            inherited = self.resolved(root) if detail else None
        except (OSError, RuntimeError, ValueError):
            # 一条历史会话的 cwd 无法归一化时，不影响整个列表，也不猜继承值。
            project = _choice(None)
            resolved = {"mode": None, "profile": None, "source": None, "model": None,
                        "model_source": None, "ignored_model": False, "default_model": None,
                        "default_effort": None, "model_options": [], "issues": ["项目路径不可用"]}
            inherited = resolved
        name = resolved["profile"]
        profile = self.profiles.get(name, {})
        h = self.mon.hosted_by_sid.get(sid)
        if h and not h.alive():
            h = None
        model = resolved["default_model"]
        effort = resolved["default_effort"]
        known = effort is not None
        running_model = (getattr(h, "process_model", None) or getattr(h, "applied_model", None)
                         or getattr(h, "init_model", None))
        # 进程上报仅用于运行态，不把最近一次回复误认作下一次启动配置。
        if (h and resolved["mode"] == "native" and not resolved["model"]
                and not getattr(h, "needs_rehost", False) and not getattr(h, "profile", None)):
            model = model or running_model
        if (h and resolved["mode"] == "native" and not self.mon.efforts.get(sid)
                and getattr(h, "applied_effort_known", False)):
            effort, known = h.applied_effort, True
        result = {"choice": choice, "resolved": resolved, "revision": self.revision,
                  "running_profile": getattr(h, "profile", None),
                  "needs_rehost": bool(getattr(h, "needs_rehost", False)),
                  "selected_model": choice["model"], "selected_profile": choice["profile"],
                  "effective_profile": name, "effective_profile_missing": bool(name and not profile),
                  "project_profile": project["profile"], "project_model": project["model"],
                  "active_model": running_model or (None if name and not profile else resolved["model"] or model)}
        if detail:
            if sid in self.mon.unbound_sids:
                resolved['issues'].append('会话配置未绑定，请重新选择会话配置，不要重发首条消息')
            token = self._preview(cwd, root, sid, resolved) if cwd else None
            result.update(default_profile=inherited['profile'], inherited_resolved=inherited,
                          launch_revision=token,
                          launch_warnings=getattr(h, 'launch_warnings', []),
                          profile_default_model=profile.get("default_model"),
                          profile_effort=profile.get("default_effort"),
                          default_model=model, default_effort=effort,
                          default_effort_known=known, effort=self.mon.efforts.get(sid))
        return result


def _state(mon, cwd):
    root = _project(mon, cwd, allow_root=True) if cwd is not None else None
    bundles = {}
    view = Projection(mon, bundles=bundles)
    snapshot = view.snapshot or {}
    cc = mon.cc_switch
    layers = native_settings.read_layers(cc.claude_dir, cwd)
    environment = environment_edits.environment_view(cc, cwd, layers=layers)
    snapshots = {scope: terminal_snapshot.snapshot_view(cc, cwd, scope, bundles=bundles, layers=layers)
                 for scope in (("user", "local") if cwd else ("user",))}
    candidates = {'inherit': UNSET}
    if cwd:
        candidates['native'] = {'mode': 'native'}
        candidates.update({'profile:' + name: {'mode': 'profile', 'profile': name} for name in bundles})
    options = {}
    try:
        context = cc_launch.launch_context(cc, cwd=cwd, args=mon.claude_args, layers=layers)
    except SwitchError as exc:
        context = None
        view.arg_issues = [exc.message]
    for key, override in candidates.items():
        item = view.resolved(root, override=override)
        item['launch_revision'] = view._preview(cwd, root, None, item, context=context,
                                                bundle=bundles.get(item['profile']))
        options[key] = item
    resolved = options['inherit']
    issues = view.issues + environment.get('issues', []) + resolved['issues']
    return {"catalog": view.catalog, "revision": view.revision, "root": root, "cwd": cwd,
            "launch_options": options,
            "config_root": config.config_root_fingerprint(cc.claude_dir),
            "global_choice": _choice(snapshot.get("global")),
            "project_choice": view.project_choice(root),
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
    _fields(body, ("scope", "choice", "revision"), ("cwd", "sid", "config_root", "root"))
    _require('root' not in body or body['scope'] == 'project')
    if 'config_root' in body and body['config_root'] != config.config_root_fingerprint(mon.cc_switch.claude_dir):
        raise SwitchError(409, '配置根不匹配')
    scope, choice = body["scope"], body["choice"]
    _fields(choice, ("mode",), ("profile", "model"))
    _require(body["revision"] is not None)
    if scope == "project":
        _require("sid" not in body)
        key = _project(mon, body.get("cwd"), allow_root=True)
        if (('root' in body and body['root'] != key) or
                ('config_root' in body and body['cwd'] != key)):
            raise SwitchError(409, '项目归并范围已变化，请刷新后重试')
    elif scope == "session":
        _require("cwd" not in body and _text(body.get("sid")))
        key = body["sid"]
    else:
        _require(scope == "global" and "cwd" not in body and "sid" not in body)
        key = ""
    code, result = mon.set_choice(scope, key, choice, body['revision'], launch_revision=launch_revision)
    if code == 200:
        if scope == 'session':
            with mon.lock:
                h, sess = mon.hosted_by_sid.get(key), mon.by_sid(key)
                cwd = h.cwd if h and h.alive() else getattr(sess, 'cwd', None)
            root = cc_launch.project_root_cwd(mon, cwd)
            detail = Projection(mon).session(key, root, detail=True, cwd=cwd)
            result['detail'] = dict(detail, id=key)
        if result.get('changed', True):
            mon.emit(None, "config_changed", {"scope": scope, "cwd": body.get("cwd")}, transient=True)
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
        record = _choice(snapshot["sessions"].get(sid))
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
