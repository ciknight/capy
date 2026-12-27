"""Capy 命令模式：模型选择、终端快照与原生环境分离。"""
import argparse
import getpass
from importlib.metadata import version
import http.client
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

from . import cc_launch, config, util
from .cc_switch import CCSwitch, SwitchError, _read_snapshot

DEFAULT_SERVER_URL = "http://127.0.0.1:8765"


def _new_cc_switch():
    return CCSwitch(config.CLAUDE_DIR)


def _parser():
    ap = argparse.ArgumentParser(prog="capy", description="Capy 配置管理")
    ap.add_argument("--version", action="version", version="capy " + version("capy"))
    ap.add_argument("--url", default=None, help="运行中的本机 Capy 服务地址")
    sub = ap.add_subparsers(dest="command", required=True)
    for name in ("init", "sync", "list", "status"):
        sub.add_parser(name)
    for name in ("use", "local"):
        p = sub.add_parser(name, help="预览并确认终端模型快照")
        group = p.add_mutually_exclusive_group()
        group.add_argument("--undo", action="store_true")
        group.add_argument("--forget", action="store_true")
        p.add_argument("profile", nargs="?")
    p = sub.add_parser("default", help="设置 Capy 默认选择，不写原生设置")
    p.add_argument("--project", action="store_true")
    p.add_argument("profile")
    p = sub.add_parser("env", help="临时配置启动终端 Claude")
    p.add_argument("--print", dest="preview", action="store_true")
    p.add_argument("profile")
    p.add_argument("args", nargs=argparse.REMAINDER)
    for name in ("add", "edit", "remove"):
        p = sub.add_parser(name)
        p.add_argument("profile")
    p = sub.add_parser("connection")
    p.add_argument("action", choices=("set", "remove"))
    p.add_argument("name")
    p = sub.add_parser("environment")
    p.add_argument("scope", choices=("user", "project", "local"))
    p.add_argument("--edit", action="store_true", required=True)
    p = sub.add_parser("template")
    p.add_argument("action", choices=("apply",))
    return ap


def _server_url(args, notify_url):
    if notify_url is not None:
        return notify_url
    explicit = args.url or os.environ.get("CLAUDE_SESSIONS_URL")
    if explicit:
        return explicit.strip()
    from . import settings
    try:
        options = settings.load_options(config.capy_root() / "config.toml", {})
        return settings.callback_url(options.port)
    except settings.ConfigError:
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _local_url(url):
    try:
        p = urllib.parse.urlsplit(url or "")
        return (p.scheme == "http" and p.username is None and p.password is None
                and p.path in ("", "/") and not p.query and not p.fragment
                and (p.hostname == "localhost" or ipaddress.ip_address(p.hostname).is_loopback))
    except (ValueError, TypeError):
        return False


def _request_local(url, path, payload=None):
    if not _local_url(url):
        return None
    try:
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url.rstrip("/") + path, data=body,
                                     headers={"Content-Type": "application/json"} if body else {})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        with opener.open(req, timeout=1.0) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception:
        return None


def _notify_server(url, payload, timeout=1.0):
    data = _request_local(url, "/config/invalidate", payload)
    return data.get("affected_hosted") if isinstance(data, dict) else None


def _notify_config_change(cc, url, payload):
    return _notify_server(url, {**payload, "config_root": config.config_root_fingerprint(cc.claude_dir)})


def _changed(cc, url, scope, cwd=None, profiles=None):
    payload = {"scope": scope}
    if cwd is not None:
        payload["cwd"] = str(cwd)
    if profiles is not None:
        payload["profiles"] = profiles
    affected = _notify_config_change(cc, url, payload)
    if isinstance(affected, int) and affected > 0:
        print(f"提示：已标记 {affected} 个存活托管进程，需重新托管")


def _read_input(prompt):
    try:
        return input(prompt)
    except (EOFError, KeyboardInterrupt):
        raise SwitchError(400, "操作已取消") from None


def _read_secret(prompt):
    try:
        return getpass.getpass(prompt)
    except (EOFError, KeyboardInterrupt):
        raise SwitchError(400, "操作已取消") from None


