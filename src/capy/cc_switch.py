"""Capy 兼容的 Python 实现：合并/校验/脱敏纯逻辑与文件操作。"""
import copy
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from . import config, storage, util
from .session_preferences import EFFORT_LEVELS, validate_model, validate_profile_name


class SwitchError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


_LOCKS = {}
_LOCKS_GUARD = threading.Lock()
_LOCKS_STATE = threading.local()
_PROCESS_LOCK = threading.RLock()
_ABSENT = "absent"

TEMPLATES_DIR = Path(__file__).resolve().parent / "resources" / "cc_switch_templates"
BUNDLED_PROFILES_DIR = TEMPLATES_DIR / "profiles"
BUNDLED_BASE = TEMPLATES_DIR / "base.json"

TOKEN_KEY = "ANTHROPIC_AUTH_TOKEN"
URL_KEY = "ANTHROPIC_BASE_URL"
META_KEYS = frozenset({"_ccSwitchProfile", "_ccSwitchManaged"})
UNSAFE_KEYS = frozenset({"__proto__", "prototype", "constructor"})
MANAGED_KEYS = frozenset({
    TOKEN_KEY, URL_KEY, "ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
    "API_TIMEOUT_MS", "CLAUDE_CODE_EFFORT_LEVEL",
})
_MANAGED_KEY_RE = re.compile(
    r"ANTHROPIC_DEFAULT_[A-Z0-9_]+_MODEL(?:_NAME|_DESCRIPTION|_SUPPORTED_CAPABILITIES)?")
KEEP_SECRET = "__CC_SWITCH_KEEP__"
_SECRET_KEY_RE = re.compile(r"TOKEN|KEY|SECRET|PASSWORD", re.IGNORECASE)
_MANIFEST_HASH_RE = re.compile(r"[a-f0-9]{64}")


def managed_key(key):
    return isinstance(key, str) and (
        key in MANAGED_KEYS or _MANAGED_KEY_RE.fullmatch(key) is not None)


def endpoint(value):
    """校验 HTTP(S) 端点并去掉一个尾部斜杠（与 cc-switch endpoint 一致）。"""
    message = "ANTHROPIC_BASE_URL 必须为不含用户信息或片段的 HTTP(S) URL"
    if not isinstance(value, str) or not value or re.search(r"[\s\0]", value):
        raise ValueError(message)
    try:
        parts = urlsplit(value)
        parts.port
    except ValueError:
        raise ValueError(message) from None
    if (parts.scheme.lower() not in ("http", "https") or not parts.netloc
            or not parts.hostname or parts.username is not None
            or parts.password is not None or "@" in parts.netloc
            or parts.fragment or "#" in value):
        raise ValueError(message)
    return value[:-1] if value.endswith("/") else value


def validate_private(data):
    if not isinstance(data, dict):
        raise ValueError("Capy 凭据必须为 JSON 对象")
    token = data.get(TOKEN_KEY)
    if (not isinstance(token, str) or not token.strip()
            or re.search(r"[\r\n\0]", token)):
        raise ValueError("ANTHROPIC_AUTH_TOKEN 必须为非空且不含换行或 NUL 的字符串")
    endpoint(data.get(URL_KEY))
    return data


def validate_settings(data, source=""):
    """校验 settings 对象；任何错误信息都不包含配置内容。"""
    if not isinstance(data, dict):
        raise ValueError("配置必须为 JSON 对象")
    if "model" in data:
        model = data["model"]
        if not isinstance(model, str) or not model.strip():
            raise ValueError("配置中的 model 必须为非空字符串")
    if "env" in data:
        env = data["env"]
        if not isinstance(env, dict):
            raise ValueError("配置中的 env 必须为对象")
        for key, value in env.items():
            if not isinstance(key, str) or not key or "=" in key or "\0" in key:
                raise ValueError("配置中的 env 键无效：必须为非空且不含 = 或 NUL 的字符串")
            if not isinstance(value, str):
                raise ValueError("配置中的 env 值必须为字符串")
            if "\0" in value:
                raise ValueError("配置中的 env 值不能包含 NUL 字符")
    return data


def _js_number_text(value):
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        if value.is_integer():
            return str(int(value))
        return repr(value)
    return None


def normalize_settings_env(data):
    """读取文件时把非凭据、非保留键的 bool/有限数字 env 值转为字符串。"""
    if not isinstance(data, dict) or not isinstance(data.get("env"), dict):
        return data
    normalized = {}
    for key, value in data["env"].items():
        if (isinstance(key, str) and key not in (TOKEN_KEY, URL_KEY)
                and key not in UNSAFE_KEYS):
            if isinstance(value, bool):
                normalized[key] = "true" if value else "false"
                continue
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                text = _js_number_text(value)
                if text is not None:
                    normalized[key] = text
                    continue
        normalized[key] = value
    result = dict(data)
    result["env"] = normalized
    return result


