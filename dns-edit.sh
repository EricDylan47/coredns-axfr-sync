#!/usr/bin/env python3
"""CoreDNS zone editor with Corefile-aware FQDN lookup.

New interface:
  dns-edit add <fqdn> <ip>
  dns-edit add "<fqdn> <ip>"
  dns-edit del <fqdn> [ip]
  dns-edit list

Legacy interface is retained:
  dns-edit <zone-file> add "<relative-record>"
  dns-edit <zone-file> del "<relative-record>"
"""

from __future__ import print_function

import argparse
import fcntl
import glob
import ipaddress
import os
import signal
import stat
import re
import shlex
import shutil
import subprocess
import sys
import tempfile


class EditError(Exception):
    pass


def eprint(message):
    print("[ERROR] {}".format(message), file=sys.stderr)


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
    fqdn = canonical_name(value)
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
    for index in range(block["start"], block["end"]):
        key = line_record_key(lines[index], block["zone"])
        if not key:
            continue
        if key[0] != fqdn:
            continue
        if rrtype is not None and key[1] != rrtype:
            continue
        if ip_value is not None and key[2] != ip_value:
            continue
        found.append(index)
    return found


def bump_serial(lines, block):
    old = block["serial"]
    new = old + 1
    if new > 9999999999:
        raise EditError("serial 已超过十位数字范围，拒绝修改")
    old_token = str(old)
    new_token = "{:010d}".format(new)
    line = lines[block["serial_line"]]
    updated, count = re.subn(r"(?<!\d){}(?!\d)".format(re.escape(old_token)), new_token, line, count=1)
    if count != 1:
        raise EditError("无法在 SOA 中定位 serial {}".format(old_token))
    lines[block["serial_line"]] = updated
    return old, new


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


def atomic_write(path, lines, backup=True):
    directory = os.path.dirname(path) or "."
    current_stat = os.stat(path)
    if backup:
        shutil.copy2(path, path + ".bak")
    fd, temp_path = tempfile.mkstemp(prefix=".dns-edit-", dir=directory, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.writelines(lines)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, stat.S_IMODE(current_stat.st_mode))
        if hasattr(os, "chown"):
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


def reload_service():
    systemctl = shutil.which("systemctl")
    if systemctl:
        proc = subprocess.run([systemctl, "reload", "coredns"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if proc.returncode == 0:
            return "systemctl reload coredns 成功"
    pidof = shutil.which("pidof")
    if not pidof:
        raise EditError("找不到 systemctl 或 pidof，无法 reload CoreDNS")
    proc = subprocess.run([pidof, "coredns"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    pids = proc.stdout.split()
    if not pids:
        raise EditError("未找到运行中的 coredns 进程")
    for pid in pids:
        os.kill(int(pid), signal.SIGUSR1)
    return "已向 coredns 发送 SIGUSR1"


def query_soa_serial(server, zone):
    dig = shutil.which("dig")
    if not dig:
        return None
    proc = subprocess.run(
        [dig, "@{}".format(server), zone, "SOA", "+short", "+time=2", "+tries=1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
    )
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 3 and fields[2].isdigit():
            return int(fields[2])
    return None


def verify_local(mapping, zone, expected_serial):
    server = mapping.get("bind")
    if not server or server in ("lo", "localhost"):
        server = "127.0.0.1"
    if not re.match(r"^[0-9a-fA-F:.]+$", server):
        return False, "未能从 Corefile 识别本地 bind 地址，跳过 SOA 校验"
    serial = query_soa_serial(server, zone)
    if serial is None:
        return False, "无法查询本地 SOA，跳过 SOA 校验"
    if serial != expected_serial:
        return False, "本地 SOA serial={}，预期={}（可能仍受 cache 影响）".format(serial, expected_serial)
    return True, "本地 SOA serial 已确认为 {}".format(serial)


def print_mappings(corefile, mappings):
    print("Corefile: {}".format(corefile))
    for mapping in mappings:
        print("- {} -> {}".format(", ".join(mapping["zones"]), mapping["file"]))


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
    if bulk:
        entered = input("请输入完整域名 {} 确认删除（其他输入取消）： ".format(fqdn)).strip()
        if canonical_name(entered) != fqdn:
            raise EditError("确认内容不匹配，已取消删除")
    else:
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


def modern_main(argv):
    parser = argparse.ArgumentParser(description="CoreDNS Corefile-aware DNS zone editor")
    parser.add_argument("action", choices=("add", "del", "list"))
    parser.add_argument("values", nargs="*")
    parser.add_argument("--corefile", default=os.environ.get("COREDNS_COREFILE", "/etc/coredns/Corefile"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-reload", action="store_true")
    parser.add_argument("--no-backup", action="store_true")
    parser.add_argument("-y", "--yes", dest="assume_yes", action="store_true", help="跳过删除确认，仅用于明确的自动化场景")
    args = parser.parse_args(argv)

    if not os.path.isfile(args.corefile):
        raise EditError("Corefile 不存在：{}".format(args.corefile))
    mappings = discover_corefile(args.corefile)
    if args.action == "list":
        print_mappings(args.corefile, mappings)
        return 0
    if not args.values:
        raise EditError("缺少域名/IP 参数")
    fqdn, rrtype, ip_value = parse_new_record(args.values, args.action)
    mapping, zone = choose_mapping(mappings, fqdn)
    if not os.path.isfile(mapping["file"]):
        raise EditError("Corefile 声明的 zone 文件不存在：{}".format(mapping["file"]))

    lock = None if args.dry_run else lock_for(mapping["file"])
    try:
        lines = read_lines(mapping["file"])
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
            print("[DRY-RUN] 未写入文件，未 reload CoreDNS")
            return 0
        atomic_write(mapping["file"], lines, backup=not args.no_backup)
        if args.no_reload:
            print("[OK] 文件已更新，未 reload CoreDNS（--no-reload）")
            return 0
        print("[OK] {}".format(reload_service()))
        verified, verify_message = verify_local(mapping, block_zone, new)
        print("[{}] {}".format("OK" if verified else "WARN", verify_message))
        if mapping.get("transfers"):
            targets = [item for item in mapping["transfers"] if item not in ("*", "*")]
            if targets:
                print("[INFO] transfer targets: {}；请检查这些节点的 serial 是否为 {}".format(", ".join(targets), new))
        return 0
    finally:
        if lock is not None:
            lock.close()


def main(argv):
    if not argv:
        raise EditError("用法：dns-edit add <FQDN> <IP>，或 dns-edit <zone-file> add <record>")
    if argv[0] in ("add", "del", "list"):
        return modern_main(argv)
    return legacy_main(argv)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except EditError as exc:
        eprint(str(exc))
        sys.exit(2)
    except KeyboardInterrupt:
        eprint("操作已取消")
        sys.exit(130)