def _editor_command():
    import shlex
    raw = (os.environ.get("VISUAL") or os.environ.get("EDITOR") or "").strip()
    raw = raw or ("notepad" if os.name == "nt" else "nano")
    if os.path.isabs(raw) and os.path.exists(raw):
        return [raw]
    try:
        parts = shlex.split(raw, posix=os.name != "nt")
    except ValueError:
        raise SwitchError(400, "VISUAL/EDITOR 配置无效") from None
    if not parts:
        raise SwitchError(400, "VISUAL/EDITOR 配置无效")
    return parts


def _open_editor(path):
    parts = _editor_command()
    kwargs = {}
    if os.name == "nt" and not os.path.isabs(parts[0]):
        kwargs["cwd"] = os.path.dirname(sys.executable)
    try:
        result = subprocess.run([*parts, str(path)], **kwargs)
    except OSError:
        raise SwitchError(500, "编辑器启动失败") from None
    if result.returncode:
        raise SwitchError(500, "编辑器执行失败")


def _edit_profile(cc, name, create):
    if create:
        content = {"version": 2, "connection": "default", "model": "sonnet"}
        revision = None
    else:
        data = cc.profile_edit(name)
        content, revision = data["content"], data["revision"]
    # 副本不包含凭据；只在校验后经后端写入正式 profile。
    with tempfile.TemporaryDirectory(prefix="capy-profile-") as folder:
        path = Path(folder) / "profile.json"
        path.write_text(json.dumps(content, ensure_ascii=False, indent=2), encoding="utf-8")
        _open_editor(path)
        try:
            def unique(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError("duplicate")
                    result[key] = value
                return result
            content = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
        except (ValueError, OSError, UnicodeError):
            raise SwitchError(400, "profile JSON 无效或存在重复键") from None
        from .model_catalog import validate_profile
        content = cc._validated(content, validate_profile)
        if not create and content == data["content"]:
            print("profile 未更改。")
            return False
        cc.profile_save(name, content, create=create, revision=revision)
    print(f"已保存 profile：{name}")
    return True


def _confirm_preview(preview):
    print("目标：" + str(preview["target"]))
    for item in preview.get("changes", []):
        print("  " + str(item))
    for item in preview.get("warnings", []):
        print("提示：" + str(item))
    return _read_input("确认执行？(y/N): ").strip().lower() == "y"


def _project_root(cc, cwd, url):
    # 只有服务明确证明配置根一致时才采用其归并根。
    path = "/config/state?" + urllib.parse.urlencode({"cwd": cwd})
    data = _request_local(url, path)
    if (isinstance(data, dict) and data.get("config_root") == config.config_root_fingerprint(cc.claude_dir)
            and isinstance(data.get("root"), str) and os.path.isabs(data["root"])):
        return data["root"]
    return util.project_root(cwd)


def _choice_request(url, path, payload=None):
    # 直接连接回环地址，不走代理、DNS 或重定向。只有首次连接被拒绝才算离线。
    error = SwitchError(409, "无法确认 Capy 服务的配置操作，请检查服务状态并重试")
    if not _local_url(url):
        raise error
    try:
        address = urllib.parse.urlsplit(url)
        host = "127.0.0.1" if address.hostname == "localhost" else address.hostname
        port = address.port if address.port is not None else 80
        if not port or address.netloc.endswith(":"):
            raise error
        conn = http.client.HTTPConnection(host, port, timeout=1.0)
        try:
            try:
                conn.connect()
            except ConnectionRefusedError:
                if payload is None:
                    return None
                raise
            if payload is None:
                conn.request("GET", path)
            else:
                conn.request("POST", path, json.dumps(payload).encode("utf-8"),
                             {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise error
            limit = 4 * 1024 * 1024
            raw = response.read(limit + 1)
            if len(raw) > limit or response.length not in (None, 0):
                raise error
            data = json.loads(raw.decode("utf-8"))
        finally:
            conn.close()
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise error from None
    if not isinstance(data, dict) or not isinstance(data.get("revision"), str) or not data["revision"].strip():
        raise error
    return data


def _default(cc, cwd, url, args):
    mode = {":native": "native", ":inherit": "inherit"}.get(args.profile, "profile")
    choice = {"mode": mode, "profile": args.profile if mode == "profile" else None, "model": None}
    scope = "project" if args.project else "global"
    path = "/config/state" + ("?" + urllib.parse.urlencode({"cwd": cwd}) if args.project else "")
    state = _choice_request(url, path)
    if state is None:
        from .model_choices import ChoiceStore
        store = ChoiceStore(cc)
        snapshot = store.snapshot()
        if mode == "profile":
            cc.bundle(args.profile)
        root = util.project_root(cwd) if args.project else ""
        store.set(scope, root, choice, revision=snapshot["revision"])
    else:
        fingerprint = config.config_root_fingerprint(cc.claude_dir)
        if state.get("config_root") != fingerprint:
            raise SwitchError(409, "Capy 服务配置根不匹配")
        payload = dict(scope=scope, choice=choice, revision=state["revision"], config_root=fingerprint)
        root = ""
        if args.project:
            root = state.get("root")
            if not isinstance(root, str) or not os.path.isabs(root) or "\0" in root:
                raise SwitchError(409, "无法确认 Capy 服务的项目根")
            payload["cwd"] = root
        result = _choice_request(url, "/config/choice", payload)
        if result.get("ok") is not True:
            raise SwitchError(409, "无法确认 Capy 服务已保存默认选择")
    print("Capy 默认选择已保存" + (f"，项目根：{root}" if root else "（全局）"))
    return 0


def _snapshot(cc, cwd, url, args):
    from .terminal_snapshot import snapshot_change
    action = "undo" if args.undo else "forget" if args.forget else "apply"
    if (action == "apply") != bool(args.profile):
        raise SwitchError(400, "请指定 profile，或单独使用 --undo / --forget")
    scope = "local" if args.command == "local" else "user"
    operation = {"scope": scope, "action": action}
    if action == "apply":
        operation["profile"] = args.profile
        print("注意：快照会将凭据写入原生设置文件。")
    preview = snapshot_change(cc, cwd, operation)
    if not _confirm_preview(preview):
        print("已取消，未写入。")
        return 2
    before = _read_snapshot(preview["target"])[0] if action != "forget" else None
    result = snapshot_change(cc, cwd, operation, ticket=preview["ticket"])
    print("操作完成：" + str(result["target"]))
    if action != "forget" and _read_snapshot(result["target"])[0] != before:
        _changed(cc, url, "local" if scope == "local" else "global", cwd if scope == "local" else None)
    return 0


def _run_claude(cmd, env):
    proc = subprocess.Popen(cmd, env=env)
    try:
        return proc.wait()
    except KeyboardInterrupt:
        try:
            return proc.wait(timeout=5)
        except KeyboardInterrupt:
            return 130


def _env(cc, args, cwd, url):
    from .model_choices import ChoiceStore, resolve_choice
    # argparse 已消费 profile 后的 CLI 分隔符，剩余的 -- 属于 Claude。
    raw = list(args.args or [])
    if any("\0" in arg for arg in raw):
        raise SwitchError(400, "启动参数不能包含 NUL")
    snapshot = ChoiceStore(cc).snapshot()
    choice = resolve_choice(snapshot, _project_root(cc, cwd, url), None,
                            override={"mode": "profile", "profile": args.profile, "model": None})
    plan = cc_launch.resolve_launch(cc, cwd=cwd, choice=choice, args=raw, terminal=True)
    if args.preview:
        print(json.dumps(plan.public(), ensure_ascii=False, indent=2))
        return 0
    argv, env, temp = cc_launch.materialize(plan, cc.claude_dir)
    try:
        binary = util.resolve_claude_bin((os.environ.get("CC_SWITCH_CLAUDE") or "").strip() or "claude")
        return _run_claude([binary, *argv], env)
    finally:
        cc_launch.remove_temp_settings(temp)


def main(argv=None, *, cc=None, cwd=None, notify_url=None):
    args = _parser().parse_args(argv)
    cc = cc if cc is not None else _new_cc_switch()
    cwd = str(Path(cwd or os.getcwd()).resolve())
    url = _server_url(args, notify_url)
    try:
        if args.command == "init":
            token = _read_secret("连接令牌（隐藏输入）: ").strip()
            base_url = _read_input("连接地址: ").strip()
            cc.init(token, base_url)
            print("Capy 已初始化。")
            _changed(cc, url, "profiles")
        elif args.command == "sync":
            result = cc.sync()
            print("内置 profile 已同步。")
            if result["changed"]:
                _changed(cc, url, "profiles", profiles=result["changed"])
        elif args.command in ("list", "status"):
            catalog = cc.catalog()
            print("配置状态：" + str(catalog.get("state", "unknown")))
            for item in catalog.get("profiles", []):
                print(f"{item['name']}  模型：{item.get('default_model') or '由 Claude 决定'}")
            if args.command == "status":
                from .model_choices import ChoiceStore, resolve_choice
                root = _project_root(cc, cwd, url)
                selected = resolve_choice(ChoiceStore(cc).snapshot(), root, None)
                print(f"项目根：{root}\n选择：{selected.get('profile') or '原生 Claude'}（{selected.get('source')}）")
        elif args.command == "default":
            return _default(cc, cwd, url, args)
        elif args.command in ("use", "local"):
            return _snapshot(cc, cwd, url, args)
        elif args.command == "env":
            return _env(cc, args, cwd, url)
        elif args.command in ("add", "edit"):
            if _edit_profile(cc, args.profile, args.command == "add"):
                _changed(cc, url, "profiles", profiles=[args.profile])
        elif args.command == "remove":
            info = cc.profile_edit(args.profile)
            cc.delete("profile", args.profile, info["revision"])
            print("已删除 profile。")
            _changed(cc, url, "profiles", profiles=[args.profile])
        elif args.command == "connection":
            # 同一份目录快照比较完整连接，不能用打码后的 URL 判断是否变化。
            files, connections, profiles, _ = cc._ready()
            revision = cc._revision(files, cc.private_path)
            if args.action == "set":
                address = _read_input("连接地址: ").strip()
                token = _read_secret("连接令牌（隐藏输入）: ").strip()
                if connections.get(args.name) == {"url": address, "token": token}:
                    print("连接未更改。")
                    return 0
                cc.connection_save(args.name, address, token, revision=revision)
            else:
                cc.delete("connection", args.name, revision)
            print("连接已更新。")
            names = [name for name, profile in profiles.items() if profile["connection"] == args.name]
            _changed(cc, url, "profiles", profiles=names)
        elif args.command == "environment":
            from .native_settings import check_native_path, project_dir
            if args.scope == "user":
                target = Path(cc.claude_dir) / "settings.json"
            elif args.scope == "project":
                target = Path(cwd) / ".claude" / "settings.json"
            else:
                target = project_dir(cwd) / ".claude" / "settings.local.json"
            check_native_path(target)
            if args.scope == 'project':
                before, _ = _read_snapshot(target)
            else:
                # 编辑器可能改变整个文件的摘要，先确认中断的快照；不跨编辑器持锁。
                from .terminal_snapshot import settle_pending, snapshot_version
                with cc._with_lock():
                    before, expected = _read_snapshot(target)
                    settle_pending(cc, target, expected, snapshot_version(cc, target))
            print(f"编辑原生文件：{target}")
            if args.scope == "project":
                print("注意：共享文件的修改可能影响团队。")
            _open_editor(target)
            if _read_snapshot(target)[0] != before:
                _changed(cc, url, "global" if args.scope == "user" else "local", cwd if args.scope != "user" else None)
        elif args.command == "template":
            from .environment_edits import template_get, environment_change
            template = template_get(cc)["content"]
            items = ["plugin:" + key for key in template.get("enabledPlugins", {})]
            if "language" in template:
                items.append("language")
            for kind, entries in template.get("permissions", {}).items():
                items.extend("permission:" + kind + ":" + entry["id"] for entry in entries)
            operation = {"scope": "user", "action": "template_apply", "items": items, "overwrite": False}
            preview = environment_change(cc, cwd, operation)
            if not _confirm_preview(preview):
                print("已取消，未写入。")
                return 2
            result = environment_change(cc, cwd, operation, ticket=preview["ticket"])
            print("操作完成：" + str(result["target"]))
            if result["changed"]:
                _changed(cc, url, "global")
        return 0
    except SwitchError as exc:
        print(f"错误：{exc.message}", file=sys.stderr)
        return 1
    except OSError:
        print("错误：文件操作失败", file=sys.stderr)
        return 1
