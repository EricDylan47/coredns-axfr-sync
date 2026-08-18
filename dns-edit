#!/usr/bin/env python3
"""CoreDNS zone editor with Corefile-aware FQDN lookup.

New interface:
  dns-edit add <fqdn> <ip>
  dns-edit add "<fqdn> <ip>"
  dns-edit del <fqdn> [ip]
  dns-edit list [zone-or-fqdn]
  dns-edit setcorefile [path]
  dns-edit setlog [path]
  dns-edit history [index]
  dns-edit rollback [1-100]
  dns-edit addzone <zone-dir> <zone>
  dns-edit delzone <zone-dir> <zone>
  dns-edit splitblock [--corefile <path>]
  dns-edit enabledirect <zone-dir>
  dns-edit enablesource <source-file>

Legacy interface is retained:
  dns-edit <zone-file> add "<relative-record>"
  dns-edit <zone-file> del "<relative-record>"
"""

from __future__ import print_function

import argparse
import base64
import datetime
import difflib
import fcntl
import glob
import ipaddress
import json
import os
import signal
import socket
import stat
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time


class EditError(Exception):
    pass


DEFAULT_COREFILE = "/etc/coredns/Corefile"
DEFAULT_CONFIG_FILE = "/etc/dns-edit.conf"
DEFAULT_AUDIT_LOG = "/var/log/dns-edit-audit.log"
HISTORY_LIMIT = 100

_HISTORY_TRANSACTION = None


def eprint(message):
    print("[ERROR] {}".format(message), file=sys.stderr)


def config_file_path():
    return os.path.abspath(os.path.normpath(
        os.environ.get("DNS_EDIT_CONFIG", DEFAULT_CONFIG_FILE)
    ))


def read_config():
    """Read the shared dns-edit configuration file.

    Missing keys intentionally fall back to built-in defaults so ``setlog``
    and ``setcorefile`` can be used independently on a fresh installation.
    """
    path = config_file_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        raise EditError("无法读取 dns-edit 配置文件 {}: {}".format(path, exc))
    if not isinstance(data, dict):
        raise EditError("dns-edit 配置文件必须是 JSON 对象：{}".format(path))
    return data


def configured_path(key, default, environment, label):
    from_env = os.environ.get(environment)
    if from_env:
        return os.path.abspath(os.path.normpath(from_env))
    value = read_config().get(key)
    if value is None:
        return default
    if not isinstance(value, str) or not value.strip():
        raise EditError("dns-edit 配置文件缺少有效的 {}：{}".format(label, config_file_path()))
    return os.path.abspath(os.path.normpath(value))


def default_corefile():
    """Resolve the Corefile used when --corefile is not supplied."""
    return configured_path("corefile", DEFAULT_COREFILE, "COREDNS_COREFILE", "corefile")


def resolve_corefile(value=None):
    """Resolve Corefile path while keeping an explicit CLI value highest priority."""
    selected = value if value else default_corefile()
    return os.path.abspath(os.path.normpath(selected))


def audit_log_path():
    """Resolve audit path: environment, persisted configuration, then default."""
    return configured_path("audit_log", DEFAULT_AUDIT_LOG, "DNS_EDIT_AUDIT_LOG", "audit_log")


def audit_preflight():
    """Refuse a real mutation before it starts if audit logging is unavailable."""
    path = audit_log_path()
    parent = os.path.dirname(path) or "."
    if not os.path.isdir(parent):
        raise EditError("审计日志目录不存在：{}".format(parent))
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.close(fd)
    except OSError as exc:
        raise EditError("审计日志不可写，已拒绝执行变更 {}: {}".format(path, exc))


def history_directory(corefile=None):
    """Return the history directory for one CoreDNS installation."""
    override = os.environ.get("DNS_EDIT_HISTORY_DIR")
    if override:
        return os.path.abspath(os.path.normpath(override))
    selected = resolve_corefile(corefile)
    return os.path.join(os.path.dirname(selected) or ".", ".dns-edit-history")


def history_preflight(path):
    """Create and verify the history directory before any edit starts."""
    try:
        if not os.path.isdir(path):
            os.makedirs(path, mode=0o700)
        fd, probe = tempfile.mkstemp(prefix=".dns-edit-history-probe-", dir=path)
        os.close(fd)
        os.unlink(probe)
    except OSError as exc:
        raise EditError("历史版本目录不可写，已拒绝执行变更 {}: {}".format(path, exc))


def command_corefile(argv):
    """Resolve the Corefile associated with a modern mutating command."""
    for index, token in enumerate(argv):
        if token == "--corefile" and index + 1 < len(argv):
            return resolve_corefile(argv[index + 1])
        if token.startswith("--corefile="):
            return resolve_corefile(token.split("=", 1)[1])
    return resolve_corefile()


def history_command_context(argv):
    """Return history metadata for commands that edit local DNS state."""
    if not argv or "--dry-run" in argv or "--help" in argv or "-h" in argv:
        return None
    action = argv[0]
    if action in ("add", "del", "addzone", "delzone", "splitzone", "splitblock", "enablesource", "enabledirect"):
        corefile = command_corefile(argv)
        return history_directory(corefile), corefile
    if len(argv) >= 2 and argv[1] in ("add", "del"):
        # Keep legacy edits in the default installation history so the same
        # ``dns-edit rollback`` command can restore them.
        corefile = resolve_corefile()
        return history_directory(corefile), corefile
    return None


def begin_history_transaction(argv):
    global _HISTORY_TRANSACTION
    context = history_command_context(argv)
    if context is None:
        _HISTORY_TRANSACTION = None
        return
    root, corefile = context
    history_preflight(root)
    _HISTORY_TRANSACTION = {
        "root": root,
        "corefile": corefile,
        "command": list(argv),
        "files": {},
    }


def file_history_state(path):
    """Capture a file before modification in a JSON-serializable form."""
    path = os.path.abspath(os.path.normpath(path))
    if not os.path.exists(path):
        return {"path": path, "existed": False}
    if not os.path.isfile(path):
        raise EditError("历史版本只支持普通文件：{}".format(path))
    current_stat = os.stat(path)
    try:
        with open(path, "rb") as handle:
            content = handle.read()
    except OSError as exc:
        raise EditError("无法保存历史版本 {}: {}".format(path, exc))
    return {
        "path": path,
        "existed": True,
        "mode": stat.S_IMODE(current_stat.st_mode),
        "uid": current_stat.st_uid,
        "gid": current_stat.st_gid,
        "content": base64.b64encode(content).decode("ascii"),
    }


def capture_history_before_write(path):
    """Record the original state once per path in the active edit."""
    if _HISTORY_TRANSACTION is None:
        return
    path = os.path.abspath(os.path.normpath(path))
    if path in _HISTORY_TRANSACTION["files"]:
        return
    _HISTORY_TRANSACTION["files"][path] = file_history_state(path)


def discard_history_transaction():
    global _HISTORY_TRANSACTION
    _HISTORY_TRANSACTION = None


def history_entry_paths(root):
    return sorted(glob.glob(os.path.join(root, "entry-*.json")))


def commit_history_transaction():
    """Persist one successful edit and retain only the newest history entries."""
    global _HISTORY_TRANSACTION
    transaction = _HISTORY_TRANSACTION
    _HISTORY_TRANSACTION = None
    if not transaction or not transaction["files"]:
        return None
    root = transaction["root"]
    manifest = {
        "version": 1,
        "created_at": datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(),
        "command": transaction["command"],
        "corefile": transaction["corefile"],
        "files": list(transaction["files"].values()),
    }
    filename = "entry-{:020d}-{}.json".format(time.time_ns(), os.getpid())
    target = os.path.join(root, filename)
    directory_fd = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        fd, temp_path = tempfile.mkstemp(prefix=".dns-edit-history-", dir=root, text=True)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(manifest, handle, ensure_ascii=False, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, target)
        except Exception:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise
        entries = history_entry_paths(root)
        for old_path in entries[:-HISTORY_LIMIT]:
            os.unlink(old_path)
    except OSError as exc:
        raise EditError("保存历史版本失败：{}".format(exc))
    finally:
        os.close(directory_fd)
    return target


def read_history_manifest(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
    except (OSError, ValueError) as exc:
        raise EditError("无法读取历史版本 {}: {}".format(path, exc))
    if manifest.get("version") != 1 or not isinstance(manifest.get("files"), list):
        raise EditError("历史版本格式不受支持：{}".format(path))
    return manifest


def restore_file_history_state(item):
    """Restore one file state without creating a new history entry."""
    path = item["path"]
    if not item.get("existed"):
        if os.path.exists(path):
            if not os.path.isfile(path):
                raise EditError("回滚删除目标不是普通文件：{}".format(path))
            os.unlink(path)
        return
    try:
        content = base64.b64decode(item.get("content", "").encode("ascii"), validate=True)
    except Exception as exc:
        raise EditError("历史文件内容损坏 {}: {}".format(path, exc))
    parent = os.path.dirname(path) or "."
    if not os.path.isdir(parent):
        os.makedirs(parent)
    fd, temp_path = tempfile.mkstemp(prefix=".dns-edit-rollback-", dir=parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, int(item.get("mode", 0o644)))
        if hasattr(os, "chown"):
            try:
                os.chown(temp_path, int(item.get("uid", -1)), int(item.get("gid", -1)))
            except (PermissionError, OSError):
                pass
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise



def format_history_command(command):
    """Return one stored command in a shell-readable form."""
    values = [str(item) for item in (command or [])]
    if not values:
        return "dns-edit <未知命令>"
    return "dns-edit " + " ".join(shlex.quote(item) for item in values)


def describe_history_operation(command):
    """Return a concise operator-facing summary for one history entry."""
    values = [str(item) for item in (command or [])]
    if not values:
        return "未知操作"
    try:
        event = audit_event_for_argv(values)
    except Exception:
        event = None
    if event:
        action = event.get("action")
        if action == "ADD_RECORD":
            return "添加记录 {} {} {}".format(
                str(event.get("fqdn", "-")).rstrip("."), event.get("rrtype", "-"), event.get("value", "-")
            )
        if action == "DELETE_RECORD":
            return "删除记录 {} {} {}".format(
                str(event.get("fqdn", "-")).rstrip("."), event.get("rrtype", "-"), event.get("value", "-")
            )
        if action == "ADD_ZONE":
            return "添加 zone {}".format(str(event.get("zone", "-")).rstrip("."))
        if action == "DELETE_ZONE":
            return "删除 zone {}".format(str(event.get("zone", "-")).rstrip("."))
        if action == "SPLIT_SERVER_BLOCKS":
            return "拆分 Corefile server block"
        if action == "LEGACY_ADD_RECORD":
            return "旧接口添加记录 {}".format(event.get("record", "-"))
        if action == "LEGACY_DELETE_RECORD":
            return "旧接口删除记录 {}".format(event.get("record", "-"))
    labels = {
        "splitzone": "拆分共享 zone 文件",
        "enablesource": "迁移到 source/runtime 模式",
        "enabledirect": "迁移到独立 zone 文件模式",
    }
    return labels.get(values[0], "执行 {}".format(format_history_command(values)))


def history_file_description(item):
    path = os.path.abspath(os.path.normpath(str(item.get("path", "-"))))
    if not item.get("existed"):
        return "{}（操作前不存在，本次操作创建）".format(path)
    try:
        content = base64.b64decode(str(item.get("content", "")).encode("ascii"), validate=True)
        size = len(content)
    except Exception:
        size = "未知"
    return "{}（操作前已存在，{} 字节）".format(path, size)


def history_main(argv):
    parser = argparse.ArgumentParser(
        description="查看 dns-edit 最近一百次历史操作；序号 1 表示最近一次"
    )
    parser.add_argument("index", nargs="?", type=int, help="查看指定序号详情，1 表示最近一次")
    parser.add_argument("--corefile")
    args = parser.parse_args(argv)
    if args.index is not None and args.index < 1:
        raise EditError("history 序号必须是正整数")

    corefile = resolve_corefile(args.corefile)
    root = history_directory(corefile)
    if not os.path.isdir(root):
        print("[INFO] 暂无历史操作：{}".format(root))
        return 0

    directory_fd = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_SH)
        entry_paths = list(reversed(history_entry_paths(root)))
        if not entry_paths:
            print("[INFO] 暂无历史操作：{}".format(root))
            return 0
        entries = [(path, read_history_manifest(path)) for path in entry_paths]

        if args.index is None:
            print("历史目录：{}".format(root))
            print("历史数量：{}/{}（序号 1 为最近一次）".format(len(entries), HISTORY_LIMIT))
            for index, (_, manifest) in enumerate(entries, 1):
                print("{:>3}. {} | {}".format(
                    index,
                    manifest.get("created_at", "-"),
                    describe_history_operation(manifest.get("command") or []),
                ))
            print("查看详情：dns-edit history <序号>")
            print("执行回滚：dns-edit rollback <次数>")
            return 0

        if args.index > len(entries):
            raise EditError("当前仅有 {} 次历史操作，没有第 {} 次".format(len(entries), args.index))
        path, manifest = entries[args.index - 1]
        print("历史序号：{}（1 为最近一次）".format(args.index))
        print("操作时间：{}".format(manifest.get("created_at", "-")))
        print("操作内容：{}".format(describe_history_operation(manifest.get("command") or [])))
        print("完整命令：{}".format(format_history_command(manifest.get("command") or [])))
        print("Corefile：{}".format(manifest.get("corefile", corefile)))
        print("历史文件：{}".format(path))
        print("涉及文件：")
        for item in manifest.get("files") or []:
            print("  - {}".format(history_file_description(item)))
        return 0
    finally:
        os.close(directory_fd)

def require_yes_confirmation(title, assume_yes=False):
    if assume_yes:
        return
    if not sys.stdin.isatty():
        raise EditError("{}需要交互确认；人工执行请在终端输入 y，自动化执行请显式加 --yes".format(title))
    entered = input("确认继续？[y/N] ").strip().lower()
    if entered not in ("y", "yes"):
        raise EditError("未确认，操作已取消")


def rollback_main(argv):
    parser = argparse.ArgumentParser(description="恢复 dns-edit 最近一百次编辑中的历史版本")
    parser.add_argument("steps", nargs="?", type=int, default=1, help="回退修改次数，范围 1-100，默认 1")
    parser.add_argument("--corefile")
    parser.add_argument("--no-reload", action="store_true", help="恢复文件后不 reload/restart CoreDNS（仅测试使用）")
    parser.add_argument("-y", "--yes", dest="assume_yes", action="store_true", help="跳过 y/N 确认")
    args = parser.parse_args(argv)
    if args.steps < 1 or args.steps > HISTORY_LIMIT:
        raise EditError("rollback 次数必须在 1-{} 之间".format(HISTORY_LIMIT))
    corefile = resolve_corefile(args.corefile)
    root = history_directory(corefile)
    if not os.path.isdir(root):
        raise EditError("没有可用的历史版本：{}".format(root))

    directory_fd = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        entry_paths = history_entry_paths(root)
        if len(entry_paths) < args.steps:
            raise EditError("当前仅有 {} 次可回滚编辑，无法回退 {} 次".format(len(entry_paths), args.steps))
        selected_paths = entry_paths[-args.steps:]
        selected = [(path, read_history_manifest(path)) for path in selected_paths]

        print("[HIGH RISK] 即将回退最近 {} 次编辑：".format(args.steps))
        for index, (_, manifest) in enumerate(reversed(selected), 1):
            command = " ".join(shlex.quote(str(item)) for item in manifest.get("command") or [])
            print("  {}. {}  dns-edit {}".format(index, manifest.get("created_at", "-"), command))
        require_yes_confirmation("回滚操作", args.assume_yes)

        affected_paths = []
        seen = set()
        for _, manifest in selected:
            for item in manifest["files"]:
                path = os.path.abspath(os.path.normpath(item["path"]))
                if path not in seen:
                    seen.add(path)
                    affected_paths.append(path)
        recovery = {path: file_history_state(path) for path in affected_paths}
        serial_floors = capture_zone_serial_floors(affected_paths)
        # Record-only history changes zone data without changing Corefile
        # topology. Keep the running process in that case so CoreDNS can
        # compare the old/new SOA serial and emit NOTIFY. Structural history
        # entries restore the Corefile itself and still require a restart.
        corefile_changed = os.path.abspath(corefile) in set(affected_paths)

        try:
            # Undo newest edits first.  Applying N entries reaches the state
            # immediately before the oldest selected edit.
            for _, manifest in reversed(selected):
                for item in reversed(manifest["files"]):
                    restore_file_history_state(item)
            serial_changes = advance_rollback_zone_serials(
                corefile, affected_paths, serial_floors
            )
            for zone, path, old, new in serial_changes:
                print("[OK] 回滚内容已恢复，zone {} serial {} -> {}（保持主从递增）".format(
                    zone, old, new
                ))
            if not args.no_reload:
                print("[OK] {}".format(reload_service(
                    corefile_changed=corefile_changed, corefile=corefile
                )))
                if not corefile_changed:
                    mapping_by_key = {}
                    for mapping in discover_corefile(corefile):
                        path = os.path.abspath(os.path.normpath(mapping["file"]))
                        for mapped_zone in mapping.get("zones") or []:
                            mapping_by_key[(path, canonical_zone(mapped_zone))] = mapping
                    for zone, path, _, new in serial_changes:
                        mapping = mapping_by_key.get((
                            os.path.abspath(os.path.normpath(path)), canonical_zone(zone)
                        ))
                        if mapping is not None:
                            ensure_secondary_sync(mapping, zone, new, corefile=corefile)
        except Exception as exc:
            for path in reversed(affected_paths):
                try:
                    restore_file_history_state(recovery[path])
                except Exception:
                    pass
            if not args.no_reload:
                try:
                    reload_service(corefile_changed=corefile_changed, corefile=corefile)
                except Exception:
                    pass
            raise EditError("回滚失败，已尝试恢复回滚前状态：{}".format(exc))

        for path in selected_paths:
            os.unlink(path)
        if args.no_reload:
            print("[OK] 已回退最近 {} 次编辑，未 reload/restart CoreDNS（--no-reload）".format(args.steps))
        else:
            print("[OK] 已回退最近 {} 次编辑".format(args.steps))
        if any("--sync-slave" in (manifest.get("command") or []) for _, manifest in selected):
            print("[WARN] rollback 只恢复本机文件，不会自动撤销 Slave Corefile 的 SSH 同步修改")
        return 0
    finally:
        os.close(directory_fd)
    return path


def append_audit_event(event):
    path = audit_log_path()
    payload = {
        "time": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "host": socket.gethostname(),
        "operator": os.environ.get("SUDO_USER") or os.environ.get("USER") or str(os.geteuid()),
        "status": "success",
    }
    payload.update(event)
    line = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError as exc:
        eprint("[WARN] 操作已完成，但审计日志写入失败 {}: {}".format(path, exc))
        return False
    print("[AUDIT] {}".format(path))
    return True


def clean_line(line):
    """Remove Corefile comments while preserving # inside double quotes."""
    quoted = False
    escaped = False
    out = []
    for char in line:
        if escaped:
            out.append(char)
            escaped = False
            continue
        if char == "\\":
            out.append(char)
            escaped = True
            continue
        if char == '"':
            quoted = not quoted
            out.append(char)
            continue
        if char == "#" and not quoted:
            break
        out.append(char)
    return "".join(out).strip()