def _check_unsafe(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in UNSAFE_KEYS:
                raise ValueError("配置包含不安全的键")
            _check_unsafe(item)
    elif isinstance(value, list):
        for item in value:
            _check_unsafe(item)


def deep_merge(base, override):
    if not isinstance(base, dict):
        base = {}
    if not isinstance(override, dict):
        raise ValueError("配置必须为对象")
    _check_unsafe(base)
    _check_unsafe(override)
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict):
            existing = result.get(key)
            result[key] = deep_merge(existing if isinstance(existing, dict) else {}, value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def build_settings(base, profile, priv):
    validate_settings(base, "base.json")
    validate_settings(profile, "profile")
    validate_private(priv)
    # 地址变化必须在同一层显式提供配套凭据，不能借用另一端点的密钥。
    auth = {URL_KEY: priv[URL_KEY], TOKEN_KEY: priv[TOKEN_KEY]}
    for layer in (base, profile):
        env = layer.get("env") if isinstance(layer.get("env"), dict) else {}
        if (URL_KEY in env and endpoint(env[URL_KEY]) != endpoint(auth[URL_KEY])
                and TOKEN_KEY not in env):
            raise ValueError(
                "修改 ANTHROPIC_BASE_URL 时必须在同一配置中显式提供 ANTHROPIC_AUTH_TOKEN")
        for key in (TOKEN_KEY, URL_KEY):
            if key in env:
                auth[key] = env[key]
        validate_private(auth)
    merged = deep_merge(base, profile)
    merged_env = merged.get("env") if isinstance(merged.get("env"), dict) else {}
    env = dict(merged_env)
    env.update(auth)
    result = dict(merged)
    result["env"] = env
    return result


def model_settings(merged, profile):
    if not isinstance(merged, dict) or not isinstance(profile, dict):
        raise ValueError("配置必须为对象")
    declared = profile.get("env") if isinstance(profile.get("env"), dict) else {}
    merged_env = merged.get("env") if isinstance(merged.get("env"), dict) else {}
    env = {key: copy.deepcopy(value) for key, value in merged_env.items()
           if managed_key(key) or key in declared}
    extras = {}
    for key, value in profile.items():
        if key not in ("env", "model") and key not in META_KEYS:
            extras[key] = copy.deepcopy(value)
    base = {"env": env}
    if merged.get("model"):
        base["model"] = merged["model"]
    return deep_merge(base, extras)


def _file_kind(file):
    file = Path(file)
    boundary = storage.capy_ancestor(file)
    try:
        if boundary is not None and file != boundary:
            if storage.check_private_dir(file.parent) is None:
                return None
        info = file.lstat()
        if storage.is_redirect(info):
            return "link"
        if stat.S_ISREG(info.st_mode):
            if boundary is not None:
                storage.check_private_file(file, info)
            return "file"
        if stat.S_ISDIR(info.st_mode):
            if boundary is not None:
                storage.check_private_dir(file)
            return "dir"
    except FileNotFoundError:
        return None
    except storage.UnsafePath as exc:
        raise SwitchError(400, "Capy 配置路径或权限不安全") from exc
    except OSError as exc:
        raise SwitchError(500, "Capy 配置路径无法访问") from exc
    return "other"


def _checked_parent(file):
    """确认直接父目录不是符号链接或特殊文件（不存在的父目录留给后续缺失判断）。"""
    parent_kind = _file_kind(Path(file).parent)
    if parent_kind is not None and parent_kind != "dir":
        raise SwitchError(400, "Capy 配置路径不能是符号链接或非普通文件")


def _read_json(file, missing_message="Capy 配置文件不存在"):
    data, _ = _read_json_raw(file, missing_message)
    return data


def _as_settings(data):
    try:
        data = normalize_settings_env(data)
        validate_settings(data)
    except ValueError as exc:
        raise SwitchError(400, str(exc)) from exc
    return data


def _read_settings_file(file, missing_message="Capy 配置文件不存在"):
    return _as_settings(_read_json(file, missing_message))


def list_profiles(profile_dir):
    directory = Path(profile_dir)
    try:
        kind = _file_kind(directory)
    except SwitchError:
        return []
    if kind != "dir":
        return []
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return []
    names = []
    for entry in entries:
        if not entry.name.endswith(".json"):
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
        except OSError:
            continue
        stem = entry.name[:-5]
        try:
            validate_profile_name(stem)
        except ValueError:
            continue
        names.append(stem)
    return sorted(names)


def load_profile_bundle(profile_dir, name):
    try:
        validate_profile_name(name)
    except ValueError as exc:
        raise SwitchError(400, str(exc)) from exc
    raw_dir = Path(profile_dir)
    try:
        raw_kind = _file_kind(raw_dir)
    except SwitchError:
        raw_kind = None
    if raw_kind is not None and raw_kind != "dir":
        raise SwitchError(400, "Capy 配置路径不能是符号链接或非普通文件")
    directory = raw_dir
    # 兼容调用方传入 ~/.cc-switch（配置目录）或其 profiles 子目录。
    # 注意不能检查 base.json/private.json 是否存在：合法 profile 名也可以叫 base/private，
    # 那会在 profiles 子目录里产生同名文件，导致目录身份误判。
    if raw_dir.name == "profiles" and not (raw_dir / "profiles").is_dir():
        directory = raw_dir.parent
    try:
        kind = _file_kind(directory)
    except SwitchError:
        kind = None
    if kind is None:
        raise SwitchError(400, "Capy 未初始化")
    if kind != "dir":
        raise SwitchError(400, "Capy 配置路径不能是符号链接或非普通文件")
    base_path = directory / "base.json"
    private_path = directory / "private.json"
    for file in (base_path, private_path):
        try:
            file_kind = _file_kind(file)
        except SwitchError:
            file_kind = None
        if file_kind is None:
            raise SwitchError(400, "Capy 未初始化")
        if file_kind != "file":
            raise SwitchError(400, "Capy 配置路径不能是符号链接或非普通文件")
    profiles_dir = directory / "profiles"
    try:
        profiles_kind = _file_kind(profiles_dir)
    except SwitchError:
        profiles_kind = None
    if profiles_kind is None:
        raise SwitchError(400, f"Capy profile 不存在或不可用：{name}")
    if profiles_kind != "dir":
        raise SwitchError(400, "Capy 配置路径不能是符号链接或非普通文件")
    profile_path = profiles_dir / f"{name}.json"
    try:
        profile_kind = _file_kind(profile_path)
    except SwitchError:
        profile_kind = None
    if profile_kind is None:
        raise SwitchError(400, f"Capy profile 不存在或不可用：{name}")
    if profile_kind != "file":
        raise SwitchError(400, "Capy 配置路径不能是符号链接或非普通文件")
    base = _read_settings_file(base_path)
    profile = _read_settings_file(profile_path)
    priv = _read_json(private_path)
    try:
        validate_private(priv)
    except ValueError as exc:
        raise SwitchError(400, str(exc)) from exc
    try:
        merged = build_settings(base, profile, priv)
        patch = model_settings(merged, profile)
    except ValueError as exc:
        raise SwitchError(400, str(exc)) from exc
    return merged, patch


def model_options_from_env(env):
    if not isinstance(env, dict):
        return []
    options = []
    for family in ("Opus", "Sonnet", "Haiku", "Fable"):
        key = f"{family.upper()}_MODEL"
        model = env.get(key) if key in env else env.get(f"ANTHROPIC_DEFAULT_{key}")
        try:
            model = validate_model(model)
        except ValueError:
            continue
        if model is not None:
            options.append({"name": f"{family}: {model}", "model": model})
    return options


def profile_summary(profile_dir, name):
    merged, patch = load_profile_bundle(profile_dir, name)
    env = patch.get("env") if isinstance(patch.get("env"), dict) else {}
    default_model = None
    for candidate in (patch.get("model"), env.get("ANTHROPIC_MODEL")):
        if candidate is None:
            continue
        try:
            default_model = validate_model(candidate)
        except ValueError:
            continue
        if default_model is not None:
            break
    effort = patch.get("effortLevel")
    default_effort = effort if isinstance(effort, str) and effort in EFFORT_LEVELS else None
    return {"name": name, "model_options": model_options_from_env(env),
            "default_model": default_model, "default_effort": default_effort}


def safe_url(value):
    if not isinstance(value, str) or not value or re.search(r"[\s\0]", value):
        return "***"
    try:
        parts = urlsplit(value)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            return "***"
        port = parts.port
    except ValueError:
        return "***"
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    origin = f"{parts.scheme.lower()}://{host}"
    if port is not None:
        origin += f":{port}"
    return origin + ("" if parts.path in ("", "/") else "/…")


def redact_settings_content(data):
    result = copy.deepcopy(data)
    if isinstance(result, dict) and isinstance(result.get("env"), dict):
        for key in list(result["env"]):
            if isinstance(key, str) and (key == URL_KEY or _SECRET_KEY_RE.search(key)):
                result["env"][key] = KEEP_SECRET
    return result


def redact_settings_preview(data):
    """启动预览用途的脱敏副本：受管的非凭据键保留原值，URL 化简，令牌/其他值打码。"""
    result = copy.deepcopy(data)
    if isinstance(result, dict) and isinstance(result.get("env"), dict):
        for key, value in list(result["env"].items()):
            if key == URL_KEY:
                result["env"][key] = safe_url(value)
            elif managed_key(key) and key != TOKEN_KEY:
                result["env"][key] = value
            else:
                result["env"][key] = "***"
    return result


def restore_secret_placeholders(new, old_original):
    result = copy.deepcopy(new)
    if not isinstance(result, dict) or not isinstance(result.get("env"), dict):
        return result
    old_env = old_original.get("env") if isinstance(old_original, dict) else None
    for key, value in result["env"].items():
        if value == KEEP_SECRET:
            if not isinstance(old_env, dict) or key not in old_env:
                raise SwitchError(400, "占位符没有可保留的原值")
            result["env"][key] = old_env[key]
    return result



def _ensure_dir(directory):
    try:
        return storage.private_dir(directory)
    except storage.UnsafePath as exc:
        raise SwitchError(400, "Capy 配置路径或权限不安全") from exc
    except OSError as exc:
        raise SwitchError(500, "Capy 配置目录创建失败") from exc


_UNCHECKED = object()
_EDIT_CONFLICT = "配置已被外部修改，请刷新后重试"
_LOCAL_CONFLICT = "目标配置已变化，请刷新后重新确认"


def _read_snapshot(file):
    """内容与已打开文件的身份一起取样；缺失与空文件区别对待。"""
    file = Path(file)
    _checked_parent(file)
    try:
        info = file.lstat()
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        raise SwitchError(500, "Capy 配置文件无法读取") from exc
    try:
        if storage.capy_ancestor(file) is not None:
            storage.check_private_file(file, info)
        elif (storage.is_redirect(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink > 1):
            raise storage.UnsafePath()
    except storage.UnsafePath as exc:
        raise SwitchError(400, "Capy 配置路径或权限不安全") from exc
    except OSError as exc:
        raise SwitchError(500, "Capy 配置文件无法读取") from exc
    version = storage.file_version(info)
    try:
        with file.open('rb') as stream:
            opened = storage.file_version(os.fstat(stream.fileno()))
            # Windows 的 fstat 与 lstat 的 ctime 语义可能不同；分别复核各自的时间戳。
            if version[:-1] != opened[:-1]:
                raise SwitchError(409, _EDIT_CONFLICT)
            raw = stream.read()
            if opened != storage.file_version(os.fstat(stream.fileno())):
                raise SwitchError(409, _EDIT_CONFLICT)
        if version != storage.file_version(file.lstat()):
            raise SwitchError(409, _EDIT_CONFLICT)
    except FileNotFoundError as exc:
        raise SwitchError(409, _EDIT_CONFLICT) from exc
    except OSError as exc:
        raise SwitchError(500, "Capy 配置文件无法读取") from exc
    return raw, (version, hashlib.sha256(raw).hexdigest())


def _verify_snapshot(file, expected, conflict):
    try:
        _, actual = _read_snapshot(file)
    except SwitchError as exc:
        raise SwitchError(409, conflict) from exc
    if actual != expected:
        raise SwitchError(409, conflict)


def _write_json(file, data, *, expected=_UNCHECKED, conflict=_EDIT_CONFLICT, verify=None):
    file = Path(file)

    def before_replace():
        if verify is not None:
            verify()
        _verify_snapshot(file, expected, conflict)

    checked = expected is not _UNCHECKED
    try:
        raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if checked:
            _verify_snapshot(file, expected, conflict)
        writer = (storage.write_private if storage.capy_ancestor(file) is not None
                  else storage.write_settings)
        writer(file, raw, before_replace=before_replace if checked else None,
               stage_path=git_stage_path if checked else None)
    except storage.UnsafePath as exc:
        if checked:
            _verify_snapshot(file, expected, conflict)
        raise SwitchError(400, "Capy 配置路径或权限不安全") from exc
    except (OSError, TypeError, ValueError) as exc:
        if checked:
            _verify_snapshot(file, expected, conflict)
        raise SwitchError(500, "Capy 配置保存失败，请检查目录权限或磁盘空间") from exc


def _parse_json_raw(raw):
    try:
        return json.loads(raw.decode("utf-8-sig"),
                          parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SwitchError(500, "Capy 配置无法解析") from exc


def _read_json_raw(file, missing_message="Capy 配置文件不存在"):
    raw, _ = _read_snapshot(file)
    if raw is None:
        raise SwitchError(404, missing_message)
    return _parse_json_raw(raw), raw


class _GitNotIgnored(SwitchError):
    pass


def check_git_target(target):
    """只在写入前检查实际目标；非仓库路径不启动 Git。"""
    target = Path(target)
    root = target.parent
    error = "无法验证 Git 保护，拒绝写入配置"
    while True:
        try:
            (root / ".git").lstat()
        except FileNotFoundError:
            if root.parent == root:
                return
            root = root.parent
        except OSError as exc:
            raise SwitchError(400, error) from exc
        else:
            break

    name = "git.exe" if os.name == "nt" else "git"
    cwd = os.path.normcase(os.getcwd())
    repo = os.path.normcase(str(root))
    for directory in (os.environ.get("PATH") or "").split(os.pathsep):
        if not directory or not os.path.isabs(directory):
            continue
        directory = os.path.realpath(directory)
        if os.path.normcase(directory) in (cwd, repo):
            continue
        binary = os.path.join(directory, name)
        if os.path.isfile(binary):
            break
    else:
        raise SwitchError(400, "无法验证 Git 保护：未找到 git，拒绝写入配置")

    # 不能让调用者的 Git 环境把检查引向另一份索引或工作树。
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("GIT_") or key.upper() in
           ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM")}
    relative = target.relative_to(root).as_posix()

    def git(*args):
        try:
            return subprocess.run([binary, *args], cwd=str(root), env=env,
                                  capture_output=True, timeout=5,
                                  creationflags=util.child_creation_flags())
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SwitchError(400, error) from exc

    # Windows 上 Git 索引中的大小写拼法可能与写入路径不同，仍是同一个文件。
    pathspec = (":(icase,literal)" if os.name == "nt" else ":(literal)") + relative
    tracked = git("ls-files", "-z", "--", pathspec)
    if tracked.returncode != 0:
        raise SwitchError(400, error)
    if tracked.stdout:
        raise SwitchError(400, "目标配置已被 Git 跟踪，拒绝写入配置")
    ignored = git("check-ignore", "-q", "--", relative)
    if ignored.returncode == 1:
        raise _GitNotIgnored(400, "目标配置未被 Git 忽略，请先加入忽略规则")
    if ignored.returncode != 0:
        raise SwitchError(400, error)


@contextmanager
def git_stage_path(temp):
    """在写出凭据前检查实际暂存位置；不修改项目/用户已有忽略规则。"""
    try:
        check_git_target(temp)
    except _GitNotIgnored:
        # 只忽略 settings.local.json 的仓库也可用。同一父目录下建立私有子目录，
        # Git 规则只在该目录内生效，替换仍不依赖外部目录或跨卷复制。
        with storage.private_stage_dir(temp.with_suffix('')) as folder:
            ignore = folder / '.gitignore'
            staged = folder / temp.name
            try:
                with ignore.open('xb') as stream:
                    stream.write(b'*\n')
                check_git_target(staged)
                yield staged
            finally:
                # 清理失败时，保留已经生效的 Git 保护。
                try:
                    staged.lstat()
                except FileNotFoundError:
                    try:
                        ignore.unlink()
                    except OSError:
                        pass
                except OSError:
                    pass
    else:
        yield temp


def _backup(config_dir, file, raw):
    """只备份最初读取的版本，不把后来出现的外部内容复制到另一个文件。"""
    backups = Path(config_dir) / "backups"
    dest = backups / f"{file.name}.{int(time.time() * 1000)}-{uuid.uuid4()}.bak"
    check_git_target(dest)
    try:
        storage.write_private(dest, raw, stage_path=git_stage_path)
    except storage.UnsafePath as exc:
        raise SwitchError(400, "Capy 备份路径或权限不安全") from exc
    except OSError as exc:
        raise SwitchError(500, "备份原配置失败") from exc
    return str(dest)


def _digest_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical_json(value):
    if isinstance(value, list):
        return "[" + ",".join(_canonical_json(item) for item in value) + "]"
    if isinstance(value, dict):
        parts = []
        for key in sorted(value):
            parts.append(json.dumps(key, ensure_ascii=False) + ":" + _canonical_json(value[key]))
        return "{" + ",".join(parts) + "}"
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, float)):
        text = _js_number_text(value)
        return text if text is not None else "null"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _leaf_digest(value):
    if isinstance(value, str):
        return _digest_text(value)
    return _digest_text(_canonical_json(value))


def _snapshot(value):
    if isinstance(value, dict):
        return {key: _snapshot(item) for key, item in value.items()}
    return _leaf_digest(value)


def _parse_managed(raw):
    env = {}
    top = {}
    if not isinstance(raw, dict):
        return {"env": env, "top": top}
    if isinstance(raw.get("env"), dict) or isinstance(raw.get("top"), dict):
        if isinstance(raw.get("env"), dict):
            for key, value in raw["env"].items():
                if key not in UNSAFE_KEYS:
                    env[key] = value
        if isinstance(raw.get("top"), dict):
            for key, value in raw["top"].items():
                if key != "env" and key not in META_KEYS and key not in UNSAFE_KEYS:
                    top[key] = value
    else:
        for key, value in raw.items():
            if key == "model":
                top["model"] = value
            elif managed_key(key):
                env[key] = value
    return {"env": env, "top": top}


def _build_managed(patch):
    env = {}
    top = {}
    if not isinstance(patch, dict):
        return {"env": env, "top": top}
    for key, value in patch.items():
        if key == "env":
            if isinstance(value, dict):
                for name, text in value.items():
                    if name not in (TOKEN_KEY, URL_KEY):
                        env[name] = (_digest_text(text) if isinstance(text, str)
                                     else _leaf_digest(text))
        elif key not in META_KEYS:
            top[key] = _snapshot(value)
    return {"env": env, "top": top}


def _clean_tree(target, tree, retained, prefix=()):
    if not isinstance(target, dict) or not isinstance(tree, dict):
        return
    for key, entry in tree.items():
        if key not in target:
            continue
        path = prefix + (key,)
        if isinstance(entry, str):
            if _leaf_digest(target[key]) == entry:
                del target[key]
            else:
                retained.append(list(path))
        elif isinstance(target[key], dict):
            _clean_tree(target[key], entry, retained, path)
            if not target[key]:
                del target[key]
        else:
            retained.append(list(path))


def _clean_managed(current, raw):
    edited = {"env": [], "top": []}
    if not isinstance(current, dict):
        return edited
    parsed = _parse_managed(raw)
    current_env = current.get("env") if isinstance(current.get("env"), dict) else {}
    for key, hash_value in parsed["env"].items():
        if key not in current_env:
            continue
        if isinstance(current_env[key], str) and _digest_text(current_env[key]) == hash_value:
            del current_env[key]
        else:
            edited["env"].append(key)
    _clean_tree(current, parsed["top"], edited["top"])
    return edited


def _tree_matches(target, tree):
    if not isinstance(target, dict) or not isinstance(tree, dict):
        return False
    for key, entry in tree.items():
        if key not in target:
            return False
        if isinstance(entry, str):
            if _leaf_digest(target[key]) != entry:
                return False
        elif not _tree_matches(target[key], entry):
            return False
    return True


def _is_managed_modified(settings, raw):
    if not isinstance(settings, dict):
        return True
    parsed = _parse_managed(raw)
    settings_env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    for key, hash_value in parsed["env"].items():
        value = settings_env.get(key)
        if not isinstance(value, str) or _digest_text(value) != hash_value:
            return True
    if not _tree_matches(settings, parsed["top"]):
        return True
    for key in settings_env:
        if (managed_key(key) and key not in (TOKEN_KEY, URL_KEY)
                and key not in parsed["env"]):
            return True
    if settings.get("model") and "model" not in parsed["top"]:
        return True
    return False


def _has_path(target, segments):
    node = target
    for segment in segments:
        if not isinstance(node, dict) or segment not in node:
            return False
        node = node[segment]
    return True


class CCSwitch:
    def __init__(self, claude_dir, home=None):
        self.home = Path(home or Path.home())  # 兼容构造签名，不参与数据路径选择
        self.claude_dir = config.canonical_claude_root(claude_dir)
        self.config_dir = self.claude_dir / ".capy"
        self.profile_dir = self.config_dir / "profiles"
        self.settings_path = self.claude_dir / "settings.json"
        self._summary_cache = {}
        self._summary_lock = threading.Lock()

    def _clear_summary_cache(self):
        with self._summary_lock:
            self._summary_cache.clear()

    def _profile_cache_key(self, name):
        """profile 摘要缓存键：base/private/profile/manifest 的文件状态；异常路径绕过缓存。"""
        markers = []
        for path in (self.config_dir / "base.json", self.config_dir / "private.json",
                     self.profile_dir / f"{name}.json", self._manifest_path()):
            try:
                kind = _file_kind(path)
                if kind is None:
                    markers.append(("missing", str(path)))
                    continue
                if kind != "file":
                    return None
                st = path.lstat()
            except (OSError, SwitchError):
                return None
            markers.append((st.st_size, st.st_mtime_ns, st.st_ino))
        return (name, tuple(markers))

    @contextmanager
    def _with_lock(self):
        with _PROCESS_LOCK:
            stack = getattr(_LOCKS_STATE, "dirs", None)
            if stack is None:
                stack = []
                _LOCKS_STATE.dirs = stack
            key = str(self.config_dir)
            nested = key in stack
            if not nested:
                _ensure_dir(self.config_dir)
                lock = self.config_dir / ".write-lock"
                try:
                    os.mkdir(lock, 0o700)
                except FileExistsError as exc:
                    raise SwitchError(
                        503,
                        f"配置繁忙，请稍后重试；若没有其他 Capy 进程运行，请删除残留锁：{lock}",
                    ) from exc
                except OSError as exc:
                    raise SwitchError(500, "无法创建 Capy 配置锁") from exc
            stack.append(key)
            try:
                yield
            finally:
                stack.pop()
                if not nested:
                    try:
                        os.rmdir(self.config_dir / ".write-lock")
                    except OSError:
                        pass

    def operation(self, cwd):
        """串行化同一项目的配置切换和调用方保护的进程启动。"""
        if not isinstance(cwd, str) or not cwd:
            raise SwitchError(400, "必须指定项目目录")
        try:
            project = Path(cwd).expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise SwitchError(400, "项目路径无效或不可访问") from exc
        if not project.is_dir():
            raise SwitchError(400, "项目路径不是目录")
        key = os.path.normcase(str(project))
        with _LOCKS_GUARD:
            lock = _LOCKS.setdefault(key, threading.RLock())
        return lock

    def _target(self, cwd):
        if not isinstance(cwd, str) or not cwd:
            raise SwitchError(400, "必须指定项目目录")
        try:
            project = Path(cwd).expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise SwitchError(400, "项目路径无效或不可访问") from exc
        if not project.is_dir():
            raise SwitchError(400, "项目路径不是目录")
        config_dir = project / ".claude"
        settings = config_dir / "settings.local.json"
        # 不允许配置目录或目标文件将写入重定向到项目之外。
        dir_kind = _file_kind(config_dir)
        if dir_kind == "link":
            raise SwitchError(400, "目标配置路径不能是符号链接")
        if dir_kind not in (None, "dir"):
            raise SwitchError(400, "目标配置路径不是目录")
        file_kind = _file_kind(settings)
        if file_kind == "link":
            raise SwitchError(400, "目标配置路径不能是符号链接")
        if file_kind not in (None, "file"):
            raise SwitchError(400, "目标配置必须是普通文件")
        return project, settings

    def _revision(self, target):
        try:
            data = Path(target).read_bytes()
        except FileNotFoundError:
            return _ABSENT
        except OSError as exc:
            raise SwitchError(500, "无法读取目标配置文件") from exc
        return hashlib.sha256(data).hexdigest()

    def _manifest_path(self):
        return self.config_dir / "profiles.manifest.json"

    def _read_manifest(self):
        raw, _ = _read_snapshot(self._manifest_path())
        return self._parse_manifest(raw)

    @staticmethod
    def _parse_manifest(raw):
        if raw is None:
            return {"names": [], "hashes": {}}
        try:
            data = _parse_json_raw(raw)
        except SwitchError as exc:
            raise SwitchError(500, "Capy profile 清单无效") from exc
        if isinstance(data, list):
            names = []
            for item in data:
                try:
                    names.append(validate_profile_name(item))
                except ValueError as exc:
                    raise SwitchError(500, "Capy profile 清单无效") from exc
            return {"names": names, "hashes": {}}
        if (not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] != 2 or not isinstance(data.get("profiles"), dict)):
            raise SwitchError(500, "Capy profile 清单无效")
        hashes = {}
        for name, value in data["profiles"].items():
            try:
                validate_profile_name(name)
            except ValueError as exc:
                raise SwitchError(500, "Capy profile 清单无效") from exc
            if not isinstance(value, str) or _MANIFEST_HASH_RE.fullmatch(value) is None:
                raise SwitchError(500, "Capy profile 清单无效")
            hashes[name] = value
        return {"names": list(hashes.keys()), "hashes": hashes}

    def _is_builtin(self, name):
        names = self._read_manifest()["names"]
        return any(entry.lower() == name.lower() for entry in names)

    def _try_manifest_names(self):
        try:
            return self._read_manifest()["names"]
        except SwitchError:
            return []

    def _read_private_optional(self):
        try:
            data = _read_json(self.config_dir / "private.json")
            validate_private(data)
        except (SwitchError, ValueError):
            return None
        return data

    def _initialized(self):
        base_path = self.config_dir / "base.json"
        private_path = self.config_dir / "private.json"
        for file in (base_path, private_path):
            try:
                if _file_kind(file) != "file":
                    return False
            except SwitchError:
                return False
        try:
            _read_settings_file(base_path)
        except SwitchError:
            return False
        try:
            validate_private(_read_json(private_path))
        except (SwitchError, ValueError):
            return False
        return True

    def env_available(self):
        if not self._initialized():
            return False, "Capy 尚未初始化"
        if not list_profiles(self.profile_dir):
            return False, "Capy 未找到可用的 profile"
        return True, None

    def _global_status(self):
        initialized = self._initialized()
        profiles = list_profiles(self.profile_dir)
        builtin = self._try_manifest_names()
        env_ok, _ = self.env_available()
        available = initialized and bool(profiles)
        reasons = []
        if not initialized:
            reasons.append("Capy 尚未初始化")
        if initialized and not profiles:
            reasons.append("Capy 未找到可用的 profile")
        reason = "；".join(reasons) if reasons else None
        try:
            private_exists = _file_kind(self.config_dir / "private.json") is not None
        except SwitchError:
            private_exists = False
        private = self._read_private_optional()
        token_set = bool(private and private.get(TOKEN_KEY))
        raw_base = private.get(URL_KEY) if private else None
        base_url = safe_url(raw_base) if isinstance(raw_base, str) and raw_base else None
        return {
            "initialized": initialized,
            "private_exists": private_exists,
            "profiles": profiles,
            "builtin_profiles": builtin,
            "env_available": env_ok,
            "available": available,
            "reason": reason,
            "token_set": token_set,
            "base_url": base_url,
        }

    def _read_settings_tolerant(self, file):
        try:
            if _file_kind(file) != "file":
                return None
            return _read_settings_file(file)
        except SwitchError:
            return None

    def _global_view(self, project=None):
        candidates = [("global", self.settings_path)]
        if project is not None:
            candidates.append(("project", Path(project) / ".claude" / "settings.json"))
            candidates.append(("local", Path(project) / ".claude" / "settings.local.json"))
        layers = []
        for scope, file in candidates:
            settings = self._read_settings_tolerant(file)
            if settings is not None:
                layers.append((scope, str(file), settings))
        if not layers:
            return {"scope": None, "source_path": None, "profile": None,
                    "model": None, "anthropic_model": None, "base_url": None, "token_set": False}
        state_profile = None
        try:
            state = _read_json(self.config_dir / "state.json")
            if isinstance(state, dict) and "activeProfile" in state:
                state_profile = validate_profile_name(state["activeProfile"])
        except (SwitchError, ValueError):
            state_profile = None
        env = {}
        model = None
        profile_name = None
        source = None
        for scope, source_path, settings in layers:
            settings_env = (settings.get("env")
                            if isinstance(settings.get("env"), dict) else {})
            keys = [key for key in settings_env if managed_key(key)]
            if not settings.get("model") and not keys and not settings.get("_ccSwitchProfile"):
                continue
            inherited = (bool(model) and not settings.get("model")) or any(
                key not in keys for key in env)
            if settings.get("model"):
                model = settings["model"]
            for key in keys:
                env[key] = settings_env[key]
            profile_name = settings.get("_ccSwitchProfile")
            if not profile_name and scope == "global":
                profile_name = state_profile
            if not isinstance(profile_name, str):
                profile_name = None
            managed = settings.get("_ccSwitchManaged")
            if isinstance(managed, dict) and _is_managed_modified(settings, managed):
                profile_name = "(modified)"
            if inherited:
                profile_name = "(mixed)"
            source = (scope, source_path)
        if source is None:
            source = (layers[-1][0], layers[-1][1])
        raw_base = env.get(URL_KEY)
        base_url = safe_url(raw_base) if isinstance(raw_base, str) and raw_base else None
        return {
            "scope": source[0],
            "source_path": source[1],
            "profile": profile_name or "(unknown)",
            "model": model,
            "anthropic_model": env.get("ANTHROPIC_MODEL"),
            "base_url": base_url,
            "token_set": bool(env.get(TOKEN_KEY)),
        }

    def _read_local_tolerant(self, target):
        try:
            kind = _file_kind(target)
            if kind != "file":
                return None
            raw = Path(target).read_bytes()
            text = raw.decode("utf-8-sig")
            return json.loads(
                text, parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
        except (SwitchError, OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            return None

    def active_profile(self, cwd=None):
        """当前生效的 Capy profile（全局/项目/本地设置层），供默认标签轻量读取。"""
        project = None
        target = None
        if cwd is not None:
            project, target = self._target(cwd)
        name = self._global_view(project).get("profile")
        if isinstance(name, str) and name and name not in (
                "(modified)", "(mixed)", "(unknown)"):
            return name
        if target is not None:
            local = self._read_local_tolerant(target)
            current = local.get("_ccSwitchProfile") if isinstance(local, dict) else None
            if isinstance(current, str) and current:
                return current
        return None

    def inherited_keys(self, patch, cwd=None, skip_local=False):
        """启动/local 写入前，找出可能从下层 settings 继承的受管键（只含键名，不含值）。"""
        paths = [self.settings_path]
        if cwd:
            project = Path(cwd).expanduser()
            paths.append(project / ".claude" / "settings.json")
            if not skip_local:
                paths.append(project / ".claude" / "settings.local.json")
        patch_env = patch.get("env") if isinstance(patch.get("env"), dict) else {}
        inherited = set()
        for path in paths:
            settings = self._read_settings_tolerant(path)
            if not isinstance(settings, dict):
                continue
            if settings.get("model") and not patch.get("model"):
                inherited.add("model")
            env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
            for key in env:
                if managed_key(key) and key not in patch_env:
                    inherited.add(key)
        return sorted(inherited)

    def status(self, cwd=None):
        result = self._global_status()
        project = None
        target = None
        if cwd is not None:
            project, target = self._target(cwd)
        result["global_view"] = self._global_view(project)
        if cwd is not None:
            result["target_cwd"] = str(project)
            result["target_path"] = str(target)
            result["revision"] = self._revision(target)
            local = self._read_local_tolerant(target)
            current = local.get("_ccSwitchProfile") if isinstance(local, dict) else None
            result["current_profile"] = current if isinstance(current, str) else None
            env = (local.get("env")
                   if isinstance(local, dict) and isinstance(local.get("env"), dict) else {})
            result["model_options"] = model_options_from_env(env)
        return result

    def profile_summary(self, name):
        try:
            name = validate_profile_name(name)
        except ValueError as exc:
            raise SwitchError(400, "profile 名称无效") from exc
        key = self._profile_cache_key(name)
        if key is not None:
            with self._summary_lock:
                cached = self._summary_cache.get(key)
            if cached is not None:
                return copy.deepcopy(cached)
        summary = profile_summary(self.config_dir, name)
        summary["builtin"] = self._is_builtin(name)
        if key is not None:
            with self._summary_lock:
                if len(self._summary_cache) >= 256:
                    self._summary_cache.clear()
                self._summary_cache[key] = copy.deepcopy(summary)
        return summary

    def profile_path(self, name):
        """校验并返回可编辑的 profile 文件路径（拒绝符号链接/非普通文件）。"""
        try:
            name = validate_profile_name(name)
        except ValueError as exc:
            raise SwitchError(400, "profile 名称无效") from exc
        dir_kind = _file_kind(self.profile_dir)
        if dir_kind is None:
            raise SwitchError(404, "Capy profile 不存在")
        if dir_kind != "dir":
            raise SwitchError(400, "Capy 配置路径不能是符号链接或非普通文件")
        path = self.profile_dir / f"{name}.json"
        kind = _file_kind(path)
        if kind is None:
            raise SwitchError(404, "Capy profile 不存在")
        if kind != "file":
            raise SwitchError(400, "Capy 配置路径不能是符号链接或非普通文件")
        return path

    def config_file_path(self, filename):
        """校验并返回 base.json / private.json 路径（父目录与文件都不是符号链接/特殊文件）。"""
        if filename not in ("base.json", "private.json"):
            raise SwitchError(400, "无效的配置文件")
        path = self.config_dir / filename
        _checked_parent(path)
        kind = _file_kind(path)
        if kind is None:
            raise SwitchError(404, "文件不存在")
        if kind != "file":
            raise SwitchError(400, "Capy 配置路径不能是符号链接或非普通文件")
        return path

    def profile_edit(self, name):
        path = self.profile_path(name)
        name = validate_profile_name(name)
        data, raw = _read_json_raw(path)
        try:
            data = normalize_settings_env(data)
            validate_settings(data)
            deep_merge({}, data)
        except ValueError as exc:
            raise SwitchError(400, str(exc)) from exc
        return {
            "name": name,
            "content": redact_settings_content(data),
            "revision": hashlib.sha256(raw).hexdigest(),
            "builtin": self._is_builtin(name),
        }

    @staticmethod
    def _parse_content(content):
        if isinstance(content, str):
            try:
                content = json.loads(
                    content, parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
            except (json.JSONDecodeError, ValueError) as exc:
                raise SwitchError(400, "配置内容不是有效的 JSON") from exc
        return content

    def profile_save(self, name, content, create=False, revision=None):
        try:
            name = validate_profile_name(name)
        except ValueError as exc:
            raise SwitchError(400, "profile 名称无效") from exc
        parsed = self._parse_content(content)
        with self._with_lock():
            _ensure_dir(self.profile_dir)
            path = self.profile_dir / f"{name}.json"
            raw, expected = _read_snapshot(path)
            old_data = None
            if create:
                if expected is not None:
                    raise SwitchError(400, "profile 已存在")
            else:
                if expected is None:
                    raise SwitchError(404, "Capy profile 不存在")
                if revision != expected[1]:
                    raise SwitchError(409, _EDIT_CONFLICT)
                old_data = _parse_json_raw(raw)
            restored = restore_secret_placeholders(
                parsed, old_data if isinstance(old_data, dict) else {})
            try:
                validate_settings(restored)
                deep_merge({}, restored)
            except ValueError as exc:
                raise SwitchError(400, str(exc)) from exc
            check_git_target(path)
            _write_json(path, restored, expected=expected)
            self._clear_summary_cache()
        return self.profile_edit(name)

    def profile_delete(self, name):
        try:
            name = validate_profile_name(name)
        except ValueError as exc:
            raise SwitchError(400, "profile 名称无效") from exc
        with self._with_lock():
            dir_kind = _file_kind(self.profile_dir)
            if dir_kind is None:
                raise SwitchError(404, "Capy profile 不存在")
            if dir_kind != "dir":
                raise SwitchError(400, "Capy 配置路径不能是符号链接或非普通文件")
            path = self.profile_dir / f"{name}.json"
            kind = _file_kind(path)
            if kind is None:
                raise SwitchError(404, "Capy profile 不存在")
            if kind != "file":
                raise SwitchError(400, "Capy 配置路径不能是符号链接或非普通文件")
            manifest_kind = _file_kind(self._manifest_path())
            if manifest_kind is None:
                raise SwitchError(400, "缺少 profile 清单，请先同步内置后再删除 profile")
            if manifest_kind != "file":
                raise SwitchError(400, "Capy 配置路径不能是符号链接或非普通文件")
            if self._is_builtin(name):
                raise SwitchError(400, "内置 profile 不能删除")
            try:
                os.unlink(path)
            except FileNotFoundError as exc:
                raise SwitchError(404, "Capy profile 不存在") from exc
            except OSError as exc:
                raise SwitchError(500, "删除 profile 失败") from exc
            self._clear_summary_cache()

    def base_get(self):
        path = self.config_dir / "base.json"
        data, raw = _read_json_raw(path, missing_message="Capy 未初始化")
        try:
            data = normalize_settings_env(data)
            validate_settings(data)
            deep_merge({}, data)
        except ValueError as exc:
            raise SwitchError(400, str(exc)) from exc
        return {"content": redact_settings_content(data),
                "revision": hashlib.sha256(raw).hexdigest()}

    def base_save(self, content, revision=None):
        parsed = self._parse_content(content)
        with self._with_lock():
            path = self.config_dir / "base.json"
            raw, expected = _read_snapshot(path)
            if expected is None:
                raise SwitchError(404, "Capy 未初始化")
            if revision != expected[1]:
                raise SwitchError(409, _EDIT_CONFLICT)
            old_data = _parse_json_raw(raw)
            restored = restore_secret_placeholders(
                parsed, old_data if isinstance(old_data, dict) else {})
            try:
                validate_settings(restored)
                deep_merge({}, restored)
            except ValueError as exc:
                raise SwitchError(400, str(exc)) from exc
            check_git_target(path)
            _verify_snapshot(path, expected, _EDIT_CONFLICT)
            _backup(self.config_dir, path, raw)
            _write_json(path, restored, expected=expected)
            self._clear_summary_cache()
            _, written = _read_snapshot(path)
            return {"revision": written[1] if written else _ABSENT}

    def _read_bundled_base(self):
        try:
            data, _ = _read_json_raw(BUNDLED_BASE, missing_message="Capy 内置模板缺失")
            data = normalize_settings_env(data)
            validate_settings(data)
        except (SwitchError, ValueError) as exc:
            raise SwitchError(500, "Capy 内置模板无效") from exc
        return data

    def _bundled_profiles(self):
        bundled = []
        for name in list_profiles(BUNDLED_PROFILES_DIR):
            path = BUNDLED_PROFILES_DIR / f"{name}.json"
            try:
                data = _read_settings_file(path)
            except SwitchError as exc:
                raise SwitchError(500, "Capy 内置模板无效") from exc
            text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            bundled.append((name, data, _digest_text(text)))
        return bundled

    def _sync_locked(self):
        profiles_dir = self.profile_dir
        _ensure_dir(profiles_dir)
        bundled = self._bundled_profiles()
        manifest = self._manifest_path()
        raw, manifest_version = _read_snapshot(manifest)
        try:
            previous = self._parse_manifest(raw)
        except SwitchError:
            # 内容损坏可重建，但不能覆盖同步过程中由外部修复的版本。
            previous = {"names": [], "hashes": {}}
        managed = {}
        preserved = []
        changed = []
        existing = list_profiles(profiles_dir)
        for name, data, digest in bundled:
            file = profiles_dir / f"{name}.json"
            _, expected = _read_snapshot(file)
            current = expected[1] if expected is not None else None
            if current != digest:
                case_conflict = any(other != name and other.lower() == name.lower()
                                    for other in existing)
                modified = current is not None and current != previous["hashes"].get(name)
                if modified or case_conflict:
                    preserved.append(name)
                    continue
                _write_json(file, data, expected=expected)
                changed.append(name)
            managed[name] = digest
        _write_json(manifest, {"version": 2, "profiles": managed}, expected=manifest_version)
        self._clear_summary_cache()
        return {"synced": list(managed.keys()), "preserved": preserved,
                "changed": changed}

    def sync(self):
        with self._with_lock():
            return self._sync_locked()

    def init(self, token, base_url, confirm=False, preserve_base_url=False):
        with self._with_lock():
            private_path = self.config_dir / "private.json"
            base_path = self.config_dir / "base.json"
            private_raw, private_expected = _read_snapshot(private_path)
            base_raw, base_expected = _read_snapshot(base_path)
            if private_expected is not None and not confirm:
                raise SwitchError(400, "Capy 已初始化；替换凭据需要确认")
            if preserve_base_url and not base_url and private_raw is not None:
                try:
                    old = validate_private(_parse_json_raw(private_raw))
                    base_url = old[URL_KEY]
                except (SwitchError, ValueError):
                    pass
            private = {TOKEN_KEY: token, URL_KEY: base_url if base_url not in (None, "")
                       else "https://api.anthropic.com"}
            try:
                validate_private(private)
            except ValueError as exc:
                raise SwitchError(400, str(exc)) from exc

            def verify_private():
                _verify_snapshot(private_path, private_expected, _EDIT_CONFLICT)

            def verify_base():
                _verify_snapshot(base_path, base_expected, _EDIT_CONFLICT)

            check_git_target(private_path)
            verify_private()
            verify_base()
            if base_expected is None:
                check_git_target(base_path)
                _write_json(base_path, self._read_bundled_base(), expected=None, verify=verify_private)
                _, base_expected = _read_snapshot(base_path)
            else:
                _as_settings(_parse_json_raw(base_raw))
            result = self.sync()
            verify_private()
            verify_base()
            if private_expected is not None:
                _backup(self.config_dir, private_path, private_raw)
            _write_json(private_path, private, expected=private_expected, verify=verify_base)
            self._clear_summary_cache()
        return result["synced"]

    def _apply_profile_locked(self, profile, patch, target, record_state, local,
                              merge_settings=None, revision=None):
        target = Path(target)
        raw, expected = _read_snapshot(target)
        conflict = _LOCAL_CONFLICT if local else _EDIT_CONFLICT
        if local and revision != (expected[1] if expected else _ABSENT):
            raise SwitchError(409, conflict)
        if expected is not None:
            try:
                current = _as_settings(_parse_json_raw(raw))
            except SwitchError as exc:
                raise SwitchError(400, "目标配置文件无法读取或格式无效，拒绝覆盖") from exc
        else:
            current = {}
        edited = _clean_managed(current, current.get("_ccSwitchManaged"))
        retained = []
        seen = set()
        patch_env = patch.get("env") if isinstance(patch.get("env"), dict) else {}
        current_env = current.get("env") if isinstance(current.get("env"), dict) else {}
        for key in list(current_env.keys()):
            if (managed_key(key) or key in edited["env"]) and key not in patch_env:
                if key not in seen:
                    retained.append(key)
                    seen.add(key)
        for segments in edited["top"]:
            if not _has_path(patch, segments):
                name = ".".join(segments)
                if name not in seen:
                    retained.append(name)
                    seen.add(name)
        if current.get("model") and not patch.get("model") and "model" not in seen:
            retained.append("model")
            seen.add("model")
        settings = deep_merge(current, patch if merge_settings is None else merge_settings)
        settings["_ccSwitchProfile"] = profile
        settings["_ccSwitchManaged"] = _build_managed(patch)
        check_git_target(target)
        backed_up = expected is not None
        _verify_snapshot(target, expected, conflict)
        backup_path = _backup(self.config_dir, target, raw) if backed_up else None
        _write_json(target, settings, expected=expected, conflict=conflict)
        if local:
            try:
                written, _ = _read_json_raw(target)
            except SwitchError as exc:
                raise SwitchError(500, "写入后校验 profile 标记失败") from exc
            if not isinstance(written, dict) or written.get("_ccSwitchProfile") != profile:
                raise SwitchError(500, "写入后校验 profile 标记失败")
        if record_state:
            try:
                _write_json(self.config_dir / "state.json",
                            {"activeProfile": profile})
            except SwitchError:
                pass  # 设置已写入，state.json 缓存失败只影响状态展示
        return backed_up, backup_path, retained

    def apply_global(self, profile, confirm=False, apply_template=False):
        if not confirm:
            raise SwitchError(400, "请先确认目标配置将被整体覆盖")
        try:
            profile = validate_profile_name(profile)
        except ValueError as exc:
            raise SwitchError(400, "profile 名称无效") from exc
        global_status = self._global_status()
        if not global_status["available"]:
            raise SwitchError(400, global_status["reason"] or "Capy 全局配置不可用")
        with self._with_lock():
            merged, patch = load_profile_bundle(self.config_dir, profile)
            backed_up, backup_path, retained = self._apply_profile_locked(
                profile, patch, self.settings_path, record_state=True, local=False,
                merge_settings=merged if apply_template else None)
            result = self.status()
            result.update(
                backed_up=backed_up,
                backup_path=backup_path,
                retained=retained,
                message="全局配置已写入；已有进程未重启，请重新启动 claude 后生效",
            )
            return result

    def apply_local(self, cwd, profile, revision, confirm=False, apply_template=False):
        if not confirm:
            raise SwitchError(400, "请先确认目标配置将被整体覆盖")
        try:
            profile = validate_profile_name(profile)
        except ValueError as exc:
            raise SwitchError(400, "profile 名称无效") from exc
        global_status = self._global_status()
        if not global_status["available"]:
            raise SwitchError(400, global_status["reason"] or "Capy 配置不可用")
        project, target = self._target(cwd)
        with self.operation(str(project)), self._with_lock():
            merged, patch = load_profile_bundle(self.config_dir, profile)
            backed_up, backup_path, retained = self._apply_profile_locked(
                profile, patch, target, record_state=False, local=True,
                merge_settings=merged if apply_template else None, revision=revision)
            result = self.status(str(project))
            result.update(
                backed_up=backed_up,
                backup_path=backup_path,
                retained=retained,
                message="local 配置已写入；已有托管进程未重启，请退出后重新托管",
            )
            return result

    def load_env_settings(self, profile):
        try:
            name = validate_profile_name(profile)
        except ValueError as exc:
            raise SwitchError(400, "profile 名称无效") from exc
        if not self._initialized():
            raise SwitchError(400, "Capy 未初始化")
        path = self.profile_dir / f"{name}.json"
        kind = _file_kind(path)
        if kind != "file":
            raise SwitchError(400, f"Capy profile 不存在或不可用：{name}")
        try:
            _merged, patch = load_profile_bundle(self.config_dir, name)
        except SwitchError as exc:
            if exc.code == 404 or "不存在或不可用" in exc.message:
                raise SwitchError(400, f"Capy profile 不存在或不可用：{name}") from exc
            raise
        return patch