def tokens_for_line(line):
    try:
        return shlex.split(clean_line(line), comments=False, posix=True)
    except ValueError as exc:
        raise EditError("无法解析配置行：{} ({})".format(line.rstrip(), exc))


def canonical_name(name):
    name = name.strip()
    if not name:
        raise EditError("域名不能为空")
    if name == "@":
        return "@"
    if not name.endswith("."):
        name += "."
    return name.lower()


def presentation_name(name):
    """Validate an FQDN while preserving the operator-supplied letter case."""
    name = name.strip()
    if not name:
        raise EditError("域名不能为空")
    if name == "@":
        return "@"
    if not name.endswith("."):
        name += "."
    return name


def canonical_zone(name):
    name = name.strip()
    if name.startswith("dns://"):
        name = name[6:]
    elif "://" in name:
        name = name.split("://", 1)[1]
    # Corefile server zones can have :53 or :1053 appended.
    if name != "." and re.match(r"^.+:\d+$", name):
        name = name.rsplit(":", 1)[0]
    return canonical_name(name) if name != "." else "."


def absolute_name(owner, origin):
    owner = owner.strip()
    origin = canonical_zone(origin)
    if owner == "@":
        return origin
    if owner.endswith("."):
        return owner.lower()
    if origin == ".":
        return owner.lower() + "."
    return (owner + "." + origin.rstrip(".") + ".").lower()


def in_zone(name, zone):
    name = canonical_name(name)
    zone = canonical_zone(zone)
    if zone == ".":
        return True
    return name == zone or name.endswith("." + zone)


def label_valid(name):
    name = canonical_name(name)
    if name == "@":
        return False
    if len(name.rstrip(".")) > 253:
        return False
    for label in name.rstrip(".").split("."):
        if not label or len(label) > 63:
            return False
        if label.startswith("-") or label.endswith("-"):
            return False
        if not re.match(r"^[A-Za-z0-9_*-]+$", label):
            return False
    return True


def read_lines(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.readlines()
    except OSError as exc:
        raise EditError("无法读取 {}: {}".format(path, exc))


def expand_imports(path, stack=None):
    """Expand imported files used as Corefile fragments.

    Named snippet imports are left for expand_named_snippets(); concrete file
    imports are expanded here. This covers the common
    `import /etc/coredns/*.conf` and relative-file forms without executing a
    CoreDNS parser.
    """
    stack = stack or []
    path = os.path.abspath(path)
    if path in stack:
        raise EditError("Corefile import 循环：{}".format(" -> ".join(stack + [path])))
    lines = read_lines(path)
    result = []
    base = os.path.dirname(path)
    for line in lines:
        clean = clean_line(line)
        parts = tokens_for_line(line) if clean else []
        if parts and parts[0] == "import" and len(parts) >= 2:
            target = parts[1]
            candidates = []
            if not os.path.isabs(target):
                target = os.path.join(base, target)
            candidates.extend(sorted(glob.glob(target)))
            if candidates:
                for candidate in candidates:
                    result.extend(expand_imports(candidate, stack + [path]))
                continue
        result.append(line)
    return result


def expand_named_snippets(lines):
    """Expand reusable `(name) { ... }` Corefile snippets."""
    snippets = {}
    regular = []
    index = 0
    while index < len(lines):
        raw = lines[index]
        text = clean_line(raw)
        match = re.match(r"^\(([^()]+)\)\s*\{", text)
        if not match:
            regular.append(raw)
            index += 1
            continue
        name = match.group(1)
        depth = text.count("{") - text.count("}")
        body = []
        index += 1
        while index < len(lines) and depth > 0:
            item = lines[index]
            cleaned = clean_line(item)
            new_depth = depth + cleaned.count("{") - cleaned.count("}")
            is_outer_close = depth == 1 and new_depth == 0 and cleaned == "}"
            if not is_outer_close:
                body.append(item)
            depth = new_depth
            index += 1
        if depth != 0:
            raise EditError("Corefile snippet ({}) 缺少结束括号".format(name))
        snippets[name] = body

    def expand(items, stack=None):
        stack = stack or []
        result = []
        for raw in items:
            parts = tokens_for_line(raw) if clean_line(raw) else []
            if parts and parts[0] == "import" and len(parts) >= 2 and parts[1] in snippets:
                snippet = parts[1]
                if snippet in stack:
                    raise EditError("Corefile snippet 循环引用：{}".format(" -> ".join(stack + [snippet])))
                result.extend(expand(snippets[snippet], stack + [snippet]))
            else:
                result.append(raw)
        return result

    return expand(regular)


def parse_server_header(header):
    try:
        parts = shlex.split(header, comments=False, posix=True)
    except ValueError:
        parts = header.split()
    return [canonical_zone(item) for item in parts if item and not item.startswith("(")]


def discover_corefile(corefile):
    lines = expand_named_snippets(expand_imports(corefile))
    mappings = []
    root_dir = None
    current = None
    depth = 0
    plugin_stack = []

    for line_no, raw in enumerate(lines, 1):
        text = clean_line(raw)
        if not text:
            continue
        opens = text.count("{")
        closes = text.count("}")
        before = text.split("{", 1)[0].strip() if "{" in text else text

        if depth == 0 and opens:
            zones = parse_server_header(before)
            if not zones:
                current = None
            else:
                current = {
                    "zones": zones,
                    "bind": None,
                    "transfers": [],
                    "line": line_no,
                }
            depth += opens - closes
            plugin_stack = ["server"] if depth > 0 else []
            continue

        if depth > 0 and current is not None:
            parts = tokens_for_line(raw)
            at_server_level = depth == 1
            if at_server_level and parts:
                directive = parts[0]
                if directive == "root" and len(parts) >= 2:
                    root_dir = parts[1]
                elif directive == "bind" and len(parts) >= 2:
                    current["bind"] = parts[1]
                elif directive == "file" and len(parts) >= 2:
                    dbfile = parts[1]
                    explicit_zones = []
                    for item in parts[2:]:
                        if item == "{":
                            break
                        explicit_zones.append(canonical_zone(item))
                    zones = explicit_zones or list(current["zones"])
                    mappings.append({
                        "file": dbfile,
                        "zones": zones,
                        "server_zones": list(current["zones"]),
                        "bind": current["bind"],
                        "transfers": list(current["transfers"]),
                        "line": line_no,
                    })
                elif directive == "transfer" and opens:
                    plugin_stack.append("transfer")
            elif depth >= 2 and plugin_stack and plugin_stack[-1] == "transfer" and parts:
                if parts[0] == "to":
                    current["transfers"].extend(parts[1:])

            if closes:
                for _ in range(closes):
                    if plugin_stack:
                        plugin_stack.pop()
            depth += opens - closes
            if depth <= 0:
                if current is not None:
                    # A file directive earlier in the block may have appeared
                    # before bind/transfer; update those fields in mappings.
                    for mapping in mappings:
                        if mapping["line"] >= current["line"]:
                            if mapping["bind"] is None:
                                mapping["bind"] = current["bind"]
                            if not mapping["transfers"]:
                                mapping["transfers"] = list(current["transfers"])
                current = None
                depth = 0
                plugin_stack = []

    if not mappings:
        raise EditError("Corefile 中没有发现 file 插件配置")

    resolved = []
    for mapping in mappings:
        dbfile = mapping["file"]
        if not os.path.isabs(dbfile):
            if root_dir:
                dbfile = os.path.join(root_dir, dbfile)
            else:
                dbfile = os.path.join(os.path.dirname(os.path.abspath(corefile)), dbfile)
        mapping["file"] = os.path.abspath(os.path.normpath(dbfile))
        mapping["zones"] = [canonical_zone(zone) for zone in mapping["zones"]]
        resolved.append(mapping)
    return resolved


def logical_records(lines):
    """Yield (start, end-exclusive, text) for RFC1035 logical records."""
    i = 0
    while i < len(lines):
        text = clean_line(lines[i])
        if not text:
            i += 1
            continue
        if text.startswith("$"):
            yield i, i + 1, text
            i += 1
            continue
        start = i
        pieces = [text]
        parens = text.count("(") - text.count(")")
        i += 1
        while parens > 0 and i < len(lines):
            part = clean_line(lines[i])
            pieces.append(part)
            parens += part.count("(") - part.count(")")
            i += 1
        yield start, i, " ".join(pieces)


def record_tokens(text):
    text = text.replace("(", " ").replace(")", " ")
    try:
        return shlex.split(text, comments=False, posix=True)
    except ValueError:
        return text.split()


def find_zone_blocks(lines):
    origins = "."
    records = []
    for start, end, text in logical_records(lines):
        tokens = record_tokens(text)
        if not tokens:
            continue
        if tokens[0].upper() == "$ORIGIN" and len(tokens) >= 2:
            origins = canonical_zone(tokens[1])
            continue
        upper = [item.upper() for item in tokens]
        if "SOA" not in upper:
            continue
        soa_index = upper.index("SOA")
        if soa_index + 3 >= len(tokens):
            continue
        owner = absolute_name(tokens[0], origins)
        try:
            serial = int(tokens[soa_index + 3])
        except ValueError:
            continue
        serial_token = tokens[soa_index + 3]
        serial_line = start
        for candidate in range(start, end):
            if re.search(r"(?<!\d){}(?!\d)".format(re.escape(serial_token)), lines[candidate]):
                serial_line = candidate
                break
        records.append({
            "zone": canonical_zone(owner),
            "start": start,
            "soa_end": end,
            "serial": serial,
            "serial_token": serial_token,
            "serial_line": serial_line,
        })

    for index, block in enumerate(records):
        end = records[index + 1]["start"] if index + 1 < len(records) else len(lines)
        # Do not include the next zone's $ORIGIN/$TTL preamble in this block.
        while end > block["start"]:
            text = clean_line(lines[end - 1])
            if not text or text.upper().startswith("$ORIGIN") or text.upper().startswith("$TTL"):
                end -= 1
            else:
                break
        block["end"] = end
    return records


def choose_mapping(mappings, fqdn):
    candidates = []
    for mapping in mappings:
        for zone in mapping["zones"]:
            if in_zone(fqdn, zone):
                candidates.append((len(zone.rstrip(".")), mapping, zone))
    if not candidates:
        raise EditError("Corefile 中没有找到包含 {} 的 zone".format(fqdn))
    best_len = max(item[0] for item in candidates)
    best = [(mapping, zone) for length, mapping, zone in candidates if length == best_len]
    unique = {(item[0]["file"], item[1]) for item in best}
    if len(unique) > 1:
        details = ", ".join("{} [{}]".format(item[0]["file"], item[1]) for item in best)
        raise EditError("{} 同时匹配多个等长 zone，无法安全选择：{}".format(fqdn, details))
    return best[0]


def select_block(lines, expected_zone, mapping):
    blocks = find_zone_blocks(lines)
    expected_zone = canonical_zone(expected_zone)
    exact = [block for block in blocks if block["zone"] == expected_zone]
    if len(exact) == 1:
        return exact[0]
    if len(blocks) == 1:
        # A zone file with an @ SOA but no $ORIGIN can still be unambiguous
        # because Corefile's file directive names the zone explicitly.
        block = blocks[0]
        if block["zone"] in (".", expected_zone):
            block["zone"] = expected_zone
            return block
    if not blocks:
        raise EditError("{} 中没有找到可识别的 SOA zone".format(mapping["file"]))
    found = ", ".join(block["zone"] for block in blocks)
    raise EditError("{} 中找不到 zone {} 的 SOA，检测到：{}".format(mapping["file"], expected_zone, found))


def parse_ip(value):
    try:
        parsed = ipaddress.ip_address(value)
    except ValueError:
        raise EditError("IP 地址不合法：{}".format(value))
    return parsed, "A" if parsed.version == 4 else "AAAA"


def parse_fqdn(value):
    fqdn = presentation_name(value)
    if fqdn == "@" or not label_valid(fqdn):
        raise EditError("必须提供合法的完整域名 FQDN：{}".format(value))
    return fqdn


def parse_new_record(values, action):
    values = list(values)
    if len(values) == 1:
        try:
            values = shlex.split(values[0])
        except ValueError as exc:
            raise EditError("记录参数无法解析：{}".format(exc))
    if action == "add":
        if len(values) == 2:
            fqdn, ip = values
        elif len(values) == 3 and values[1].upper() in ("A", "AAAA"):
            fqdn, ip = values[0], values[2]
        else:
            raise EditError("add 用法：dns-edit add <完整域名> <IP>")
        fqdn = parse_fqdn(fqdn)
        parsed, rrtype = parse_ip(ip)
        return fqdn, rrtype, str(parsed)
    if len(values) not in (1, 2):
        raise EditError("del 用法：dns-edit del <完整域名> [IP]")
    fqdn = parse_fqdn(values[0])
    if len(values) == 2:
        parsed, rrtype = parse_ip(values[1])
        return fqdn, rrtype, str(parsed)
    return fqdn, None, None


def cli_positionals(items, options_with_values):
    """Return positional CLI tokens without trying to replace argparse."""
    result = []
    index = 0
    while index < len(items):
        token = items[index]
        if token == "--":
            result.extend(items[index + 1:])
            break
        if token in options_with_values:
            index += 2
            continue
        if any(token.startswith(option + "=") for option in options_with_values):
            index += 1
            continue
        if token.startswith("-"):
            index += 1
            continue
        result.append(token)
        index += 1
    return result


def cli_option_value(items, option, default=None):
    for index, token in enumerate(items):
        if token == option and index + 1 < len(items):
            return items[index + 1]
        if token.startswith(option + "="):
            return token.split("=", 1)[1]
    return default


def audit_event_for_argv(argv):
    """Describe one successful mutating command for the JSON-lines audit log."""
    if not argv or "--dry-run" in argv or "--help" in argv or "-h" in argv:
        return None
    action = argv[0]
    if action == "rollback":
        values = cli_positionals(argv[1:], {"--corefile"})
        try:
            steps = int(values[0]) if values else 1
        except ValueError:
            raise EditError("rollback 次数必须是 1-{} 的整数".format(HISTORY_LIMIT))
        return {
            "action": "ROLLBACK",
            "steps": steps,
            "corefile": resolve_corefile(cli_option_value(argv, "--corefile")),
        }
    if action in ("add", "del"):
        values = cli_positionals(argv[1:], {"--corefile"})
        fqdn, rrtype, value = parse_new_record(values, action)
        return {
            "action": "ADD_RECORD" if action == "add" else "DELETE_RECORD",
            "fqdn": fqdn,
            "rrtype": rrtype or "A/AAAA",
            "value": value or "*",
            "corefile": resolve_corefile(cli_option_value(argv, "--corefile")),
        }
    if action in ("addzone", "delzone"):
        value_options = {
            "--template-zone", "--corefile", "--primary-ip", "--secondary-ip",
            "--ttl", "--ssh-user", "--ssh-port", "--ssh-timeout",
            "--slave-corefile", "--slave-service",
        }
        values = cli_positionals(argv[1:], value_options)
        if len(values) >= 2:
            return {
                "action": "ADD_ZONE" if action == "addzone" else "DELETE_ZONE",
                "zone": canonical_zone(values[1]),
                "zone_target": os.path.abspath(os.path.normpath(values[0])),
                "corefile": resolve_corefile(cli_option_value(argv, "--corefile")),
            }
        return None
    if action == "splitblock":
        return {
            "action": "SPLIT_SERVER_BLOCKS",
            "corefile": resolve_corefile(cli_option_value(argv, "--corefile")),
        }
    if len(argv) >= 3 and argv[1] in ("add", "del"):
        return {
            "action": "LEGACY_ADD_RECORD" if argv[1] == "add" else "LEGACY_DELETE_RECORD",
            "zone_file": os.path.abspath(os.path.normpath(argv[0])),
            "record": argv[2],
        }
    return None


def line_record_key(line, zone):
    text = clean_line(line)
    if not text or text.startswith("$"):
        return None
    tokens = record_tokens(text)
    if len(tokens) < 2:
        return None
    upper = [token.upper() for token in tokens]
    rrtype = None
    rrindex = -1
    for candidate in ("A", "AAAA"):
        if candidate in upper:
            rrindex = upper.index(candidate)
            rrtype = candidate
            break
    if rrindex < 1 or rrindex + 1 >= len(tokens):
        return None
    owner = absolute_name(tokens[0], zone)
    value = tokens[rrindex + 1]
    try:
        value = str(ipaddress.ip_address(value))
    except ValueError:
        return None
    return owner, rrtype, value


def find_matching_lines(lines, block, fqdn, rrtype, ip_value):
    found = []
    wanted = canonical_name(fqdn)
    for index in range(block["start"], block["end"]):
        key = line_record_key(lines[index], block["zone"])
        if not key:
            continue
        if key[0] != wanted:
            continue
        if rrtype is not None and key[1] != rrtype:
            continue
        if ip_value is not None and key[2] != ip_value:
            continue
        found.append(index)
    return found


def set_serial(lines, block, new):
    old = block["serial"]
    if new <= old:
        raise EditError("新 serial 必须大于旧值 {}".format(old))
    if new > 9999999999:
        raise EditError("serial 已超过十位数字范围，拒绝修改")
    old_token = str(old)
    new_token = "{:010d}".format(new)
    line = lines[block["serial_line"]]
    updated, count = re.subn(r"(?<!\d){}(?!\d)".format(re.escape(old_token)), new_token, line, count=1)
    if count != 1:
        raise EditError("无法在 SOA 中定位 serial {}".format(old_token))
    lines[block["serial_line"]] = updated
    block["serial"] = new
    block["serial_token"] = new_token
    return old, new


def bump_serial(lines, block):
    return set_serial(lines, block, block["serial"] + 1)


def capture_zone_serial_floors(paths):
    """Remember the newest local serial seen before a rollback.

    Restoring historical bytes verbatim can lower an SOA serial. A secondary
    that already saw the newer serial will then reject the restored content.
    Keep the pre-rollback values as lower bounds so rollback can restore the
    old records while still publishing a strictly newer DNS version.
    """
    floors = {}
    for path in paths:
        if not os.path.isfile(path):
            continue
        try:
            lines = read_lines(path)
            blocks = find_zone_blocks(lines)
        except (OSError, EditError):
            continue
        normalized = os.path.abspath(os.path.normpath(path))
        for block in blocks:
            key = (normalized, canonical_zone(block["zone"]))
            floors[key] = max(floors.get(key, 0), int(block["serial"]))
    return floors


def advance_rollback_zone_serials(corefile, affected_paths, serial_floors):
    """Raise restored SOA serials above local and reachable Slave values."""
    affected = {
        os.path.abspath(os.path.normpath(path)) for path in affected_paths
    }
    mapping_by_key = {}
    try:
        mappings = discover_corefile(corefile)
    except (OSError, EditError):
        mappings = []
    for mapping in mappings:
        path = os.path.abspath(os.path.normpath(mapping["file"]))
        for zone in mapping.get("zones") or []:
            mapping_by_key[(path, canonical_zone(zone))] = mapping

    changes = []
    for path in sorted(affected):
        if not os.path.isfile(path):
            continue
        try:
            lines = read_lines(path)
            blocks = find_zone_blocks(lines)
        except (OSError, EditError):
            continue
        if not blocks:
            continue
        changed = False
        for block in blocks:
            zone = canonical_zone(block["zone"])
            floor = max(
                int(block["serial"]),
                int(serial_floors.get((path, zone), 0)),
            )
            mapping = mapping_by_key.get((path, zone))
            if mapping is not None:
                for target in mapping.get("transfers") or []:
                    server = usable_ip(target)
                    if not server:
                        continue
                    try:
                        _, remote_serial = query_soa(server, zone)
                    except Exception:
                        remote_serial = None
                    if remote_serial is not None:
                        floor = max(floor, int(remote_serial))
            old, new = set_serial(lines, block, floor + 1)
            changes.append((zone, path, old, new))
            changed = True
        if changed:
            atomic_write(path, lines, backup=False)
    return changes


def validate_block(lines, block, zone):
    checker = shutil.which("named-checkzone")
    if not checker:
        return True, "未找到 named-checkzone，跳过 zone 语法校验"
    fd, temp_path = tempfile.mkstemp(prefix="dns-edit-", suffix=".zone")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("$ORIGIN {}\n".format(canonical_zone(zone)))
            handle.writelines(lines[block["start"]:block["end"]])
        proc = subprocess.run(
            [checker, "-q", canonical_zone(zone), temp_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip().replace("\n", " | ")
            return False, detail or "named-checkzone 返回失败"
        return True, "zone 语法校验通过"
    finally:
        try:
            os.unlink(temp_path)
        except OSError:
            pass


def atomic_write(path, lines, backup=True, template_path=None):
    capture_history_before_write(path)
    directory = os.path.dirname(path) or "."
    exists = os.path.exists(path)
    if exists:
        current_stat = os.stat(path)
    elif template_path and os.path.exists(template_path):
        current_stat = os.stat(template_path)
    else:
        current_stat = None
    if backup and exists:
        shutil.copy2(path, path + ".bak")
    fd, temp_path = tempfile.mkstemp(prefix=".dns-edit-", dir=directory, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.writelines(lines)
            handle.flush()
            os.fsync(handle.fileno())
        mode = stat.S_IMODE(current_stat.st_mode) if current_stat else 0o644
        os.chmod(temp_path, mode)
        if current_stat is not None and hasattr(os, "chown"):
            try:
                os.chown(temp_path, current_stat.st_uid, current_stat.st_gid)
            except PermissionError:
                pass
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def privileged_systemctl_command(systemctl, *arguments):
    """Build a non-interactive systemctl command for root or an operator.

    Root can invoke systemctl directly.  A non-root operator must have the
    requested command configured as NOPASSWD in sudoers; ``-n`` deliberately
    prevents dns-edit from hanging on a password prompt.
    """
    command = [systemctl] + list(arguments)
    if os.geteuid() == 0:
        return command
    sudo = shutil.which("sudo")
    if not sudo:
        raise EditError(
            "当前用户不是 root 且找不到 sudo，无法执行 systemctl；"
            "请安装 sudo 并配置 NOPASSWD 权限"
        )
    return [sudo, "-n"] + command


def reload_settle_seconds():
    """Return the post-USR1 settle interval used to avoid coalesced reloads."""
    value = os.environ.get("DNS_EDIT_RELOAD_SETTLE_SECONDS", "3.0")
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise EditError("DNS_EDIT_RELOAD_SETTLE_SECONDS 必须是数字")
    if seconds < 0 or seconds > 30:
        raise EditError("DNS_EDIT_RELOAD_SETTLE_SECONDS 必须在 0-30 秒之间")
    return seconds


def reload_service(corefile_changed=False, corefile=None):
    """Reload zone data in-place, but restart when the Corefile changed.

    With every authoritative zone in its own server block, CoreDNS 1.14.6's
    USR1 reload observes the old and new SOA serial in the same process and
    emits the correct zone NOTIFY.  Restarting after an ordinary record edit
    loses that comparison state and can miss NOTIFY, so restart is reserved
    for Corefile topology changes such as addzone/delzone/splitblock.

    systemctl considers ExecReload complete as soon as SIGUSR1 is delivered,
    while CoreDNS finishes its in-process reload asynchronously. A second
    dns-edit command arriving immediately can otherwise have its signal
    coalesced and miss NOTIFY. Serialize service actions and keep the lock for
    a short settle interval after ordinary reloads.
    """
    systemctl = shutil.which("systemctl")
    if systemctl:
        action = "restart" if corefile_changed else "reload"
        command = privileged_systemctl_command(systemctl, action, "coredns")
        lock_root = history_directory(corefile)
        history_preflight(lock_root)
        service_lock = open(os.path.join(lock_root, ".coredns-reload.lock"), "a+")
        try:
            fcntl.flock(service_lock.fileno(), fcntl.LOCK_EX)
            proc = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
            )
            if proc.returncode == 0:
                if corefile_changed:
                    return "systemctl restart coredns 成功（Corefile 已重新加载）"
                seconds = reload_settle_seconds()
                if seconds:
                    time.sleep(seconds)
                return "systemctl reload coredns 成功（已触发 zone reload/NOTIFY）"
            detail = (proc.stderr or proc.stdout).strip().replace("\n", " | ")
            if os.geteuid() != 0:
                detail = "{}；请确认 sudoers 已允许 NOPASSWD systemctl {} coredns".format(
                    detail or "sudo 非交互执行失败", action
                )
            raise EditError("systemctl {} coredns 失败：{}".format(action, detail or "未知错误"))
        finally:
            service_lock.close()

    # Keep a best-effort fallback for minimal installations without systemd.
    # It refreshes local file zones, but cannot guarantee AXFR NOTIFY delivery.
    if corefile_changed:
        raise EditError("Corefile 已修改，但找不到 systemctl，无法安全 restart CoreDNS")
    pidof = shutil.which("pidof")
    if not pidof:
        raise EditError("找不到 systemctl 或 pidof，无法 restart CoreDNS")
    proc = subprocess.run(
        [pidof, "coredns"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
    )
    pids = proc.stdout.split()
    if not pids:
        raise EditError("未找到运行中的 coredns 进程")
    for pid in pids:
        os.kill(int(pid), signal.SIGUSR1)
    return "已向 coredns 发送 SIGUSR1（无 systemd，无法保证 AXFR NOTIFY）"



def ssh_destination(user, host):
    return "{}@{}".format(user, host) if user else host


def ssh_base_command(user, host, port, timeout):
    ssh = shutil.which("ssh")
    if not ssh:
        raise EditError("找不到 ssh，无法同步 Slave Corefile")
    return [
        ssh,
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout={}".format(timeout),
        "-p", str(port),
        ssh_destination(user, host),
    ]


def secondary_ssh_settings():
    """Return SSH/service settings used for automatic Slave refresh.

    Ordinary add/del/rollback commands do not expose the addzone-specific SSH
    flags.  Reuse the same environment variables so existing deployments can
    override the defaults without adding more command-line parameters.
    """
    user = os.environ.get("DNS_EDIT_SSH_USER", "root")
    try:
        port = int(os.environ.get("DNS_EDIT_SSH_PORT", "22"))
        timeout = int(os.environ.get("DNS_EDIT_SSH_TIMEOUT", "5"))
    except ValueError:
        raise EditError("DNS_EDIT_SSH_PORT 和 DNS_EDIT_SSH_TIMEOUT 必须是整数")
    if port <= 0 or timeout <= 0:
        raise EditError("SSH 端口和超时必须是正整数")
    service = os.environ.get("DNS_EDIT_SLAVE_SERVICE", "coredns").strip()
    if not service or not re.match(r"^[A-Za-z0-9_.@:-]+$", service):
        raise EditError("DNS_EDIT_SLAVE_SERVICE 包含非法字符")
    return user, port, timeout, service


def remote_secondary_service_action(host, action):
    """Run reload/restart on a Slave through non-interactive SSH."""
    if action not in ("reload", "restart"):
        raise EditError("不支持的 Slave 服务操作：{}".format(action))
    user, port, timeout, service = secondary_ssh_settings()
    script = """\
set -eu
action=$1
service=$2
if [ "$(id -u)" -eq 0 ]; then
    systemctl "$action" "$service"
else
    sudo -n systemctl "$action" "$service"
fi
"""
    command = ssh_base_command(user, host, port, timeout) + [
        "sh", "-s", "--", action, service,
    ]
    proc = subprocess.run(
        command,
        input=script,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().replace("\n", " | ")
        raise EditError(
            "SSH {} Slave {} 的 {} 失败：{}".format(
                ssh_destination(user, host), service, action,
                detail or "退出码 {}".format(proc.returncode),
            )
        )
    return (proc.stdout or "").strip()


def read_remote_corefile(user, host, port, timeout, path):
    command = ssh_base_command(user, host, port, timeout)
    command.extend(["cat", "--", path])
    proc = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().replace("\n", " | ")
        raise EditError("SSH 读取 {}:{} 失败：{}".format(host, path, detail or "退出码 {}".format(proc.returncode)))
    lines = proc.stdout.splitlines(True)
    if proc.stdout and lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    return lines


def top_level_server_zones(lines):
    """Return server-block zone names without expanding remote imports."""
    found = []
    depth = 0
    for raw in lines:
        text = clean_line(raw)
        if not text:
            continue
        opens = text.count("{")
        closes = text.count("}")
        if depth == 0 and opens:
            header = text.split("{", 1)[0].strip()
            try:
                found.extend(parse_server_header(header))
            except EditError:
                pass
        depth += opens - closes
        if depth < 0:
            depth = 0
    return found


def top_level_server_blocks(lines):
    """Return physical top-level server block spans and their zone headers."""
    blocks = []
    depth = 0
    current = None
    for index, raw in enumerate(lines):
        text = clean_line(raw)
        opens = text.count("{") if text else 0
        closes = text.count("}") if text else 0
        if depth == 0 and opens:
            header = text.split("{", 1)[0].strip()
            zones = parse_server_header(header)
            current = {"start": index, "end": None, "zones": zones}
        depth += opens - closes
        if current is not None and depth == 0:
            current["end"] = index + 1
            blocks.append(current)
            current = None
        if depth < 0:
            raise EditError("Corefile 大括号不匹配")
    if depth != 0:
        raise EditError("Corefile 大括号不匹配")
    return blocks


def remove_independent_remote_zone_block(lines, zone):
    """Remove exactly one one-zone secondary block from a remote Corefile."""
    zone = canonical_zone(zone)
    matches = [item for item in top_level_server_blocks(lines) if zone in item["zones"]]
    if not matches:
        return list(lines), False
    if len(matches) != 1:
        raise EditError("Slave Corefile 中 zone {} 出现多次，拒绝自动删除".format(zone))
    block = matches[0]
    if block["zones"] != [zone]:
        raise EditError("Slave zone {} 位于共享 server block，拒绝自动删除".format(zone))
    result = list(lines)
    start, end = block["start"], block["end"]
    if start > 0 and not result[start - 1].strip():
        start -= 1
    elif end < len(result) and not result[end].strip():
        end += 1
    del result[start:end]
    return result, True


def slave_zone_block(zone, slave_ip, master_ip):
    zone = canonical_zone(zone).rstrip(".")
    return [
        "{}:53 {{\n".format(zone),
        "    errors\n",
        "    log\n",
        "    health\n",
        "    ready\n",
        "    prometheus :9153\n",
        "    bind {}\n".format(slave_ip),
        "    cache 30\n",
        "    secondary {\n",
        "        transfer from {}\n".format(master_ip),
        "    }\n",
        "    transfer {\n",
        "        to *\n",
        "    }\n",
        "}\n",
    ]


def prepare_slave_sync(args, zone, master_ip, secondary_ips):
    """Read Slave Corefiles and prepare secondary blocks before local writes."""
    if not getattr(args, "sync_slave", False):
        return []
    targets = []
    for item in secondary_ips or []:
        target = usable_ip(item)
        if target and target != usable_ip(master_ip) and target not in targets:
            targets.append(target)
    if not targets:
        message = "没有可通过 SSH 同步的 Slave transfer IP"
        if getattr(args, "require_slave_sync", False):
            raise EditError(message)
        print("[WARN] {}，继续只修改 Master".format(message))
        return []
    plans = []
    for target in targets:
        try:
            old_lines = read_remote_corefile(
                args.ssh_user, target, args.ssh_port, args.ssh_timeout,
                args.slave_corefile,
            )
            zones = top_level_server_zones(old_lines)
            if canonical_zone(zone) in zones:
                print("[INFO] Slave {} 已包含 zone {}，跳过重复 Corefile 配置".format(target, canonical_zone(zone)))
                plans.append({"host": target, "old": old_lines, "new": None, "already": True})
                continue
            if any(clean_line(line).split(None, 1)[0] == "import" for line in old_lines if clean_line(line)):
                raise EditError("Slave Corefile 含 import，无法安全判断未展开的 zone 配置")
            new_lines = list(old_lines)
            if new_lines and new_lines[-1].strip():
                new_lines.append("\n")
            new_lines.extend(slave_zone_block(zone, target, master_ip))
            plans.append({"host": target, "old": old_lines, "new": new_lines, "already": False})
            print("[PLAN] Slave {} Corefile={} 将增加 secondary zone {}".format(
                target, args.slave_corefile, canonical_zone(zone)))
            print(format_diff(
                "ssh://{}@{}:{}".format(args.ssh_user, target, args.slave_corefile),
                old_lines, new_lines,
            ).rstrip())
        except Exception as exc:
            if getattr(args, "require_slave_sync", False):
                raise EditError("准备同步 Slave {} 失败：{}".format(target, exc))
            print("[WARN] 准备同步 Slave {} 失败：{}；继续只修改 Master".format(target, exc))
    return plans


def prepare_slave_delete(args, zone, secondary_ips):
    """Read Slave Corefiles and prepare removal of one independent block."""
    if not getattr(args, "sync_slave", False):
        return []
    targets = []
    for item in secondary_ips or []:
        target = usable_ip(item)
        if target and target not in targets:
            targets.append(target)
    if not targets:
        message = "没有可通过 SSH 同步的 Slave transfer IP"
        if getattr(args, "require_slave_sync", False):
            raise EditError(message)
        print("[WARN] {}，继续只修改 Master".format(message))
        return []
    plans = []
    for target in targets:
        try:
            old_lines = read_remote_corefile(
                args.ssh_user, target, args.ssh_port, args.ssh_timeout,
                args.slave_corefile,
            )
            if any(clean_line(line).split(None, 1)[0] == "import" for line in old_lines if clean_line(line)):
                raise EditError("Slave Corefile 含 import，无法安全判断未展开的 zone 配置")
            new_lines, removed = remove_independent_remote_zone_block(old_lines, zone)
            if not removed:
                print("[INFO] Slave {} 已不包含 zone {}，跳过 Corefile 删除".format(target, canonical_zone(zone)))
                plans.append({"host": target, "old": old_lines, "new": None, "already": True})
                continue
            plans.append({"host": target, "old": old_lines, "new": new_lines, "already": False})
            print("[PLAN] Slave {} Corefile={} 将删除 secondary zone {}".format(
                target, args.slave_corefile, canonical_zone(zone)))
            print(format_diff(
                "ssh://{}@{}:{}".format(args.ssh_user, target, args.slave_corefile),
                old_lines, new_lines,
            ).rstrip())
        except Exception as exc:
            if getattr(args, "require_slave_sync", False):
                raise EditError("准备删除 Slave {} 配置失败：{}".format(target, exc))
            print("[WARN] 准备删除 Slave {} 配置失败：{}；继续只修改 Master".format(target, exc))
    return plans


def apply_remote_corefile(user, host, port, timeout, path, service, lines, backup, restart):
    """Atomically install a remote Corefile and optionally restart its service."""
    payload = base64.b64encode("".join(lines).encode("utf-8")).decode("ascii")
    restart_flag = "1" if restart else "0"
    backup_flag = "1" if backup else "0"
    script = """set -eu
path={path}
service={service}
restart_flag={restart_flag}
backup_flag={backup_flag}
lock_path="$path.lock"
exec 9>"$lock_path"
flock -x 9
rollback=$(mktemp "${{path}}.dns-edit-rollback.XXXXXX")
old_present=0
if [ -f "$path" ]; then
    cp -p "$path" "$rollback"
    old_present=1
fi
tmp=$(mktemp "${{path}}.dns-edit-tmp.XXXXXX")
printf '%s' {payload} | base64 -d > "$tmp"
if [ -f "$path" ]; then
    chmod --reference="$path" "$tmp" 2>/dev/null || chmod 0644 "$tmp"
else
    chmod 0644 "$tmp"
fi
if [ "$backup_flag" = 1 ] && [ -f "$path" ]; then
    cp -p "$path" "$path.bak"
fi
mv "$tmp" "$path"
restart_service() {{
    if [ "$(id -u)" -eq 0 ]; then
        systemctl restart "$service"
    else
        sudo -n systemctl restart "$service"
    fi
}}
if [ "$restart_flag" = 1 ]; then
    if ! restart_service; then
        if [ "$old_present" = 1 ]; then
            cp -p "$rollback" "$path"
            restart_service || true
        fi
        rm -f "$rollback"
        exit 1
    fi
fi
rm -f "$rollback"
printf '%s\\n' 'dns-edit remote Corefile update succeeded'
""".format(
        path=shlex.quote(path),
        service=shlex.quote(service),
        restart_flag=restart_flag,
        backup_flag=backup_flag,
        payload=shlex.quote(payload),
    )
    command = ssh_base_command(user, host, port, timeout) + ["bash", "-s"]
    proc = subprocess.run(
        command,
        input=script,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().replace("\n", " | ")
        raise EditError("SSH 写入/重启 Slave {} 失败：{}".format(host, detail or "退出码 {}".format(proc.returncode)))
    return proc.stdout.strip()


def apply_slave_sync(args, plans):
    if not getattr(args, "sync_slave", False):
        return
    for plan in plans:
        if plan.get("already") or plan.get("new") is None:
            continue
        host = plan["host"]
        try:
            detail = apply_remote_corefile(
                args.ssh_user, host, args.ssh_port, args.ssh_timeout,
                args.slave_corefile, args.slave_service, plan["new"],
                backup=not args.no_backup,
                restart=not args.no_reload,
            )
            if args.no_reload:
                print("[OK] Slave {} Corefile 已更新，未 restart Slave CoreDNS（--no-reload）".format(host))
            else:
                print("[OK] Slave {} Corefile 已更新并 restart：{}".format(host, detail or "成功"))
        except Exception as exc:
            if getattr(args, "require_slave_sync", False):
                raise EditError(str(exc))
            print("[WARN] {}；Master 已完成，Slave 请手工同步 Corefile".format(exc))


def query_soa(server, zone):
    """Return the authoritative SOA owner and serial for an exact zone query."""
    dig = shutil.which("dig")
    if not dig:
        return None, None
    proc = subprocess.run(
        [dig, "@{}".format(server), canonical_zone(zone), "SOA", "+noall", "+answer", "+time=2", "+tries=1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
    )
    if proc.returncode != 0:
        return None, None
    expected_zone = canonical_zone(zone)
    for line in proc.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 7 and fields[3].upper() == "SOA" and fields[6].isdigit():
            return canonical_zone(fields[0]), int(fields[6])
    return None, None


def verify_local(mapping, zone, expected_serial, timeout=60, interval=2):
    """Poll the live DNS answer until the expected SOA is visible.

    CoreDNS's file/reload plugin may notice an mtime change on its periodic
    scan rather than immediately when systemd sends SIGUSR1.  A single
    immediate query can therefore produce a false warning after a successful
    write.
    """
    server = mapping.get("bind")
    if not server or server in ("lo", "localhost"):
        server = "127.0.0.1"
    if not re.match(r"^[0-9a-fA-F:.]+$", server):
        return False, "未能从 Corefile 识别本地 bind 地址，跳过 SOA 校验"
    expected_zone = canonical_zone(zone)
    deadline = time.time() + max(0, timeout)
    last_message = "无法查询本地 SOA，拒绝把 reload 视为成功"
    while True:
        owner, serial = query_soa(server, zone)
        if owner is not None and serial is not None:
            if owner == expected_zone and serial == expected_serial:
                return True, "本地 {} SOA owner/serial 已确认为 {}/{}".format(expected_zone, owner, serial)
            if owner != expected_zone:
                last_message = "CoreDNS 返回了 {} 的 SOA（查询目标 {}），说明 zone 文件/运行配置串区".format(owner, expected_zone)
            else:
                last_message = "本地 {} SOA serial={}，预期={}；请检查 CoreDNS 是否加载了独立 zone 文件".format(expected_zone, serial, expected_serial)
        if time.time() >= deadline:
            return False, last_message
        time.sleep(min(interval, max(0, deadline - time.time())))


def verify_secondaries(mapping, zone, expected_serial, timeout=0, interval=1):
    """Check every usable transfer target for the expected zone serial."""
    targets = []
    for item in mapping.get("transfers") or []:
        server = usable_ip(item)
        if server and server not in targets:
            targets.append(server)
    if not targets:
        return True, "zone {} 未配置可查询的 Slave transfer 地址".format(canonical_zone(zone))
    if not shutil.which("dig"):
        return None, "找不到 dig，跳过 Slave SOA 自动校验"

    expected_zone = canonical_zone(zone)
    deadline = time.time() + max(0, timeout)
    last = {}
    while True:
        pending = []
        for server in targets:
            owner, serial = query_soa(server, expected_zone)
            last[server] = (owner, serial)
            if owner != expected_zone or serial != expected_serial:
                pending.append(server)
        if not pending:
            return True, "Slave {} 的 {} serial 均已同步为 {}".format(
                ",".join(targets), expected_zone, expected_serial
            )
        if time.time() >= deadline:
            detail = ", ".join(
                "{}={}/{}".format(server, last[server][0] or "-", last[server][1] or "-")
                for server in pending
            )
            return False, "Slave SOA 尚未同步：{}，预期 {}/{}".format(
                detail, expected_zone, expected_serial
            )
        time.sleep(min(interval, max(0, deadline - time.time())))


def ensure_secondary_sync(mapping, zone, expected_serial, corefile=None):
    """Verify Slave serials and actively refresh a Slave after missed NOTIFY.

    Re-sending SIGUSR1 to the Master is not sufficient: CoreDNS can retain the
    new serial after the first reload while having emitted no NOTIFY, so a
    second Master reload has no old/new serial transition to announce.  A
    secondary reload makes the secondary query the primary SOA and request
    AXFR itself.  Restart is kept as a final fallback when reload succeeds but
    the serial still does not advance.
    """
    verified, message = verify_secondaries(mapping, zone, expected_serial)
    if verified is True:
        print("[OK] {}".format(message))
        return True
    if verified is None:
        print("[WARN] {}".format(message))
        return None

    targets = []
    for item in mapping.get("transfers") or []:
        server = usable_ip(item)
        if server and server not in targets:
            targets.append(server)

    print("[WARN] {}；自动通过 SSH reload Slave CoreDNS 主动拉取".format(message))
    refreshed = []
    for server in targets:
        try:
            detail = remote_secondary_service_action(server, "reload")
            refreshed.append(server)
            print("[OK] Slave {} CoreDNS reload 成功{}".format(
                server, "：{}".format(detail) if detail else ""
            ))
        except Exception as exc:
            print("[WARN] {}".format(exc))
    verified, message = verify_secondaries(
        mapping, zone, expected_serial, timeout=10, interval=1
    )
    if verified is True:
        print("[OK] {}".format(message))
        return True
    if verified is None:
        print("[WARN] {}".format(message))
        return None

    # A successful reload normally causes an immediate SOA check.  If the
    # configured service has an ineffective ExecReload, restart only the
    # secondary; restarting the primary would again lose its serial history.
    restart_targets = refreshed or targets
    print("[WARN] {}；自动 restart Slave CoreDNS 后再校验一次".format(message))
    for server in restart_targets:
        try:
            detail = remote_secondary_service_action(server, "restart")
            print("[OK] Slave {} CoreDNS restart 成功{}".format(
                server, "：{}".format(detail) if detail else ""
            ))
        except Exception as exc:
            print("[WARN] {}".format(exc))
    verified, message = verify_secondaries(
        mapping, zone, expected_serial, timeout=20, interval=1
    )
    print("[{}] {}".format("OK" if verified else "WARN", message))
    return verified


def records_for_block(lines, block):
    """Return printable RFC1035 records contained in one detected SOA block."""
    records = []
    for start, _, text in logical_records(lines):
        if start < block["start"] or start >= block["end"]:
            continue
        tokens = record_tokens(text)
        if not tokens or tokens[0].startswith("$"):
            continue
        records.append(text.strip())
    return records


def address_records_for_block(lines, block):
    """Return normalized A/AAAA records without SOA/NS infrastructure data."""
    records = []
    zone = canonical_zone(block["zone"])
    for start, _, text in logical_records(lines):
        if start < block["start"] or start >= block["end"]:
            continue
        tokens = record_tokens(text)
        if not tokens or tokens[0].startswith("$"):
            continue
        upper = [item.upper() for item in tokens]
        rrindex = -1
        rrtype = None
        for candidate in ("A", "AAAA"):
            if candidate in upper:
                rrindex = upper.index(candidate)
                rrtype = candidate
                break
        if rrindex < 1 or rrindex + 1 >= len(tokens):
            continue
        try:
            value = str(ipaddress.ip_address(tokens[rrindex + 1]))
        except ValueError:
            continue
        owner = tokens[0]
        if owner == "@":
            fqdn = zone
        elif owner.endswith("."):
            fqdn = owner
        elif zone == ".":
            fqdn = owner + "."
        else:
            fqdn = "{}.{}".format(owner, zone)
        records.append({
            "fqdn": fqdn,
            "canonical_fqdn": canonical_name(fqdn),
            "rrtype": rrtype,
            "value": value,
        })
    return records


def inspect_zone_file(path, zone):
    """Inspect one zone in a file without making list fail on a broken mapping."""
    if not os.path.exists(path):
        return {"status": "missing", "serial": None, "records": [], "error": "文件不存在"}
    if not os.path.isfile(path):
        return {"status": "invalid", "serial": None, "records": [], "error": "不是普通文件"}
    try:
        lines = read_lines(path)
        blocks = find_zone_blocks(lines)
        expected = canonical_zone(zone)
        matches = [item for item in blocks if canonical_zone(item["zone"]) == expected]
        if len(matches) == 1:
            block = matches[0]
        elif len(blocks) == 1 and canonical_zone(blocks[0]["zone"]) == ".":
            # Corefile can provide the origin for an @ SOA zone file.
            block = dict(blocks[0])
            block["zone"] = expected
        elif not blocks:
            return {"status": "invalid", "serial": None, "records": [], "error": "未找到 SOA"}
        else:
            found = ", ".join(item["zone"] for item in blocks)
            return {
                "status": "invalid",
                "serial": None,
                "records": [],
                "error": "无法唯一定位 zone；检测到 {}".format(found),
            }
        return {
            "status": "ok",
            "serial": block["serial"],
            "records": records_for_block(lines, block),
            "error": None,
        }
    except EditError as exc:
        return {"status": "unreadable", "serial": None, "records": [], "error": str(exc)}


def print_zone_listing(zone, mapping, inspection, source=None):
    print("- zone: {}".format(zone))
    if source:
        print("  source: {}".format(source))
        print("  runtime: {}".format(mapping["file"]))
        print("  runtime_status: {}".format("ok" if os.path.isfile(mapping["file"]) else "missing"))
    else:
        print("  file: {}".format(mapping["file"]))
    print("  file_status: {}".format(inspection["status"]))
    print("  serial: {}".format(inspection["serial"] if inspection["serial"] is not None else "-"))
    print("  bind: {}".format(mapping.get("bind") or "-"))
    transfers = [item for item in mapping.get("transfers") or [] if item not in ("*",)]
    print("  transfer_to: {}".format(", ".join(transfers) if transfers else "-"))
    if inspection.get("error"):
        print("  error: {}".format(inspection["error"]))
    records = inspection["records"]
    print("  records ({}):".format(len(records)))
    if records:
        for record in records:
            print("    {}".format(record))
    else:
        print("    -")


def print_mappings(corefile, mappings, zone_filter=None):
    print("Corefile: {}".format(corefile))
    print("Mode: direct-zone-files")
    shown = 0
    for mapping in mappings:
        for zone in mapping["zones"]:
            zone = canonical_zone(zone)
            if zone_filter and zone != zone_filter:
                continue
            inspection = inspect_zone_file(mapping["file"], zone)
            print_zone_listing(zone, mapping, inspection)
            shown += 1
    if zone_filter and not shown:
        raise EditError("Corefile 中没有找到 zone {}".format(zone_filter))


def print_address_records(mappings, source=None, name_filter=None):
    """Print only A/AAAA records; a loaded zone filter shows the whole zone."""
    wanted = canonical_name(name_filter) if name_filter else None
    loaded_zones = {
        canonical_zone(zone)
        for mapping in mappings
        for zone in mapping.get("zones") or []
    }
    zone_filter = wanted if wanted in loaded_zones else None
    found = []
    seen = set()
    for mapping in mappings:
        for zone in mapping["zones"]:
            zone = canonical_zone(zone)
            if zone_filter and zone != zone_filter:
                continue
            path = source or mapping["file"]
            inspection = inspect_zone_file(path, zone)
            if inspection["status"] != "ok":
                raise EditError("无法读取 zone {} 的记录：{}".format(
                    zone, inspection.get("error") or inspection["status"]
                ))
            lines = read_lines(path)
            blocks = find_zone_blocks(lines)
            matches = [item for item in blocks if canonical_zone(item["zone"]) == zone]
            if len(matches) == 1:
                block = matches[0]
            elif len(blocks) == 1 and canonical_zone(blocks[0]["zone"]) == ".":
                # Corefile supplies the origin for an @ SOA file without $ORIGIN.
                block = dict(blocks[0])
                block["zone"] = zone
            else:
                raise EditError("无法唯一定位 zone {} 的记录".format(zone))
            for record in address_records_for_block(lines, block):
                if wanted and not zone_filter and record["canonical_fqdn"] != wanted:
                    continue
                key = (record["canonical_fqdn"], record["rrtype"], record["value"])
                if key in seen:
                    continue
                seen.add(key)
                found.append(record)
    found.sort(key=lambda item: (item["canonical_fqdn"], item["rrtype"], item["value"]))
    for record in found:
        print("{} {}".format(record["fqdn"].rstrip("."), record["value"]))
    if not found:
        if name_filter:
            print("[INFO] 未找到 {} 对应的 A/AAAA 记录".format(name_filter))
        else:
            print("[INFO] 未找到 A/AAAA 记录")


def lock_for(path):
    lock_path = path + ".lock"
    handle = open(lock_path, "a+")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    return handle


def require_delete_confirmation(fqdn, records, bulk, assume_yes=False):
    if assume_yes:
        return
    if not sys.stdin.isatty():
        raise EditError("删除操作需要交互确认；人工执行请在终端运行，自动化执行请显式加 --yes")
    print("[HIGH RISK] 即将删除以下记录：")
    for record in records:
        print("  {}".format(record))
    entered = input("确认删除以上记录？[y/N] ").strip().lower()
    if entered not in ("y", "yes"):
        raise EditError("未确认，已取消删除")


def legacy_main(argv):
    if len(argv) < 3:
        raise EditError("用法：dns-edit <zone-file> <add|del> <record-line>")
    assume_yes = "--yes" in argv[3:] or "-y" in argv[3:]
    zone_file, action, record = argv[0], argv[1], argv[2]
    if action not in ("add", "del"):
        raise EditError("action 必须是 add 或 del")
    if not os.path.isfile(zone_file):
        raise EditError("zone 文件不存在：{}".format(zone_file))
    lock = lock_for(zone_file)
    try:
        lines = read_lines(zone_file)
        blocks = find_zone_blocks(lines)
        if not blocks:
            raise EditError("zone 文件中没有找到 SOA")
        block = blocks[0]
        if action == "add":
            lines.insert(block["end"], record + ("\n" if not record.endswith("\n") else ""))
            # Insertion before the calculated end keeps later zone blocks intact.
            block["end"] += 1
        else:
            target = record.strip()
            removed = []
            for index in range(block["start"], block["end"]):
                if clean_line(lines[index]) == target:
                    removed.append(index)
            if not removed:
                raise EditError("未找到要删除的整行记录，未修改文件")
            require_delete_confirmation(record, [clean_line(lines[index]) for index in removed], bulk=False, assume_yes=assume_yes)
            for index in reversed(removed):
                del lines[index]
                block["end"] -= 1
        old, new = bump_serial(lines, block)
        ok, detail = validate_block(lines, block, block["zone"])
        if not ok:
            raise EditError("zone 校验失败，未修改文件：{}".format(detail))
        atomic_write(zone_file, lines)
        print("[OK] {} {}，serial {} -> {}，{}".format(action, zone_file, old, new, detail))
        print("[WARN] 兼容旧接口未自动解析 Corefile；推荐使用 dns-edit {} <FQDN> <IP>".format(action))
        reload_service()
    finally:
        lock.close()
    return 0



SOURCE_MARKER_PREFIX = "# dns-edit-source:"


def find_source_marker(corefile, lines=None):
    """Return the absolute source path declared in a Corefile marker, if any."""
    lines = read_lines(corefile) if lines is None else lines
    found = []
    base = os.path.dirname(os.path.abspath(corefile))
    for raw in lines:
        text = raw.strip()
        if not text.startswith(SOURCE_MARKER_PREFIX):
            continue
        value = text[len(SOURCE_MARKER_PREFIX):].strip()
        if not value:
            raise EditError("Corefile 的 dns-edit-source 标记为空")
        try:
            parts = shlex.split(value, comments=False, posix=True)
        except ValueError as exc:
            raise EditError("Corefile 的 dns-edit-source 标记无法解析：{}".format(exc))
        if len(parts) != 1:
            raise EditError("Corefile 的 dns-edit-source 标记只能包含一个文件路径")
        path = parts[0]
        if not os.path.isabs(path):
            path = os.path.join(base, path)
        found.append(os.path.abspath(os.path.normpath(path)))
    if len(found) > 1:
        raise EditError("Corefile 中存在多个 dns-edit-source 标记")
    return found[0] if found else None


def set_source_marker(corefile, lines, source):
    """Add or replace the source marker without disturbing Corefile directives."""
    source = os.path.abspath(os.path.normpath(source))
    marker = "{} {}\n".format(SOURCE_MARKER_PREFIX, source)
    result = []
    inserted = False
    for raw in lines:
        if raw.strip().startswith(SOURCE_MARKER_PREFIX):
            if not inserted:
                result.append(marker)
                inserted = True
            continue
        result.append(raw)
    if not inserted:
        result.insert(0, marker)
    return result


def clear_source_marker(lines):
    """Remove the legacy single-source marker when switching to direct files."""
    return [raw for raw in lines if not raw.strip().startswith(SOURCE_MARKER_PREFIX)]


def runtime_dir_for(source):
    return os.path.join(os.path.dirname(os.path.abspath(source)), ".dns-edit-runtime")


def runtime_zone_path(source, zone):
    base = os.path.splitext(os.path.basename(os.path.abspath(source)))[0]
    suffix = canonical_zone(zone).rstrip(".") or "root"
    return os.path.join(runtime_dir_for(source), "{}.{}.db".format(base, suffix))


def source_block_map(lines):
    blocks = find_zone_blocks(lines)
    result = {}
    for block in blocks:
        zone = canonical_zone(block["zone"])
        if zone in result:
            raise EditError("源文件中存在重复的 $ORIGIN/SOA zone：{}".format(zone))
        result[zone] = block
    return result


def source_runtime_plan(source, source_lines, mappings):
    """Compile one source block per Corefile zone into its runtime file."""
    blocks = source_block_map(source_lines)
    if not blocks:
        raise EditError("源文件中没有找到可识别的 SOA/$ORIGIN 块：{}".format(source))
    normalized = []
    seen = set()
    for mapping in mappings:
        zones = [canonical_zone(item) for item in mapping.get("zones") or []]
        if len(zones) != 1:
            raise EditError("单源模式要求每条 file 指令只加载一个 zone：{}".format(mapping["file"]))
        zone = zones[0]
        if zone in seen:
            raise EditError("Corefile 中重复加载 zone：{}".format(zone))
        if zone not in blocks:
            raise EditError("源文件缺少 Corefile 已加载的 zone：{}".format(zone))
        seen.add(zone)
        block = blocks[zone]
        extracted = extract_zone_block(source_lines, block)
        parsed = find_zone_blocks(extracted)
        if len(parsed) != 1 or canonical_zone(parsed[0]["zone"]) != zone:
            raise EditError("无法从源文件安全编译 zone：{}".format(zone))
        header = [
            "; AUTO-GENERATED BY dns-edit\n",
            "; SOURCE: {}\n".format(os.path.abspath(source)),
            "; DO NOT EDIT THIS FILE MANUALLY\n",
        ]
        new_lines = header + extracted
        parsed_runtime = find_zone_blocks(new_lines)
        if len(parsed_runtime) != 1:
            raise EditError("生成运行文件包含多个 SOA：{}".format(zone))
        ok, detail = validate_block(new_lines, parsed_runtime[0], zone)
        if not ok:
            raise EditError("zone {} 校验失败：{}".format(zone, detail))
        normalized.append({
            "zone": zone,
            "path": runtime_zone_path(source, zone),
            "lines": new_lines,
            "serial": block["serial"],
            "detail": detail,
        })
    extra = sorted(set(blocks) - seen)
    if extra:
        raise EditError("源文件包含 Corefile 未加载的 zone：{}".format(", ".join(extra)))
    return normalized


def runtime_corefile_lines(corefile, lines, entries, source):
    """Point direct file directives at generated runtime files."""
    result = list(lines)
    source = os.path.abspath(os.path.normpath(source))
    for entry in entries:
        zones = [canonical_zone(item) for item in entry.get("zones") or []]
        if len(zones) != 1:
            raise EditError("单源模式要求每条 file 指令只加载一个 zone：{}".format(entry["raw_file"]))
        path = runtime_zone_path(source, zones[0])
        replace_core_line(result, entry["file_index"], ["file", path, zones[0]], entry["file_has_block"])
    return result


def direct_source_entries(corefile):
    lines, entries = parse_corefile_for_edit(corefile)
    if not entries:
        raise EditError("Corefile 中没有可直接修改的 file 指令；单源模式不支持仅通过 import/snippet 写回")
    return lines, entries


def source_mode_context(corefile, mappings=None):
    marker = find_source_marker(corefile)
    if not marker:
        return None
    mappings = discover_corefile(corefile) if mappings is None else mappings
    direct_lines, direct_entries = direct_source_entries(corefile)
    direct_keys = {(item["file"], tuple(item["zones"])) for item in direct_entries}
    discovered_keys = {(item["file"], tuple(item["zones"])) for item in mappings}
    if direct_keys != discovered_keys:
        raise EditError("Corefile 的 file 映射无法与实际配置一一对应，单源模式拒绝继续")
    if not os.path.isfile(marker):
        raise EditError("Corefile 标记的源文件不存在：{}".format(marker))
    source_lines = read_lines(marker)
    plan = source_runtime_plan(marker, source_lines, mappings)
    expected = {item["zone"]: item["path"] for item in plan}
    for mapping in mappings:
        zone = canonical_zone(mapping["zones"][0]) if len(mapping["zones"]) == 1 else None
        if zone is None or mapping["file"] != expected[zone]:
            raise EditError("Corefile 的运行文件与源文件编译结果不一致，请先执行 enablesource 重新生成")
    return {
        "source": marker,
        "source_lines": source_lines,
        "mappings": mappings,
        "direct_lines": direct_lines,
        "direct_entries": direct_entries,
        "plan": plan,
    }


def changes_for_runtime_plan(plan, source, old_runtime=None):
    changes = []
    old_runtime = old_runtime or {}
    for item in plan:
        path = item["path"]
        previous = old_runtime.get(path)
        if previous is None and os.path.exists(path):
            previous = read_lines(path)
        changes.append((path, previous, item["lines"], source))
    return changes


def parse_corefile_for_edit(corefile):
    """Return directly editable file-plugin mappings from one physical Corefile.

    Discovery supports imports/snippets, but editing them blindly can change many
    server blocks. Zone-module commands therefore modify only a file directive
    and its server header that are both physically present in the selected
    Corefile. If discovery found the zone file only through an import/snippet,
    the caller receives a clear refusal instead of a risky guess.
    """
    lines = read_lines(corefile)
    entries = []
    current = None
    depth = 0
    plugin_stack = []

    for index, raw in enumerate(lines):
        text = clean_line(raw)
        if not text:
            continue
        opens = text.count("{")
        closes = text.count("}")
        before = text.split("{", 1)[0].strip() if "{" in text else text

        if depth == 0 and opens:
            zones = parse_server_header(before)
            current = {
                "header_index": index,
                "end_index": None,
                "server_zones": zones,
                "bind": None,
                "transfers": [],
                "root": None,
                "files": [],
            } if zones else None
            depth += opens - closes
            plugin_stack = ["server"] if depth > 0 else []
            if depth == 0 and current is not None:
                current["end_index"] = index + 1
                entries.extend(current["files"])
                current = None
            continue

        if depth > 0 and current is not None:
            parts = tokens_for_line(raw)
            at_server_level = depth == 1
            if at_server_level and parts:
                directive = parts[0]
                if directive == "root" and len(parts) >= 2:
                    current["root"] = parts[1]
                elif directive == "bind" and len(parts) >= 2:
                    current["bind"] = parts[1]
                elif directive == "file" and len(parts) >= 2:
                    explicit = []
                    for item in parts[2:]:
                        if item == "{":
                            break
                        explicit.append(canonical_zone(item))
                    raw_path = parts[1]
                    resolved = raw_path
                    if not os.path.isabs(resolved):
                        base = current["root"] or os.path.dirname(os.path.abspath(corefile))
                        resolved = os.path.join(base, resolved)
                    entry = {
                        "source": os.path.abspath(corefile),
                        "header_index": current["header_index"],
                        "server_end_index": None,
                        "file_index": index,
                        "raw_file": raw_path,
                        "file": os.path.abspath(os.path.normpath(resolved)),
                        "server_zones": list(current["server_zones"]),
                        "explicit_zones": explicit,
                        "zones": explicit or list(current["server_zones"]),
                        "bind": current["bind"],
                        "transfers": list(current["transfers"]),
                        "file_has_block": opens > 0,
                    }
                    current["files"].append(entry)
                elif directive == "transfer" and opens:
                    plugin_stack.append("transfer")
            elif depth >= 2 and plugin_stack and plugin_stack[-1] == "transfer" and parts:
                if parts[0] == "to":
                    current["transfers"].extend(parts[1:])

            if closes:
                for _ in range(closes):
                    if plugin_stack:
                        plugin_stack.pop()
            depth += opens - closes
            if depth <= 0:
                for entry in current["files"]:
                    entry["server_end_index"] = index + 1
                    entry["bind"] = current["bind"]
                    entry["transfers"] = list(current["transfers"])
                entries.extend(current["files"])
                current = None
                depth = 0
                plugin_stack = []

    return lines, entries


def choose_editable_zone_file(corefile, zone_file):
    zone_file = os.path.abspath(os.path.normpath(zone_file))
    lines, direct = parse_corefile_for_edit(corefile)
    matches = [entry for entry in direct if entry["file"] == zone_file]
    if len(matches) == 1:
        return lines, matches[0]
    if len(matches) > 1:
        raise EditError("Corefile 中同一 zone 文件出现多次，无法安全自动修改：{}".format(zone_file))

    discovered = [item for item in discover_corefile(corefile) if item["file"] == zone_file]
    if discovered:
        raise EditError(
            "目标 zone 文件通过 Corefile import/snippet 加载，当前无法安全定位应修改的物理配置；"
            "请将对应 server block/file 指令放在 {} 中或人工修改 Corefile".format(corefile)
        )
    raise EditError("Corefile 未加载指定的 zone 文件：{}".format(zone_file))


def core_zone_token(zone, original_tokens):
    zone = canonical_zone(zone).rstrip(".")
    port = None
    for token in original_tokens:
        value = token
        if value.startswith("dns://"):
            value = value[6:]
        match = re.search(r":(\d+)$", value)
        if match:
            port = match.group(1)
            break
    return "{}:{}".format(zone, port) if port else zone


def replace_core_line(lines, index, tokens, has_open_brace=False):
    indent = re.match(r"^\s*", lines[index]).group(0)
    suffix = " {" if has_open_brace else ""
    lines[index] = indent + " ".join(tokens) + suffix + "\n"


def update_corefile_zone(lines, entry, zone, action):
    """Remove one dedicated zone mapping from a Corefile server block."""
    zone = canonical_zone(zone)
    if action != "delzone":
        raise EditError("addzone 必须创建独立 zone 文件，不能追加到共享 file 指令")
    result = list(lines)
    server_zones = list(entry["server_zones"])
    file_zones = list(entry["zones"])
    is_root = "." in server_zones

    if zone not in file_zones:
        raise EditError("Corefile 的目标 file 指令中没有 zone {}".format(zone))
    new_file_zones = [item for item in file_zones if item != zone]
    new_server_zones = list(server_zones) if is_root else [item for item in server_zones if item != zone]

    if not new_file_zones:
        if entry["file_has_block"]:
            raise EditError("file 插件使用了子配置块，删除最后一个 zone 时拒绝自动删除，请人工修改 Corefile")
        only_file = True
        _, direct_entries = parse_corefile_for_edit(entry["source"])
        for other in direct_entries:
            if other["header_index"] == entry["header_index"] and other["file_index"] != entry["file_index"]:
                only_file = False
                break
        if not is_root and not new_server_zones and only_file:
            del result[entry["header_index"]:entry["server_end_index"]]
            return result
        del result[entry["file_index"]]
    else:
        file_tokens = ["file", entry["raw_file"]] + new_file_zones
        replace_core_line(result, entry["file_index"], file_tokens, entry["file_has_block"])

    if not is_root and new_server_zones:
        header_text = clean_line(lines[entry["header_index"]]).split("{", 1)[0].strip()
        original = shlex.split(header_text, comments=False, posix=True)
        kept = []
        for token in original:
            if canonical_zone(token) != zone:
                kept.append(token)
        replace_core_line(result, entry["header_index"], kept, True)
    return result


def dedicated_zone_path(source, zone):
    """Derive a sibling one-zone file path from the operator supplied file."""
    source = os.path.abspath(source)
    root, ext = os.path.splitext(source)
    if not ext:
        root, ext = source, ".db"
    safe_zone = canonical_zone(zone).rstrip(".")
    return "{}.{}{}".format(root, safe_zone, ext)


def direct_zone_path(zone_dir, zone):
    """Return the visible per-zone file used by direct-file mode."""
    safe_zone = canonical_zone(zone).rstrip(".") or "root"
    return os.path.join(os.path.abspath(os.path.normpath(zone_dir)), "db.{}".format(safe_zone))


def raw_sibling_path(entry, path):
    if os.path.isabs(entry["raw_file"]):
        return os.path.abspath(path)
    parent = os.path.dirname(entry["raw_file"])
    return os.path.join(parent, os.path.basename(path)) if parent else os.path.basename(path)


SINGLETON_CLONE_PLUGINS = frozenset(("health", "ready", "prometheus", "reload", "pprof"))


def server_level_directive_spans(lines, header_index, end_index):
    """Return top-level plugin spans inside one physical server block."""
    spans = []
    depth = 0
    active = None
    for index in range(header_index, end_index):
        text = clean_line(lines[index])
        opens = text.count("{") if text else 0
        closes = text.count("}") if text else 0
        if index == header_index:
            depth += opens - closes
            continue
        if depth == 1 and text and not text.startswith("}"):
            parts = tokens_for_line(lines[index])
            if parts:
                active = [parts[0], index, None]
        depth += opens - closes
        if active is not None and depth == 1:
            active[2] = index + 1
            spans.append(tuple(active))
            active = None
    return spans


def cloned_zone_server_block(lines, entry, zone, zone_path, keep_singletons=False):
    """Clone one server block into a one-zone/one-file server block."""
    if entry["file_has_block"]:
        raise EditError("file 插件使用子配置块，无法安全克隆为独立 zone 配置块")
    start = entry["header_index"]
    end = entry["server_end_index"]
    _, entries = parse_corefile_for_edit(entry["source"])
    siblings = [item for item in entries if item["header_index"] == start]
    if any(item.get("file_has_block") for item in siblings):
        raise EditError("模板 server block 中存在带子配置块的 file 插件，无法安全克隆")

    singleton_indexes = set()
    if not keep_singletons:
        for plugin, span_start, span_end in server_level_directive_spans(lines, start, end):
            if plugin in SINGLETON_CLONE_PLUGINS:
                singleton_indexes.update(range(span_start, span_end))

    sibling_file_indexes = {item["file_index"] for item in siblings}
    header_text = clean_line(lines[start]).split("{", 1)[0].strip()
    original_tokens = shlex.split(header_text, comments=False, posix=True)
    header_indent = re.match(r"^\s*", lines[start]).group(0)
    file_indent = re.match(r"^\s*", lines[entry["file_index"]]).group(0)
    zone = canonical_zone(zone)
    block = []
    for index in range(start, end):
        if index == start:
            block.append("{}{} {{\n".format(header_indent, core_zone_token(zone, original_tokens)))
        elif index == entry["file_index"]:
            block.append("{}file {} {}\n".format(
                file_indent, raw_sibling_path(entry, zone_path), zone
            ))
        elif index in sibling_file_indexes or index in singleton_indexes:
            continue
        else:
            block.append(lines[index])
    if not block or clean_line(block[-1]) != "}":
        raise EditError("无法完整克隆 Corefile server block")
    return block


def append_server_block(lines, block, after_index=None):
    """Insert a server block with one readable blank-line separator."""
    result = list(lines)
    insert_at = len(result) if after_index is None else after_index
    addition = list(block)
    if insert_at > 0 and result[insert_at - 1].strip():
        addition.insert(0, "\n")
    if insert_at < len(result) and result[insert_at].strip():
        addition.append("\n")
    result[insert_at:insert_at] = addition
    return result


def add_dedicated_corefile_zone(lines, entry, zone, zone_path, existing_zone=None):
    """Add a new visible zone as an independent Corefile server block."""
    block = cloned_zone_server_block(lines, entry, zone, zone_path, keep_singletons=False)
    return append_server_block(lines, block, entry["server_end_index"])


def split_shared_server_blocks_plan(corefile):
    """Split safe multi-zone file server blocks into one block per zone."""
    lines, entries = parse_corefile_for_edit(corefile)
    by_header = {}
    for entry in entries:
        by_header.setdefault(entry["header_index"], []).append(entry)

    replacements = []
    migrated = []
    for header_index, siblings in sorted(by_header.items()):
        server_zones = list(siblings[0].get("server_zones") or [])
        if len(server_zones) <= 1:
            continue
        if "." in server_zones:
            raise EditError("根 zone server block 含多个 file 指令，无法安全自动拆分")
        if any(item.get("file_has_block") for item in siblings):
            raise EditError("共享 server block 中存在带子配置块的 file 插件，无法安全自动拆分")
        if any(len(item.get("zones") or []) != 1 for item in siblings):
            raise EditError(
                "共享 server block 仍含一个 file 指令加载多个 zone；请先使用 dns-edit splitzone 拆分 zone 文件"
            )
        by_zone = {}
        for item in siblings:
            item_zone = canonical_zone(item["zones"][0])
            if item_zone in by_zone:
                raise EditError("共享 server block 中 zone {} 存在重复 file 映射".format(item_zone))
            by_zone[item_zone] = item
        canonical_headers = [canonical_zone(item) for item in server_zones]
        if set(canonical_headers) != set(by_zone):
            raise EditError(
                "共享 server block 的 header zone 与 file 映射不一致，拒绝自动拆分：{}"
                .format(", ".join(canonical_headers))
            )

        blocks = []
        for position, item_zone in enumerate(canonical_headers):
            item = by_zone[item_zone]
            blocks.append(cloned_zone_server_block(
                lines, item, item_zone, item["file"], keep_singletons=(position == 0)
            ))
            migrated.append((item_zone, item["file"]))
        replacement = []
        for position, block in enumerate(blocks):
            if position:
                replacement.append("\n")
            replacement.extend(block)
        replacements.append((header_index, siblings[0]["server_end_index"], replacement))

    if not replacements:
        return lines, lines, []
    result = list(lines)
    for start, end, replacement in reversed(replacements):
        result[start:end] = replacement
    return lines, result, migrated


def validate_independent_server_blocks(corefile, lines, expected):
    """Verify migrated zone mappings each occupy a one-zone server block."""
    directory = os.path.dirname(os.path.abspath(corefile)) or "."
    fd, temp_path = tempfile.mkstemp(prefix=".dns-edit-Corefile-", dir=directory, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.writelines(lines)
        _, entries = parse_corefile_for_edit(temp_path)
        actual = {(canonical_zone(item["zones"][0]), item["file"]): item for item in entries if len(item.get("zones") or []) == 1}
        for zone, path in expected:
            item = actual.get((canonical_zone(zone), os.path.abspath(path)))
            if item is None:
                raise EditError("拆分后未找到 zone {} 到 {} 的 file 映射".format(zone, path))
            if item.get("server_zones") != [canonical_zone(zone)]:
                raise EditError("拆分后 zone {} 仍未使用独立 server block".format(zone))
    finally:
        try:
            os.unlink(temp_path)
        except OSError:
            pass


def splitblock_main(argv):
    parser = argparse.ArgumentParser(description="将 Master Corefile 共享 zone 配置块拆成每 zone 独立块")
    parser.add_argument("--corefile")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-reload", action="store_true")
    parser.add_argument("--no-backup", action="store_true")
    parser.add_argument("-y", "--yes", dest="assume_yes", action="store_true", help="跳过高风险确认")
    args = parser.parse_args(argv)
    corefile = resolve_corefile(args.corefile)
    if not os.path.isfile(corefile):
        raise EditError("Corefile 不存在：{}".format(corefile))
    old_lines, new_lines, migrated = split_shared_server_blocks_plan(corefile)
    if not migrated:
        print("[OK] Corefile 中没有需要拆分的共享 zone server block")
        return 0
    validate_independent_server_blocks(corefile, new_lines, migrated)
    print("[HIGH RISK] 即将拆分 Corefile 中的共享 zone server block：")
    for zone, path in migrated:
        print("  - {} -> {}".format(zone, path))
    print(format_diff(corefile, old_lines, new_lines).rstrip())
    if args.dry_run:
        print("[DRY-RUN] 未修改 Corefile，未 restart CoreDNS")
        return 0
    require_yes_confirmation("拆分 Corefile 共享 zone 配置块", args.assume_yes)
    lock = lock_for(corefile)
    try:
        atomic_write(corefile, new_lines, backup=not args.no_backup)
        if args.no_reload:
            print("[OK] Corefile 已拆分，未 restart CoreDNS（--no-reload）")
            return 0
        try:
            print("[OK] {}".format(reload_service(corefile_changed=True)))
        except Exception as exc:
            atomic_write(corefile, old_lines, backup=False)
            try:
                reload_service(corefile_changed=True)
            except Exception:
                pass
            raise EditError("Corefile 拆分后 restart 失败，已恢复原配置：{}".format(exc))
        print("[OK] 已将 {} 个 zone 调整为独立 Corefile server block".format(len(migrated)))
        return 0
    finally:
        lock.close()


def replace_shared_file_mapping(lines, entry, zone_paths):
    """Replace one shared multi-zone file directive with one file per zone."""
    if entry["file_has_block"]:
        raise EditError("共享 file 插件使用子配置块，无法自动拆分")
    result = list(lines)
    indent = re.match(r"^\s*", lines[entry["file_index"]]).group(0)
    directives = [
        "{}file {} {}\n".format(indent, raw_sibling_path(entry, path), canonical_zone(zone))
        for zone, path in zone_paths
    ]
    result[entry["file_index"]:entry["file_index"] + 1] = directives
    return result

def block_delete_span(lines, block):
    start = block["start"]
    while start > 0:
        text = clean_line(lines[start - 1])
        if not text or text.upper().startswith("$ORIGIN") or text.upper().startswith("$TTL"):
            start -= 1
            continue
        break
    end = block["end"]
    while end < len(lines) and not clean_line(lines[end]):
        end += 1
    return start, end


def serial_for_new_zone():
    return int(datetime.datetime.now().strftime("%Y%m%d") + "01")


def previous_zone_serial(path, zone):
    """Read the last backed-up serial for a zone being recreated."""
    backup = path + ".bak"
    if not os.path.isfile(backup):
        return None
    try:
        blocks = find_zone_blocks(read_lines(backup))
    except (OSError, EditError):
        return None
    wanted = canonical_zone(zone)
    serials = [block["serial"] for block in blocks
               if canonical_zone(block["zone"]) == wanted]
    return max(serials) if serials else None


def serial_floor_for_new_zone(path, zone, secondary_ips=None):
    """Choose a serial floor from backups and still-serving secondaries."""
    floor = previous_zone_serial(path, zone)
    for target in secondary_ips or []:
        server = usable_ip(target)
        if not server:
            continue
        try:
            _, remote_serial = query_soa(server, zone)
        except Exception:
            remote_serial = None
        if remote_serial is not None:
            floor = remote_serial if floor is None else max(floor, remote_serial)
    return floor


def usable_ip(value):
    if not value or value in ("*", "lo", "localhost"):
        return None
    value = value.strip("[]")
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def build_zone_block(zone, primary_ip, secondary_ips=None, ttl=3600, minimum_serial=None):
    zone = canonical_zone(zone)
    primary_ip = usable_ip(primary_ip)
    if not primary_ip:
        raise EditError("无法从 Corefile bind 推导主节点 IP；请使用 --primary-ip 明确指定")
    secondaries = []
    for item in secondary_ips or []:
        parsed = usable_ip(item)
        if parsed and parsed != primary_ip and parsed not in secondaries:
            secondaries.append(parsed)
    primary_type = "A" if ipaddress.ip_address(primary_ip).version == 4 else "AAAA"
    serial = serial_for_new_zone()
    if minimum_serial is not None:
        serial = max(serial, int(minimum_serial) + 1)
    lines = [
        "$ORIGIN {}\n".format(zone),
        "$TTL {}\n".format(ttl),
        "@   IN  SOA  ns1.{} admin.{} (\n".format(zone, zone),
        "        {} ; serial (YYYYMMDDnn)\n".format(serial),
        "        3600       ; refresh\n",
        "        1800       ; retry\n",
        "        604800     ; expire\n",
        "        {}       ; minimum\n".format(ttl),
        "        )\n",
        "    IN  NS   ns1.{}\n".format(zone),
    ]
    for index in range(len(secondaries)):
        lines.append("    IN  NS   ns{}.{}\n".format(index + 2, zone))
    lines.append("\nns1 IN  {}    {}\n".format(primary_type, primary_ip))
    for index, ip in enumerate(secondaries, 2):
        rrtype = "A" if ipaddress.ip_address(ip).version == 4 else "AAAA"
        lines.append("ns{} IN  {}    {}\n".format(index, rrtype, ip))
    return lines, serial


def format_diff(path, old_lines, new_lines):
    return "".join(difflib.unified_diff(
        old_lines, new_lines,
        fromfile=path,
        tofile=path + " (new)",
    ))


def validate_corefile_plan(corefile, new_lines, zone_file, zone, action):
    directory = os.path.dirname(os.path.abspath(corefile)) or "."
    fd, temp_path = tempfile.mkstemp(prefix=".dns-edit-Corefile-", dir=directory, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.writelines(new_lines)
        try:
            mappings = discover_corefile(temp_path)
        except EditError as exc:
            if action == "delzone" and "没有发现 file 插件配置" in str(exc):
                mappings = []
            else:
                raise
        matches = [
            item for item in mappings
            if item["file"] == os.path.abspath(zone_file) and zone in item["zones"]
        ]
        if action == "addzone" and not matches:
            raise EditError("Corefile 修改后未能发现新 zone {} 到 {} 的映射".format(zone, zone_file))
        if action == "delzone" and matches:
            raise EditError("Corefile 修改后仍存在 zone {} 到 {} 的映射".format(zone, zone_file))
    finally:
        try:
            os.unlink(temp_path)
        except OSError:
            pass


def require_zone_delete_confirmation(zone, preview, assume_yes=False):
    if assume_yes:
        return
    if not sys.stdin.isatty():
        raise EditError("删除 $ORIGIN 块需要交互确认；自动化执行请显式加 --yes")
    print("[HIGH RISK] 即将删除完整 $ORIGIN 块并同步修改 Corefile：")
    print(preview.rstrip())
    entered = input("请输入完整 zone {} 确认删除（其他输入取消）： ".format(zone)).strip()
    if canonical_zone(entered) != zone:
        raise EditError("确认内容不匹配，已取消删除")


def write_transaction(changes, backup=True):
    """Apply replace/create/delete changes and restore all files on failure.

    Each change is (path, old_lines_or_None, new_lines[, template_path]).
    ``old_lines=None`` means the path is expected to be absent and is removed
    during rollback; ``new_lines=None`` means delete an existing path.
    """
    written = []
    try:
        for change in changes:
            path, old_lines, new_lines = change[:3]
            template_path = change[3] if len(change) > 3 else None
            if new_lines is None:
                if old_lines is None or not os.path.exists(path):
                    raise EditError("删除目标文件不存在：{}".format(path))
                capture_history_before_write(path)
                if backup:
                    shutil.copy2(path, path + ".bak")
                os.unlink(path)
            else:
                if old_lines is None and os.path.exists(path):
                    raise EditError("目标文件已存在，拒绝覆盖：{}".format(path))
                parent = os.path.dirname(path) or "."
                if not os.path.isdir(parent):
                    os.makedirs(parent)
                atomic_write(path, new_lines, backup=backup, template_path=template_path)
            written.append((path, old_lines, new_lines))
    except Exception as exc:
        for path, old_lines, new_lines in reversed(written):
            try:
                if old_lines is None:
                    if os.path.exists(path):
                        os.unlink(path)
                else:
                    parent = os.path.dirname(path) or "."
                    if not os.path.isdir(parent):
                        os.makedirs(parent)
                    atomic_write(path, old_lines, backup=False)
            except Exception:
                pass
        raise EditError("写入失败，已尝试回滚：{}".format(exc))


def rollback_transaction(changes):
    for change in reversed(changes):
        path, old_lines = change[:2]
        try:
            if old_lines is None:
                if os.path.exists(path):
                    os.unlink(path)
            else:
                parent = os.path.dirname(path) or "."
                if not os.path.isdir(parent):
                    os.makedirs(parent)
                atomic_write(path, old_lines, backup=False)
        except Exception:
            pass


def extract_zone_block(lines, block):
    start, end = block_delete_span(lines, block)
    extracted = list(lines[start:end])
    while extracted and not clean_line(extracted[0]):
        extracted.pop(0)
    while extracted and not clean_line(extracted[-1]):
        extracted.pop()
    if extracted and not extracted[-1].endswith("\n"):
        extracted[-1] += "\n"
    return extracted


def ensure_single_runtime_zone(zone_file, blocks, mapping=None):
    if len(blocks) > 1:
        found = ", ".join(block["zone"] for block in blocks)
        raise EditError(
            "检测到一个 CoreDNS file 文件包含多个 SOA/$ORIGIN（{}）。CoreDNS 1.14.6 会把运行时 SOA 串到最后一个块；"
            "请先执行 dns-edit splitzone {}".format(found, zone_file)
        )
    if mapping is not None and len(mapping.get("zones") or []) > 1:
        raise EditError(
            "Corefile 的一个 file 指令把 {} 映射给多个 zone（{}），但该文件不是多 SOA 可拆分格式；"
            "请改为每个 zone 一条独立 file 指令".format(zone_file, ", ".join(mapping["zones"]))
        )


def choose_directory_template(corefile, zone, template_zone=None):
    """Choose a directly editable file mapping whose server block is cloned."""
    lines, entries = parse_corefile_for_edit(corefile)
    candidates = [
        item for item in entries
        if len(item.get("zones") or []) == 1 and not item.get("file_has_block")
    ]
    if not candidates:
        raise EditError("Corefile 中没有可作为 addzone 模板的独立 file 指令")

    if template_zone:
        wanted = canonical_zone(template_zone)
        matched = [item for item in candidates if canonical_zone(item["zones"][0]) == wanted]
        if len(matched) != 1:
            raise EditError("--template-zone 无法唯一定位 Corefile zone：{}".format(wanted))
        return lines, matched[0]

    parents = [item for item in candidates if in_zone(zone, canonical_zone(item["zones"][0]))]
    if parents:
        parents.sort(key=lambda item: len(canonical_zone(item["zones"][0])), reverse=True)
        best_len = len(canonical_zone(parents[0]["zones"][0]))
        best = [item for item in parents if len(canonical_zone(item["zones"][0])) == best_len]
        if len(best) == 1:
            return lines, best[0]

    by_server = {}
    for item in candidates:
        by_server.setdefault(item["header_index"], []).append(item)
    if len(by_server) == 1:
        return lines, next(iter(by_server.values()))[0]
    raise EditError(
        "Corefile 中存在多个可编辑 server block，无法判断新 zone 应继承哪个 bind/transfer；"
        "请使用 --template-zone 指定模板 zone"
    )


def directory_addzone_main(args, corefile, zone_dir, zone):
    """Create one visible zone file in zone_dir and add it to Corefile."""
    if find_source_marker(corefile):
        raise EditError(
            "Corefile 仍处于单源 runtime 模式；请先执行 dns-edit enabledirect {} --corefile {}"
            .format(zone_dir, corefile)
        )
    mappings = discover_corefile(corefile)
    for mapping in mappings:
        if zone in mapping.get("zones", []):
            raise EditError("zone {} 已在 Corefile 中加载：{}".format(zone, mapping["file"]))
    core_lines, entry = choose_directory_template(corefile, zone, args.template_zone)
    new_zone_path = direct_zone_path(zone_dir, zone)
    if os.path.exists(new_zone_path):
        raise EditError("新 zone 文件已存在，拒绝覆盖：{}".format(new_zone_path))
    primary = args.primary_ip or entry.get("bind")
    secondary = list(args.secondary_ip) or list(entry.get("transfers") or [])
    serial_floor = serial_floor_for_new_zone(new_zone_path, zone, secondary)
    new_zone_lines, serial = build_zone_block(
        zone, primary, secondary, args.ttl, minimum_serial=serial_floor
    )
    new_blocks = find_zone_blocks(new_zone_lines)
    ok, detail = validate_block(new_zone_lines, new_blocks[0], zone)
    if not ok:
        raise EditError("新 zone 校验失败，未修改文件：{}".format(detail))
    existing_zone = canonical_zone(entry["zones"][0])
    new_core_lines = add_dedicated_corefile_zone(core_lines, entry, zone, new_zone_path, existing_zone)
    validate_corefile_plan(corefile, new_core_lines, new_zone_path, zone, "addzone")
    print("[PLAN] action=addzone zone={} zone-dir={} new-zone-file={}".format(zone, zone_dir, new_zone_path))
    print("[PLAN] 同步修改 Corefile={}".format(corefile))
    print("[CHECK] {}；新 zone serial={}".format(detail, serial))
    print(format_diff(new_zone_path, [], new_zone_lines).rstrip())
    print(format_diff(corefile, core_lines, new_core_lines).rstrip())
    slave_plans = prepare_slave_sync(args, zone, primary, secondary)
    if args.dry_run:
        print("[DRY-RUN] 未创建 zone 文件、未修改 Corefile、未 restart CoreDNS")
        return 0

    lock = lock_for(corefile)
    changes = [
        (new_zone_path, None, new_zone_lines, entry["file"]),
        (corefile, core_lines, new_core_lines),
    ]
    try:
        write_transaction(changes, backup=not args.no_backup)
        if args.no_reload:
            try:
                apply_slave_sync(args, slave_plans)
            except Exception as exc:
                rollback_transaction(changes)
                raise EditError("Slave Corefile 同步失败，已恢复 Master 文件：{}".format(exc))
            print("[OK] 新 zone 文件和 Corefile 已更新，未 restart CoreDNS（--no-reload）")
            return 0
        try:
            print("[OK] {}".format(reload_service(corefile_changed=True)))
            verify_mapping = dict(entry)
            verify_mapping["file"] = new_zone_path
            verify_mapping["zones"] = [zone]
            verified, message = verify_local(verify_mapping, zone, serial)
            print("[{}] {}".format("OK" if verified else "ERROR", message))
            if not verified:
                raise EditError("新 zone 已写入但运行态 SOA 校验失败")
            apply_slave_sync(args, slave_plans)
        except Exception as exc:
            rollback_transaction(changes)
            try:
                reload_service(corefile_changed=True)
            except Exception:
                pass
            raise EditError("新增直接 zone 文件失败，已恢复 Corefile 并删除新文件：{}".format(exc))
        if entry.get("transfers") and not args.sync_slave:
            targets = [item for item in entry["transfers"] if usable_ip(item)]
            if targets:
                print("[INFO] transfer targets: {}；Slave 还需包含 zone {} 的 secondary 配置；或使用 --sync-slave 自动尝试".format(", ".join(targets), zone))
        return 0
    finally:
        lock.close()


def enabledirect_main(argv):
    """Migrate one source/runtime installation to visible per-zone files."""
    parser = argparse.ArgumentParser(description="将单源 runtime 模式迁移为可见的每 zone 独立文件")
    parser.add_argument("action", choices=("enabledirect",))
    parser.add_argument("zone_dir", help="迁移后保存独立 zone 文件的目录")
    parser.add_argument("--corefile")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-reload", action="store_true")
    parser.add_argument("--no-backup", action="store_true")
    args = parser.parse_args(argv)
    corefile = resolve_corefile(args.corefile)
    zone_dir = os.path.abspath(os.path.normpath(args.zone_dir))
    if not os.path.isfile(corefile):
        raise EditError("Corefile 不存在：{}".format(corefile))
    source = find_source_marker(corefile)
    if not source:
        raise EditError("Corefile 没有 dns-edit-source 标记，当前已经是直接 zone 文件模式")
    ctx = source_mode_context(corefile)
    source_lines = ctx["source_lines"]
    blocks = source_block_map(source_lines)
    direct_lines = list(ctx["direct_lines"])
    direct_entries = ctx["direct_entries"]
    mapping_by_zone = {}
    for entry in direct_entries:
        if len(entry.get("zones") or []) != 1:
            raise EditError("直接文件迁移要求每条 file 指令只加载一个 zone：{}".format(entry["raw_file"]))
        zone = canonical_zone(entry["zones"][0])
        if zone in mapping_by_zone:
            raise EditError("Corefile 中重复加载 zone：{}".format(zone))
        mapping_by_zone[zone] = entry
    if set(mapping_by_zone) != set(blocks):
        raise EditError("source 块和 Corefile zone 映射不一致，拒绝迁移")

    new_core_lines = list(direct_lines)
    migrations = []
    seen_paths = set()
    for zone in sorted(mapping_by_zone):
        entry = mapping_by_zone[zone]
        old_runtime = entry["file"]
        new_path = direct_zone_path(zone_dir, zone)
        if new_path in seen_paths or os.path.exists(new_path):
            raise EditError("迁移目标文件已存在，拒绝覆盖：{}".format(new_path))
        seen_paths.add(new_path)
        extracted = extract_zone_block(source_lines, blocks[zone])
        parsed = find_zone_blocks(extracted)
        if len(parsed) != 1 or canonical_zone(parsed[0]["zone"]) != zone:
            raise EditError("无法提取 zone {} 的唯一 SOA 块".format(zone))
        ok, detail = validate_block(extracted, parsed[0], zone)
        if not ok:
            raise EditError("zone {} 校验失败：{}".format(zone, detail))
        replace_core_line(new_core_lines, entry["file_index"], ["file", new_path, zone], entry["file_has_block"])
        migrations.append((zone, old_runtime, new_path, extracted, detail))
    new_core_lines = clear_source_marker(new_core_lines)
    validate_corefile_plan(corefile, new_core_lines, migrations[0][2], migrations[0][0], "addzone")

    print("[PLAN] action=enabledirect source={} zone-dir={} zones={}".format(source, zone_dir, len(migrations)))
    print("[PLAN] source 文件保留为迁移备份，不再由 CoreDNS 或 dns-edit 运行时使用")
    print(format_diff(corefile, ctx["direct_lines"], new_core_lines).rstrip())
    for zone, old_runtime, new_path, extracted, detail in migrations:
        print("[PLAN] {}: {} -> {}".format(zone, old_runtime, new_path))
        print("[CHECK] {}".format(detail))
        print(format_diff(new_path, [], extracted).rstrip())
    if args.dry_run:
        print("[DRY-RUN] 未创建独立 zone 文件、未删除 runtime、未修改 Corefile、未 restart CoreDNS")
        return 0

    lock_paths = sorted(set([corefile] + [item[1] for item in migrations]))
    locks = [lock_for(path) for path in lock_paths]
    changes = []
    for zone, old_runtime, new_path, extracted, _ in migrations:
        changes.append((new_path, None, extracted, old_runtime))
    changes.append((corefile, ctx["direct_lines"], new_core_lines))
    for _, old_runtime, _, _, _ in migrations:
        changes.append((old_runtime, read_lines(old_runtime), None))
    try:
        write_transaction(changes, backup=not args.no_backup)
        if args.no_reload:
            print("[OK] 独立 zone 文件和 Corefile 已更新，runtime 文件已删除，未 restart CoreDNS（--no-reload）")
            return 0
        try:
            print("[OK] {}".format(reload_service(corefile_changed=True)))
            new_mappings = discover_corefile(corefile)
            by_zone = {canonical_zone(item["zones"][0]): item for item in new_mappings if len(item.get("zones") or []) == 1}
            all_ok = True
            for zone, _, new_path, _, _ in migrations:
                verify_mapping = dict(by_zone[zone])
                verify_mapping["file"] = new_path
                verify_mapping["zones"] = [zone]
                expected_serial = find_zone_blocks(read_lines(new_path))[0]["serial"]
                verified, message = verify_local(verify_mapping, zone, expected_serial)
                print("[{}] {}".format("OK" if verified else "ERROR", message))
                all_ok = all_ok and verified
            if not all_ok:
                raise EditError("迁移后运行态 SOA 校验失败")
        except Exception as exc:
            rollback_transaction(changes)
            try:
                reload_service(corefile_changed=True)
            except Exception:
                pass
            raise EditError("迁移到直接 zone 文件模式失败，已恢复 source/runtime/Corefile：{}".format(exc))
        return 0
    finally:
        for handle in reversed(locks):
            handle.close()


def zone_module_main(argv):
    parser = argparse.ArgumentParser(description="管理独立 zone 文件并同步 Corefile")
    parser.add_argument("action", choices=("addzone", "delzone", "splitzone"))
    parser.add_argument("zone_file", help="已加载的模板文件，或 addzone/delzone 使用的目标 zone 目录")
    parser.add_argument("zone", nargs="?", help="完整 zone 名，例如 sse.csindex；splitzone 不需要")
    parser.add_argument("--template-zone", help="目录 addzone 时指定要继承 bind/transfer 的现有 zone")
    parser.add_argument("--corefile")
    parser.add_argument("--primary-ip", help="新 zone 的 ns1 地址；默认从 Corefile bind 推导")
    parser.add_argument("--secondary-ip", action="append", default=[], help="新 zone 的 ns2/ns3 地址，可重复")
    parser.add_argument("--ttl", type=int, default=3600)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-reload", action="store_true")
    parser.add_argument("--no-backup", action="store_true")
    parser.add_argument("--sync-slave", action="store_true", help="addzone/delzone 时通过 SSH 同步 Slave Corefile")
    parser.add_argument("--require-slave-sync", action="store_true", help="要求所有 Slave 同步成功，否则回滚本次 Master 变更")
    parser.add_argument("--ssh-user", default=os.environ.get("DNS_EDIT_SSH_USER", "root"), help="Slave SSH 用户，默认 root")
    parser.add_argument("--ssh-port", type=int, default=int(os.environ.get("DNS_EDIT_SSH_PORT", "22")), help="Slave SSH 端口，默认 22")
    parser.add_argument("--ssh-timeout", type=int, default=int(os.environ.get("DNS_EDIT_SSH_TIMEOUT", "5")), help="SSH 连接超时秒数，默认 5")
    parser.add_argument("--slave-corefile", default=os.environ.get("DNS_EDIT_SLAVE_COREFILE", "/etc/coredns/Corefile"), help="Slave Corefile 路径")
    parser.add_argument("--slave-service", default=os.environ.get("DNS_EDIT_SLAVE_SERVICE", "coredns"), help="Slave systemd 服务名")
    parser.add_argument("-y", "--yes", dest="assume_yes", action="store_true", help="跳过删除确认，仅用于明确的自动化场景")
    args = parser.parse_args(argv)
    if args.require_slave_sync:
        args.sync_slave = True
    if args.ssh_port <= 0 or args.ssh_timeout <= 0:
        raise EditError("SSH 端口和超时必须是正整数")

    zone_file = os.path.abspath(os.path.normpath(args.zone_file))
    corefile = resolve_corefile(args.corefile)
    if args.action == "splitzone":
        if args.zone:
            raise EditError("splitzone 用法：dns-edit splitzone <共享-zone-file>")
        zone = None
    else:
        if not args.zone:
            raise EditError("{} 缺少完整 zone 名".format(args.action))
        zone = canonical_zone(parse_fqdn(args.zone))
    if args.ttl <= 0:
        raise EditError("TTL 必须是正整数")
    if not os.path.isfile(corefile):
        raise EditError("Corefile 不存在：{}".format(corefile))

    target_is_dir = os.path.isdir(zone_file)
    # Directory mode creates one visible file per zone.  Removing a zone in
    # that mode must remove the dedicated file rather than leaving an empty
    # file behind (which would block a later addzone with the same name).
    delete_dedicated_file = target_is_dir
    if target_is_dir:
        if args.action == "splitzone":
            raise EditError("splitzone 需要指定共享 zone 文件，不能指定目录")
        if args.action == "addzone":
            return directory_addzone_main(args, corefile, zone_file, zone)
        zone_file = direct_zone_path(zone_file, zone)
    if not os.path.isfile(zone_file):
        raise EditError("zone 文件不存在：{}".format(zone_file))

    source_marker = find_source_marker(corefile)
    if source_marker and zone_file == source_marker:
        return source_zone_module_main(args, corefile, source_marker)

    core_lines, entry = choose_editable_zone_file(corefile, zone_file)
    zone_lines = read_lines(zone_file)
    blocks = find_zone_blocks(zone_lines)

    if args.action == "splitzone":
        if len(blocks) <= 1:
            raise EditError("{} 仅包含 {} 个 SOA 块，无需拆分".format(zone_file, len(blocks)))
        block_zones = [canonical_zone(block["zone"]) for block in blocks]
        missing = [item for item in block_zones if item not in entry["zones"]]
        if missing:
            raise EditError("Corefile 未显式加载文件中的 zone：{}".format(", ".join(missing)))
        plans = []
        used_paths = set()
        query_server = entry.get("bind")
        if not query_server or query_server in ("lo", "localhost"):
            query_server = "127.0.0.1"
        can_query_runtime = bool(re.match(r"^[0-9a-fA-F:.]+$", query_server))
        for block in blocks:
            block_zone = canonical_zone(block["zone"])
            new_path = dedicated_zone_path(zone_file, block_zone)
            if new_path in used_paths or os.path.exists(new_path):
                raise EditError("拆分目标文件已存在，拒绝覆盖：{}".format(new_path))
            used_paths.add(new_path)
            new_lines = extract_zone_block(zone_lines, block)
            parsed = find_zone_blocks(new_lines)
            if len(parsed) != 1 or canonical_zone(parsed[0]["zone"]) != block_zone:
                raise EditError("无法安全提取 zone {}".format(block_zone))
            runtime_owner, runtime_serial = query_soa(query_server, block_zone) if can_query_runtime else (None, None)
            serial_floor = max(block["serial"], runtime_serial or block["serial"])
            old_serial, new_serial = set_serial(new_lines, parsed[0], serial_floor + 1)
            ok, detail = validate_block(new_lines, parsed[0], block_zone)
            if not ok:
                raise EditError("zone {} 校验失败：{}".format(block_zone, detail))
            plans.append((block_zone, new_path, new_lines, old_serial, new_serial, runtime_owner, runtime_serial))
        new_core_lines = replace_shared_file_mapping(
            core_lines, entry, [(item[0], item[1]) for item in plans]
        )
        for block_zone, new_path, _, _, _, _, _ in plans:
            validate_corefile_plan(corefile, new_core_lines, new_path, block_zone, "addzone")

        print("[PLAN] 将共享多-zone文件拆分为一 zone 一文件：{}".format(zone_file))
        for block_zone, new_path, new_lines, old_serial, new_serial, runtime_owner, runtime_serial in plans:
            runtime_text = "未查询到" if runtime_serial is None else "{} / {}".format(runtime_owner, runtime_serial)
            print("[PLAN] {} serial {} -> {}（迁移前运行态 SOA：{}） -> {}".format(
                block_zone, old_serial, new_serial, runtime_text, new_path))
            print(format_diff(new_path, [], new_lines).rstrip())
        print(format_diff(corefile, core_lines, new_core_lines).rstrip())
        if args.dry_run:
            print("[DRY-RUN] 未创建文件、未修改 Corefile、未 restart CoreDNS")
            return 0

        lock_paths = sorted(set([zone_file, corefile] + [item[1] for item in plans]))
        locks = [lock_for(path) for path in lock_paths]
        try:
            changes = [(item[1], None, item[2], zone_file) for item in plans]
            changes.append((corefile, core_lines, new_core_lines))
            write_transaction(changes, backup=not args.no_backup)
            if args.no_reload:
                print("[OK] 独立 zone 文件和 Corefile 已更新，未 restart CoreDNS（--no-reload）")
                return 0
            try:
                print("[OK] {}".format(reload_service(corefile_changed=True)))
            except Exception as exc:
                rollback_transaction(changes)
                try:
                    reload_service(corefile_changed=True)
                except Exception:
                    pass
                raise EditError("CoreDNS restart 失败，已恢复 Corefile并删除新文件：{}".format(exc))
            all_ok = True
            for block_zone, new_path, _, _, new_serial, _, _ in plans:
                verify_mapping = dict(entry)
                verify_mapping["file"] = new_path
                verify_mapping["zones"] = [block_zone]
                verified, message = verify_local(verify_mapping, block_zone, new_serial)
                print("[{}] {}".format("OK" if verified else "ERROR", message))
                all_ok = all_ok and verified
            if not all_ok:
                raise EditError("拆分后 SOA 校验失败；文件已保留，请检查 CoreDNS 日志")
            print("[INFO] 原共享文件保留但 Corefile 已不再加载：{}".format(zone_file))
            return 0
        finally:
            for handle in reversed(locks):
                handle.close()

    all_mappings = discover_corefile(corefile)
    for mapping in all_mappings:
        if zone in mapping["zones"] and not (mapping["file"] == zone_file and args.action == "delzone"):
            raise EditError("zone {} 已在 Corefile 中加载：{}".format(zone, mapping["file"]))
    ensure_single_runtime_zone(zone_file, blocks, entry)
    matching_blocks = [block for block in blocks if canonical_zone(block["zone"]) == zone]

    if args.action == "addzone":
        if matching_blocks:
            raise EditError("zone 文件中已存在 $ORIGIN/SOA 块：{}".format(zone))
        new_zone_path = dedicated_zone_path(zone_file, zone)
        if os.path.exists(new_zone_path):
            raise EditError("新 zone 文件已存在，拒绝覆盖：{}".format(new_zone_path))
        primary = args.primary_ip or entry.get("bind")
        secondary = list(args.secondary_ip) or list(entry.get("transfers") or [])
        serial_floor = serial_floor_for_new_zone(new_zone_path, zone, secondary)
        new_zone_lines, serial = build_zone_block(
            zone, primary, secondary, args.ttl, minimum_serial=serial_floor
        )
        new_blocks = find_zone_blocks(new_zone_lines)
        ok, detail = validate_block(new_zone_lines, new_blocks[0], zone)
        if not ok:
            raise EditError("新 zone 校验失败，未修改文件：{}".format(detail))
        existing_zone = canonical_zone(blocks[0]["zone"])
        new_core_lines = add_dedicated_corefile_zone(core_lines, entry, zone, new_zone_path, existing_zone)
        validate_corefile_plan(corefile, new_core_lines, new_zone_path, zone, "addzone")
        print("[PLAN] action=addzone zone={} new-zone-file={}".format(zone, new_zone_path))
        print("[PLAN] 同步修改 Corefile={}".format(corefile))
        print("[CHECK] {}；新 zone serial={}".format(detail, serial))
        print(format_diff(new_zone_path, [], new_zone_lines).rstrip())
        print(format_diff(corefile, core_lines, new_core_lines).rstrip())
        slave_plans = prepare_slave_sync(args, zone, primary, secondary)
        if args.dry_run:
            print("[DRY-RUN] 未创建 zone 文件、未修改 Corefile、未 restart CoreDNS")
            return 0
        lock_paths = sorted(set([zone_file, new_zone_path, corefile]))
        locks = [lock_for(path) for path in lock_paths]
        try:
            changes = [
                (new_zone_path, None, new_zone_lines, zone_file),
                (corefile, core_lines, new_core_lines),
            ]
            write_transaction(changes, backup=not args.no_backup)
            if args.no_reload:
                try:
                    apply_slave_sync(args, slave_plans)
                except Exception as exc:
                    rollback_transaction(changes)
                    raise EditError("Slave Corefile 同步失败，已恢复 Master 文件：{}".format(exc))
                print("[OK] 新 zone 文件和 Corefile 已更新，未 restart CoreDNS（--no-reload）")
                return 0
            try:
                print("[OK] {}".format(reload_service(corefile_changed=True)))
                verify_mapping = dict(entry)
                verify_mapping["file"] = new_zone_path
                verify_mapping["zones"] = [zone]
                verified, message = verify_local(verify_mapping, zone, serial)
                print("[{}] {}".format("OK" if verified else "ERROR", message))
                if not verified:
                    raise EditError("新 zone 已写入但运行态 SOA 校验失败，请检查 CoreDNS 日志")
                apply_slave_sync(args, slave_plans)
            except Exception as exc:
                rollback_transaction(changes)
                try:
                    reload_service(corefile_changed=True)
                except Exception:
                    pass
                raise EditError("新增 zone 失败，已恢复 Corefile并删除新文件：{}".format(exc))
            if entry.get("transfers") and not args.sync_slave:
                targets = [item for item in entry["transfers"] if usable_ip(item)]
                if targets:
                    print("[INFO] transfer targets: {}；Slave 还需包含 zone {} 的 secondary 配置；或使用 --sync-slave 自动尝试".format(", ".join(targets), zone))
            return 0
        finally:
            for handle in reversed(locks):
                handle.close()

    if len(matching_blocks) != 1:
        raise EditError("zone 文件中找不到唯一的 $ORIGIN/SOA 块：{}".format(zone))
    start, end = block_delete_span(zone_lines, matching_blocks[0])
    preview = "".join(zone_lines[start:end])
    if not args.dry_run:
        require_zone_delete_confirmation(zone, preview, args.assume_yes)
    new_zone_lines = list(zone_lines)
    del new_zone_lines[start:end]
    new_core_lines = update_corefile_zone(core_lines, entry, zone, "delzone")
    validate_corefile_plan(corefile, new_core_lines, zone_file, zone, "delzone")
    print("[PLAN] action=delzone zone={} zone-file={}".format(zone, zone_file))
    print("[PLAN] 同步修改 Corefile={}".format(corefile))
    print("[CHECK] 已定位完整独立 $ORIGIN 块")
    print(format_diff(zone_file, zone_lines, new_zone_lines).rstrip())
    print(format_diff(corefile, core_lines, new_core_lines).rstrip())
    slave_plans = prepare_slave_delete(args, zone, entry.get("transfers") or [])
    if args.dry_run:
        print("[DRY-RUN] Master/Slave zone 文件和 Corefile 均未写入，未 restart CoreDNS")
        return 0

    lock_paths = sorted(set([zone_file, corefile]))
    locks = [lock_for(path) for path in lock_paths]
    try:
        changes = [
            (zone_file, zone_lines, None if delete_dedicated_file else new_zone_lines),
            (corefile, core_lines, new_core_lines),
        ]
        write_transaction(changes, backup=not args.no_backup)
        if args.no_reload:
            try:
                apply_slave_sync(args, slave_plans)
            except Exception as exc:
                rollback_transaction(changes)
                raise EditError("Slave Corefile 删除同步失败，已恢复 Master 文件：{}".format(exc))
            print("[OK] Master/Slave zone 文件和 Corefile 已更新，未 restart CoreDNS（--no-reload）")
            return 0
        try:
            print("[OK] {}".format(reload_service(corefile_changed=True)))
            apply_slave_sync(args, slave_plans)
        except Exception as exc:
            rollback_transaction(changes)
            try:
                reload_service(corefile_changed=True)
            except Exception:
                pass
            raise EditError("删除 zone 失败，已恢复 Master zone 文件和 Corefile：{}".format(exc))
        return 0
    finally:
        for handle in reversed(locks):
            handle.close()

def source_changes(source, old_source_lines, new_source_lines, runtime_plan, existing_runtime=None):
    """Build a transaction for source + all generated runtime files."""
    changes = [(source, old_source_lines, new_source_lines)]
    existing_runtime = existing_runtime or {}
    for item in runtime_plan:
        path = item["path"]
        old = existing_runtime.get(path)
        if old is None and os.path.exists(path):
            old = read_lines(path)
        changes.append((path, old, item["lines"], source))
    return changes


def verify_runtime_plan(plan, mapping_by_zone):
    all_ok = True
    for item in plan:
        mapping = dict(mapping_by_zone[item["zone"]])
        mapping["file"] = item["path"]
        mapping["zones"] = [item["zone"]]
        verified, message = verify_local(mapping, item["zone"], item["serial"])
        print("[{}] {}".format("OK" if verified else "ERROR", message))
        all_ok = all_ok and verified
    return all_ok


def enablesource_main(argv):
    parser = argparse.ArgumentParser(description="将多个独立运行 zone 合并为一个运维源文件")
    parser.add_argument("action", choices=("enablesource",))
    parser.add_argument("source_file")
    parser.add_argument("--corefile")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-reload", action="store_true")
    parser.add_argument("--no-backup", action="store_true")
    args = parser.parse_args(argv)
    corefile = resolve_corefile(args.corefile)
    source = os.path.abspath(os.path.normpath(args.source_file))
    if not os.path.isfile(corefile):
        raise EditError("Corefile 不存在：{}".format(corefile))
    existing_marker = find_source_marker(corefile)
    if existing_marker and existing_marker != source:
        raise EditError("Corefile 已启用其他源文件：{}".format(existing_marker))
    mappings = discover_corefile(corefile)
    direct_lines, direct_entries = direct_source_entries(corefile)
    direct_keys = {(item["file"], tuple(item["zones"])) for item in direct_entries}
    discovered_keys = {(item["file"], tuple(item["zones"])) for item in mappings}
    if direct_keys != discovered_keys:
        raise EditError("当前 Corefile 含 import/snippet 或无法直接定位的 file 映射，不能安全启用单源模式")
    if any(len(item.get("zones") or []) != 1 for item in mappings):
        raise EditError("启用单源模式前，要求当前 Corefile 每条 file 指令只加载一个 zone")

    source_parts = []
    used_zones = set()
    for mapping in mappings:
        zone = canonical_zone(mapping["zones"][0])
        if zone in used_zones:
            raise EditError("Corefile 重复加载 zone：{}".format(zone))
        used_zones.add(zone)
        path = mapping["file"]
        if not os.path.isfile(path):
            raise EditError("Corefile 声明的 zone 文件不存在：{}".format(path))
        runtime_lines = read_lines(path)
        blocks = find_zone_blocks(runtime_lines)
        if len(blocks) != 1 or canonical_zone(blocks[0]["zone"]) != zone:
            raise EditError("运行文件 {} 必须只包含 zone {} 的一个 SOA 块".format(path, zone))
        extracted = extract_zone_block(runtime_lines, blocks[0])
        if source_parts and source_parts[-1][-1:] != ["\n"]:
            source_parts.append(["\n"])
        source_parts.append(extracted)
    new_source_lines = []
    for part in source_parts:
        new_source_lines.extend(part)
        if new_source_lines and new_source_lines[-1].strip():
            new_source_lines.append("\n")
    new_source_lines = [line for line in new_source_lines if line is not None]
    runtime_plan = source_runtime_plan(source, new_source_lines, mappings)
    new_core_lines = runtime_corefile_lines(corefile, direct_lines, direct_entries, source)
    new_core_lines = set_source_marker(corefile, new_core_lines, source)
    old_source_lines = read_lines(source) if os.path.exists(source) else None

    print("[PLAN] 启用单源模式 source={}".format(source))
    print("[PLAN] 当前 {} 个独立运行文件将合并为一个源文件；源文件只由 dns-edit 维护".format(len(mappings)))
    print(format_diff(source, old_source_lines or [], new_source_lines).rstrip())
    print(format_diff(corefile, read_lines(corefile), new_core_lines).rstrip())
    for item in runtime_plan:
        print("[PLAN] {} -> {} serial={}".format(item["zone"], item["path"], item["serial"]))
    if args.dry_run:
        print("[DRY-RUN] 未写入 source、运行文件或 Corefile，未 restart CoreDNS")
        return 0

    lock_paths = sorted(set([source, corefile]))
    locks = [lock_for(path) for path in lock_paths]
    changes = source_changes(source, old_source_lines, new_source_lines, runtime_plan)
    changes.append((corefile, read_lines(corefile), new_core_lines))
    try:
        write_transaction(changes, backup=not args.no_backup)
        if args.no_reload:
            print("[OK] 单源 source、运行文件和 Corefile 已更新，未 restart CoreDNS（--no-reload）")
            return 0
        try:
            print("[OK] {}".format(reload_service(corefile_changed=True)))
            mapping_by_zone = {canonical_zone(item["zones"][0]): item for item in mappings}
            if not verify_runtime_plan(runtime_plan, mapping_by_zone):
                raise EditError("单源模式启用后 SOA 校验失败")
        except Exception as exc:
            rollback_transaction(changes)
            try:
                reload_service(corefile_changed=True)
            except Exception:
                pass
            raise EditError("启用单源模式失败，已恢复 source、运行文件和 Corefile：{}".format(exc))
        return 0
    finally:
        for handle in reversed(locks):
            handle.close()


def source_modern_main(args, ctx, fqdn, rrtype, ip_value):
    mappings = ctx["mappings"]
    mapping, zone = choose_mapping(mappings, fqdn)
    source = ctx["source"]
    source_lines = list(ctx["source_lines"])
    block = select_block(source_lines, zone, mapping)
    block_zone = canonical_zone(block["zone"])
    matches = find_matching_lines(source_lines, block, fqdn, rrtype, ip_value)
    if args.action == "add":
        if matches:
            raise EditError("记录已存在：{} IN {} {}".format(fqdn, rrtype, ip_value))
        source_lines.insert(block["end"], "{}\tIN\t{}\t{}\n".format(fqdn, rrtype, ip_value))
        block["end"] += 1
    else:
        if not matches:
            raise EditError("未找到要删除的记录：{}{}".format(fqdn, " IN {} {}".format(rrtype, ip_value) if rrtype else ""))
        if not args.dry_run:
            require_delete_confirmation(
                fqdn,
                [clean_line(source_lines[index]) for index in matches],
                bulk=(rrtype is None),
                assume_yes=args.assume_yes,
            )
        for index in reversed(matches):
            del source_lines[index]
            block["end"] -= 1
    old, new = bump_serial(source_lines, block)
    ok, detail = validate_block(source_lines, block, block_zone)
    if not ok:
        raise EditError("zone 校验失败，未修改源文件：{}".format(detail))
    runtime_plan = source_runtime_plan(source, source_lines, mappings)
    print("[PLAN] source={} zone={} action={} record={} IN {} {} serial {} -> {}".format(
        source, block_zone, args.action, fqdn, rrtype or "A/AAAA", ip_value or "*", old, new))
    print("[CHECK] {}".format(detail))
    print(format_diff(source, ctx["source_lines"], source_lines).rstrip())
    for item in runtime_plan:
        if item["zone"] == block_zone:
            print(format_diff(item["path"], read_lines(item["path"]) if os.path.exists(item["path"]) else [], item["lines"]).rstrip())
    if args.dry_run:
        print("[DRY-RUN] 未写入 source 或运行文件，未 restart CoreDNS")
        return 0
    lock = lock_for(source)
    changes = source_changes(source, ctx["source_lines"], source_lines, runtime_plan)
    try:
        write_transaction(changes, backup=not args.no_backup)
        if args.no_reload:
            print("[OK] source 和运行文件已更新，未 restart CoreDNS（--no-reload）")
            return 0
        try:
            print("[OK] {}".format(reload_service(corefile=args.corefile)))
            by_zone = {canonical_zone(item["zones"][0]): item for item in mappings}
            target = next(item for item in runtime_plan if item["zone"] == block_zone)
            verify_mapping = dict(by_zone[block_zone])
            verify_mapping["file"] = target["path"]
            verify_mapping["zones"] = [block_zone]
            verified, message = verify_local(verify_mapping, block_zone, new)
            print("[{}] {}".format("OK" if verified else "WARN", message))
            if not verified:
                raise EditError("单源模式修改后运行态 SOA 校验失败")
            ensure_secondary_sync(
                verify_mapping, block_zone, new, corefile=args.corefile
            )
        except Exception as exc:
            rollback_transaction(changes)
            try:
                reload_service(corefile=args.corefile)
            except Exception:
                pass
            raise EditError("CoreDNS reload/校验失败，已恢复 source 和运行文件：{}".format(exc))
        return 0
    finally:
        lock.close()


def source_zone_module_main(args, corefile, source):
    if args.action == "splitzone":
        raise EditError("单源模式不需要 splitzone；source 文件由 dns-edit 自动编译运行文件")
    ctx = source_mode_context(corefile)
    mappings = ctx["mappings"]
    source_lines = ctx["source_lines"]
    blocks = source_block_map(source_lines)
    zone = canonical_zone(args.zone)
    existing = blocks.get(zone)
    zone_entries = [item for item in mappings if zone in item.get("zones", [])]
    if args.action == "addzone":
        if existing or zone_entries:
            raise EditError("zone {} 已在单源 source/Corefile 中加载".format(zone))
        template_mapping = mappings[0]
        template = next(item for item in ctx["direct_entries"] if item["file"] == template_mapping["file"] and item["zones"] == template_mapping["zones"])
        if any(item["header_index"] != template["header_index"] for item in ctx["direct_entries"]):
            raise EditError("新增单源 zone 要求现有运行 file 位于同一个 CoreDNS server block")
        new_path = runtime_zone_path(source, zone)
        if os.path.exists(new_path):
            raise EditError("新运行文件已存在，拒绝覆盖：{}".format(new_path))
        primary = args.primary_ip or template.get("bind")
        secondary = list(args.secondary_ip) or list(template.get("transfers") or [])
        serial_floor = serial_floor_for_new_zone(new_path, zone, secondary)
        new_zone_lines, serial = build_zone_block(
            zone, primary, secondary, args.ttl, minimum_serial=serial_floor
        )
        new_blocks = find_zone_blocks(new_zone_lines)
        ok, detail = validate_block(new_zone_lines, new_blocks[0], zone)
        if not ok:
            raise EditError("新 zone 校验失败，未修改 source：{}".format(detail))
        new_source_lines = list(source_lines)
        if new_source_lines and new_source_lines[-1].strip():
            new_source_lines.append("\n")
        new_source_lines.extend(new_zone_lines)
        new_entry = dict(template)
        new_entry["file"] = new_path
        new_entry["raw_file"] = new_path
        new_entry["zones"] = [zone]
        new_entry["explicit_zones"] = [zone]
        new_entry["file_has_block"] = False
        new_mappings = list(mappings) + [new_entry]
        runtime_plan = source_runtime_plan(source, new_source_lines, new_mappings)
        new_core_lines = add_dedicated_corefile_zone(
            ctx["direct_lines"], template, zone, new_path, canonical_zone(template["zones"][0])
        )
        new_core_lines = set_source_marker(corefile, new_core_lines, source)
        validate_corefile_plan(corefile, new_core_lines, new_path, zone, "addzone")
        print("[PLAN] action=addzone source={} zone={} runtime={}".format(source, zone, new_path))
        print("[CHECK] {}；新 zone serial={}".format(detail, serial))
        print(format_diff(source, source_lines, new_source_lines).rstrip())
        print(format_diff(corefile, ctx["direct_lines"], new_core_lines).rstrip())
        slave_plans = prepare_slave_sync(args, zone, primary, secondary)
        if args.dry_run:
            print("[DRY-RUN] source、运行文件、Master/Slave Corefile 均未写入，未 restart CoreDNS")
            return 0
        locks = [lock_for(path) for path in sorted(set([source, corefile]))]
        changes = source_changes(source, source_lines, new_source_lines, runtime_plan)
        changes.append((corefile, ctx["direct_lines"], new_core_lines))
        try:
            write_transaction(changes, backup=not args.no_backup)
            if args.no_reload:
                try:
                    apply_slave_sync(args, slave_plans)
                except Exception as exc:
                    rollback_transaction(changes)
                    raise EditError("Slave Corefile 同步失败，已恢复 Master source、运行文件和 Corefile：{}".format(exc))
                print("[OK] source、运行文件和 Corefile 已更新，未 restart CoreDNS（--no-reload）")
                return 0
            try:
                print("[OK] {}".format(reload_service(corefile_changed=True)))
                verify_mapping = dict(template)
                verify_mapping["file"] = new_path
                verify_mapping["zones"] = [zone]
                verified, message = verify_local(verify_mapping, zone, serial)
                print("[{}] {}".format("OK" if verified else "ERROR", message))
                if not verified:
                    raise EditError("新增 zone 后运行态 SOA 校验失败")
                apply_slave_sync(args, slave_plans)
            except Exception as exc:
                rollback_transaction(changes)
                try:
                    reload_service(corefile_changed=True)
                except Exception:
                    pass
                raise EditError("新增单源 zone 失败，已恢复 source、运行文件和 Corefile：{}".format(exc))
            if template.get("transfers") and not args.sync_slave:
                targets = [item for item in template["transfers"] if usable_ip(item)]
                if targets:
                    print("[INFO] transfer targets: {}；Slave 还需包含 zone {} 的 secondary 配置；或使用 --sync-slave 自动尝试".format(", ".join(targets), zone))
            return 0
        finally:
            for handle in reversed(locks):
                handle.close()

    if not existing or len(zone_entries) != 1:
        raise EditError("单源 source/Corefile 中找不到唯一 zone：{}".format(zone))
    entry_mapping = zone_entries[0]
    entry = next(item for item in ctx["direct_entries"] if item["file"] == entry_mapping["file"] and item["zones"] == entry_mapping["zones"])
    start, end = block_delete_span(source_lines, existing)
    preview = "".join(source_lines[start:end])
    if not args.dry_run:
        require_zone_delete_confirmation(zone, preview, args.assume_yes)
    new_source_lines = list(source_lines)
    del new_source_lines[start:end]
    new_core_lines = update_corefile_zone(ctx["direct_lines"], entry, zone, "delzone")
    new_core_lines = set_source_marker(corefile, new_core_lines, source)
    remaining = [item for item in mappings if canonical_zone(item["zones"][0]) != zone]
    runtime_plan = source_runtime_plan(source, new_source_lines, remaining) if remaining else []
    validate_corefile_plan(corefile, new_core_lines, entry["file"], zone, "delzone")
    print("[PLAN] action=delzone source={} zone={} runtime={}".format(source, zone, entry["file"]))
    print(format_diff(source, source_lines, new_source_lines).rstrip())
    print(format_diff(corefile, ctx["direct_lines"], new_core_lines).rstrip())
    if args.dry_run:
        print("[DRY-RUN] source、运行文件和 Corefile 均未写入，未 restart CoreDNS")
        return 0
    locks = [lock_for(path) for path in sorted(set([source, corefile]))]
    changes = source_changes(source, source_lines, new_source_lines, runtime_plan)
    changes.append((entry["file"], read_lines(entry["file"]), None))
    changes.append((corefile, ctx["direct_lines"], new_core_lines))
    try:
        write_transaction(changes, backup=not args.no_backup)
        if args.no_reload:
            print("[OK] source、运行文件和 Corefile 已更新，未 restart CoreDNS（--no-reload）")
            return 0
        try:
            print("[OK] {}".format(reload_service(corefile_changed=True)))
        except Exception as exc:
            rollback_transaction(changes)
            try:
                reload_service(corefile_changed=True)
            except Exception:
                pass
            raise EditError("删除单源 zone 后 restart 失败，已恢复 source、运行文件和 Corefile：{}".format(exc))
        return 0
    finally:
        for handle in reversed(locks):
            handle.close()


def print_source_mappings(corefile, mappings, source, zone_filter=None):
    print("Corefile: {}".format(corefile))
    print("Mode: source-runtime")
    print("Source: {}".format(source))
    shown = 0
    for mapping in mappings:
        for zone in mapping["zones"]:
            zone = canonical_zone(zone)
            if zone_filter and zone != zone_filter:
                continue
            inspection = inspect_zone_file(source, zone)
            print_zone_listing(zone, mapping, inspection, source=source)
            shown += 1
    if zone_filter and not shown:
        raise EditError("源文件中没有找到 zone {}".format(zone_filter))


def write_config_value(key, value):
    """Atomically update one setting without discarding other settings."""
    config_path = config_file_path()
    parent = os.path.dirname(config_path) or "."
    if not os.path.isdir(parent):
        raise EditError("dns-edit 配置目录不存在：{}".format(parent))
    data = read_config()
    data[key] = value
    existed = os.path.exists(config_path)
    new_lines = [json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n"]
    atomic_write(config_path, new_lines, backup=existed)
    return config_path


def setcorefile_main(argv):
    parser = argparse.ArgumentParser(description="设置 dns-edit 默认 Corefile 路径")
    parser.add_argument("path", nargs="?", help="Corefile 完整路径；不提供时显示当前默认值")
    args = parser.parse_args(argv)
    config_path = config_file_path()
    if not args.path:
        print("Corefile: {}".format(default_corefile()))
        print("Config: {}".format(config_path))
        return 0
    target = os.path.abspath(os.path.normpath(args.path))
    if not os.path.isfile(target):
        raise EditError("Corefile 不存在：{}".format(target))
    # Refuse to persist a path that cannot be parsed by the current script.
    discover_corefile(target)
    config_path = write_config_value("corefile", target)
    print("[OK] 默认 Corefile 已设置为：{}".format(target))
    print("[INFO] 配置文件：{}".format(config_path))
    print("[INFO] 单次命令仍可使用 --corefile PATH 临时覆盖")
    return 0


def setlog_main(argv):
    parser = argparse.ArgumentParser(description="设置 dns-edit 审计日志路径")
    parser.add_argument("path", nargs="?", help="审计日志完整路径；不提供时显示当前值")
    args = parser.parse_args(argv)
    config_path = config_file_path()
    if not args.path:
        print("Audit log: {}".format(audit_log_path()))
        print("Config: {}".format(config_path))
        return 0

    target = os.path.abspath(os.path.normpath(args.path))
    if os.path.isdir(target):
        raise EditError("审计日志路径不能是目录：{}".format(target))
    parent = os.path.dirname(target) or "."
    if not os.path.isdir(parent):
        raise EditError("审计日志目录不存在：{}".format(parent))
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.close(fd)
    except OSError as exc:
        raise EditError("审计日志不可写 {}: {}".format(target, exc))

    config_path = write_config_value("audit_log", target)
    print("[OK] 审计日志已设置为：{}".format(target))
    print("[INFO] 配置文件：{}".format(config_path))
    print("[INFO] 单次运行仍可使用 DNS_EDIT_AUDIT_LOG 临时覆盖")
    return 0


def modern_main(argv):
    parser = argparse.ArgumentParser(description="CoreDNS Corefile-aware DNS zone editor")
    parser.add_argument("action", choices=("add", "del", "list"))
    parser.add_argument("values", nargs="*")
    parser.add_argument("--corefile")
    parser.add_argument("--details", action="store_true", help="list 时显示旧版 zone/SOA/serial/Corefile 详情")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-reload", action="store_true")
    parser.add_argument("--no-backup", action="store_true")
    parser.add_argument("-y", "--yes", dest="assume_yes", action="store_true", help="跳过删除确认，仅用于明确的自动化场景")
    args = parser.parse_args(argv)
    args.corefile = resolve_corefile(args.corefile)

    if not os.path.isfile(args.corefile):
        raise EditError("Corefile 不存在：{}".format(args.corefile))
    mappings = discover_corefile(args.corefile)
    source_ctx = source_mode_context(args.corefile, mappings) if find_source_marker(args.corefile) else None
    if args.action == "list":
        if len(args.values) > 1:
            raise EditError("list 用法：dns-edit list [zone-or-fqdn] [--details]")
        name_filter = args.values[0] if args.values else None
        if args.details:
            zone_filter = canonical_zone(name_filter) if name_filter else None
            if source_ctx:
                print_source_mappings(args.corefile, mappings, source_ctx["source"], zone_filter)
            else:
                print_mappings(args.corefile, mappings, zone_filter)
        else:
            print_address_records(mappings, source_ctx["source"] if source_ctx else None, name_filter)
        return 0
    if not args.values:
        raise EditError("缺少域名/IP 参数")
    fqdn, rrtype, ip_value = parse_new_record(args.values, args.action)
    if source_ctx:
        return source_modern_main(args, source_ctx, fqdn, rrtype, ip_value)
    mapping, zone = choose_mapping(mappings, fqdn)
    if not os.path.isfile(mapping["file"]):
        raise EditError("Corefile 声明的 zone 文件不存在：{}".format(mapping["file"]))

    lock = None if args.dry_run else lock_for(mapping["file"])
    try:
        lines = read_lines(mapping["file"])
        all_blocks = find_zone_blocks(lines)
        ensure_single_runtime_zone(mapping["file"], all_blocks, mapping)
        block = select_block(lines, zone, mapping)
        # Use the actual detected block zone for relative-record matching.
        block_zone = canonical_zone(block["zone"])
        if not in_zone(fqdn, block_zone):
            raise EditError("{} 不属于选中的 zone {}".format(fqdn, block_zone))
        matches = find_matching_lines(lines, block, fqdn, rrtype, ip_value)
        if args.action == "add":
            if matches:
                raise EditError("记录已存在：{} IN {} {}".format(fqdn, rrtype, ip_value))
            record = "{}\tIN\t{}\t{}\n".format(fqdn, rrtype, ip_value)
            lines.insert(block["end"], record)
            block["end"] += 1
        else:
            if not matches:
                raise EditError("未找到要删除的记录：{}{}".format(fqdn, " IN {} {}".format(rrtype, ip_value) if rrtype else ""))
            if not args.dry_run:
                require_delete_confirmation(
                    fqdn,
                    [clean_line(lines[index]) for index in matches],
                    bulk=(rrtype is None),
                    assume_yes=args.assume_yes,
                )
            for index in reversed(matches):
                del lines[index]
                block["end"] -= 1
        old, new = bump_serial(lines, block)
        ok, detail = validate_block(lines, block, block_zone)
        if not ok:
            raise EditError("zone 校验失败，未修改文件：{}".format(detail))
        print("[PLAN] zone={} file={} action={} record={} IN {} {} serial {} -> {}".format(
            block_zone, mapping["file"], args.action, fqdn, rrtype or "A/AAAA", ip_value or "*", old, new))
        print("[CHECK] {}".format(detail))
        if args.dry_run:
            print("[DRY-RUN] 未写入文件，未 restart CoreDNS")
            return 0
        atomic_write(mapping["file"], lines, backup=not args.no_backup)
        if args.no_reload:
            print("[OK] 文件已更新，未 restart CoreDNS（--no-reload）")
            return 0
        print("[OK] {}".format(reload_service(corefile=args.corefile)))
        verified, verify_message = verify_local(mapping, block_zone, new)
        print("[{}] {}".format("OK" if verified else "WARN", verify_message))
        ensure_secondary_sync(
            mapping, block_zone, new, corefile=args.corefile
        )
        return 0
    finally:
        if lock is not None:
            lock.close()


def main(argv):
    if not argv:
        raise EditError(
            "用法：dns-edit list [zone-or-fqdn]；dns-edit add <FQDN> <IP>；"
            "dns-edit setcorefile [PATH]；dns-edit setlog [PATH]；"
            "dns-edit history [序号]；dns-edit rollback [1-100]；dns-edit addzone <zone-dir> <zone>；"
            "dns-edit splitblock；dns-edit enabledirect <zone-dir>"
        )
    if argv[0] == "setcorefile":
        return setcorefile_main(argv[1:])
    if argv[0] == "setlog":
        return setlog_main(argv[1:])
    if argv[0] == "history":
        return history_main(argv[1:])
    if argv[0] == "rollback":
        return rollback_main(argv[1:])
    if argv[0] == "splitblock":
        return splitblock_main(argv[1:])
    if argv[0] in ("add", "del", "list"):
        return modern_main(argv)
    if argv[0] == "enablesource":
        return enablesource_main(argv)
    if argv[0] == "enabledirect":
        return enabledirect_main(argv)
    if argv[0] in ("addzone", "delzone", "splitzone"):
        return zone_module_main(argv)
    return legacy_main(argv)


if __name__ == "__main__":
    try:
        command_argv = sys.argv[1:]
        audit_event = audit_event_for_argv(command_argv)
        if audit_event is not None:
            audit_preflight()
        begin_history_transaction(command_argv)
        result = main(command_argv)
        if result == 0:
            commit_history_transaction()
        else:
            discard_history_transaction()
        if result == 0 and audit_event is not None:
            append_audit_event(audit_event)
        sys.exit(result)
    except EditError as exc:
        discard_history_transaction()
        eprint(str(exc))
        sys.exit(2)
    except KeyboardInterrupt:
        discard_history_transaction()
        eprint("操作已取消")
        sys.exit(130)
