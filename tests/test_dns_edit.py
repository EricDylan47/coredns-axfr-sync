#!/usr/bin/env python3
import datetime
import errno
import json
import os
import pty
import pathlib
import re
import subprocess
import tempfile
import textwrap
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "dns-edit"


def zone(origin, serial, extra=""):
    return textwrap.dedent(
        """\
        $ORIGIN {origin}.
        $TTL 300
        @ IN SOA ns1.{origin}. hostmaster.{origin}. (
          {serial} 3600 1800 604800 300 )
          IN NS ns1.{origin}.
        ns1 IN A 192.0.2.10
        {extra}
        """
    ).format(origin=origin, serial=serial, extra=extra).lstrip()


class DnsEditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dns-edit-test-")
        self.root = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, relative, content):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def install_fake_sudo(self, bindir):
        """Install a sudo shim that enforces -n and then runs the command."""
        sudo = bindir / "sudo"
        sudo.write_text(textwrap.dedent(
            """\
            #!/bin/sh
            if [ -n "$FAKE_SUDO_LOG" ]; then
                printf '%s\\n' "$*" >> "$FAKE_SUDO_LOG"
            fi
            [ "$1" = "-n" ] || exit 97
            shift
            exec "$@"
            """
        ))
        sudo.chmod(0o755)
        return sudo

    def command_env(self, env=None):
        command_env = os.environ.copy() if env is None else env.copy()
        command_env.setdefault("DNS_EDIT_AUDIT_LOG", str(self.root / "dns-edit-audit.log"))
        command_env.setdefault("DNS_EDIT_CONFIG", str(self.root / "dns-edit.conf"))
        command_env.setdefault("DNS_EDIT_HISTORY_DIR", str(self.root / ".dns-edit-history"))
        command_env.setdefault("DNS_EDIT_RELOAD_SETTLE_SECONDS", "0")
        return command_env

    def run_cmd(self, *args, ok=True, env=None, input_data=None):
        proc = subprocess.run(
            [str(SCRIPT)] + [str(item) for item in args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            env=self.command_env(env),
            input=input_data,
        )
        if ok and proc.returncode != 0:
            self.fail("command failed: {}\nstdout={}\nstderr={}".format(args, proc.stdout, proc.stderr))
        if not ok and proc.returncode == 0:
            self.fail("command unexpectedly succeeded: {}\nstdout={}".format(args, proc.stdout))
        return proc

    def run_tty_cmd(self, *args, input_data, ok=True, env=None):
        """Run the CLI with a pseudo-terminal so interactive confirmation is exercised."""
        master, slave = pty.openpty()
        proc = subprocess.Popen(
            [str(SCRIPT)] + [str(item) for item in args],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=self.command_env(env),
            close_fds=True,
        )
        os.close(slave)
        os.write(master, input_data.encode())
        chunks = []
        while True:
            try:
                chunk = os.read(master, 4096)
                if not chunk:
                    break
                chunks.append(chunk)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    break
                raise
        os.close(master)
        proc.wait(timeout=10)
        output = b"".join(chunks).decode(errors="replace")
        if ok and proc.returncode != 0:
            self.fail("TTY command failed: {}\noutput={}".format(args, output))
        if not ok and proc.returncode == 0:
            self.fail("TTY command unexpectedly succeeded: {}\noutput={}".format(args, output))
        return proc.returncode, output

    def fake_ssh_env(self, remote_core, fail_read=False, fail_write=False):
        """Return an environment whose ssh command emulates one remote Slave."""
        bindir = self.root / "fake-ssh-bin"
        bindir.mkdir(exist_ok=True)
        log = self.root / "fake-ssh.log"
        ssh = bindir / "ssh"
        ssh.write_text(textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import base64
            import os
            import shlex
            import sys

            remote = os.environ["FAKE_SSH_COREFILE"]
            log = os.environ["FAKE_SSH_LOG"]
            args = sys.argv[1:]
            with open(log, "a") as handle:
                handle.write("argv=" + " ".join(args) + "\\n")
            if "cat" in args:
                if os.environ.get("FAKE_SSH_FAIL_READ") == "1":
                    sys.stderr.write("simulated ssh read failure\\n")
                    sys.exit(20)
                unexpected = sys.stdin.read()
                if os.environ.get("FAKE_SSH_REJECT_READ_STDIN") == "1" and unexpected:
                    sys.stderr.write("read-only ssh consumed caller stdin\\n")
                    sys.exit(23)
                with open(remote) as handle:
                    sys.stdout.write(handle.read())
                sys.exit(0)

            script = sys.stdin.read()
            if os.environ.get("FAKE_SSH_FAIL_WRITE") == "1":
                sys.stderr.write("simulated ssh write failure\\n")
                sys.exit(21)
            payload = None
            for line in script.splitlines():
                try:
                    parts = shlex.split(line)
                except ValueError:
                    continue
                if len(parts) >= 6 and parts[0] == "printf" and parts[1] == "%s" and "base64" in parts:
                    payload = parts[2]
                    break
            if payload is None:
                sys.stderr.write("payload not found\\n")
                sys.exit(22)
            with open(remote, "wb") as handle:
                handle.write(base64.b64decode(payload))
            with open(log, "a") as handle:
                handle.write("write restart={}\\n".format("restart_flag=1" in script))
            sys.stdout.write("dns-edit remote Corefile update succeeded\\n")
            """
        ))
        ssh.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        env["FAKE_SSH_COREFILE"] = str(remote_core)
        env["FAKE_SSH_LOG"] = str(log)
        if fail_read:
            env["FAKE_SSH_FAIL_READ"] = "1"
        if fail_write:
            env["FAKE_SSH_FAIL_WRITE"] = "1"
        return env, log

    def make_independent_zones(self):
        source = self.write("records.db", zone("old.invalid", 2020010101, "stale IN A 192.0.2.1"))
        base = self.write("zones/csindex.db", zone("csindex", 2026072406, "codex-sync-20260724 IN A 192.0.2.246"))
        child = self.write("zones/sse.csindex.db", zone("sse.csindex", 2026072405, "api IN A 192.0.2.50"))
        core = self.write(
            "Corefile",
            "csindex:53 sse.csindex:53 {{\n bind 10.200.101.200\n file {} csindex\n file {} sse.csindex\n transfer {{\n  to 10.200.101.201\n }}\n}}\n".format(base, child),
        )
        return source, base, child, core

    def enable_single_source(self):
        source, base, child, core = self.make_independent_zones()
        self.run_cmd(
            "enablesource", source, "--corefile", core,
            "--no-reload", "--no-backup",
        )
        return source, base, child, core

    def test_single_zone_add_and_duplicate_rejection(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026072301, "www IN A 192.0.2.20"))
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))
        self.run_cmd("add", "app.example.test", "192.0.2.21", "--corefile", core, "--no-reload", "--no-backup")
        text = zfile.read_text()
        self.assertIn("2026072302", text)
        self.assertIn("app.example.test.\tIN\tA\t192.0.2.21", text)
        proc = self.run_cmd("add", "app.example.test", "192.0.2.21", "--corefile", core, "--no-reload", ok=False)
        self.assertIn("记录已存在", proc.stderr)
        self.assertIn("2026072302", zfile.read_text())

    def test_add_preserves_fqdn_case_but_matches_case_insensitively(self):
        zfile = self.write("zones/csindex.zone", zone("csindex", 2026080601))
        core = self.write("Corefile", "csindex:53 {{\n file {}\n}}\n".format(zfile))

        self.run_cmd(
            "add", "abcdE.csindex", "10.10.10.10",
            "--corefile", core, "--no-reload", "--no-backup",
        )
        self.assertIn("abcdE.csindex.\tIN\tA\t10.10.10.10", zfile.read_text())

        duplicate = self.run_cmd(
            "add", "abcde.csindex", "10.10.10.10",
            "--corefile", core, "--no-reload", ok=False,
        )
        self.assertIn("记录已存在", duplicate.stderr)

        self.run_cmd(
            "del", "ABCDE.csindex", "10.10.10.10",
            "--corefile", core, "--no-reload", "--no-backup", "--yes",
        )
        self.assertNotIn("abcdE.csindex.", zfile.read_text())

    def test_setcorefile_persists_default_path(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026080602))
        core = self.write("custom/Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))

        configured = self.run_cmd("setcorefile", core)
        self.assertIn(str(core), configured.stdout)
        config = json.loads((self.root / "dns-edit.conf").read_text())
        self.assertEqual(str(core), config["corefile"])

        self.run_cmd(
            "add", "app.example.test", "192.0.2.20",
            "--no-reload", "--no-backup",
        )
        self.assertIn("app.example.test.\tIN\tA\t192.0.2.20", zfile.read_text())
        shown = self.run_cmd("setcorefile")
        self.assertIn("Corefile: {}".format(core), shown.stdout)

    def test_setlog_persists_path_and_preserves_corefile(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026080602))
        core = self.write("custom/Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))
        audit = self.root / "audit" / "dns-operations.jsonl"
        audit.parent.mkdir()

        self.run_cmd("setcorefile", core)
        configured = self.run_cmd("setlog", audit)
        self.assertIn(str(audit), configured.stdout)
        config = json.loads((self.root / "dns-edit.conf").read_text())
        self.assertEqual(str(core), config["corefile"])
        self.assertEqual(str(audit), config["audit_log"])
        self.assertTrue(audit.exists())
        self.assertEqual(0o600, audit.stat().st_mode & 0o777)

        env = os.environ.copy()
        env["DNS_EDIT_AUDIT_LOG"] = ""
        self.run_cmd(
            "add", "ConfiguredLog.example.test", "192.0.2.31",
            "--no-reload", "--no-backup", env=env,
        )
        events = [json.loads(line) for line in audit.read_text().splitlines()]
        self.assertEqual("ADD_RECORD", events[-1]["action"])
        self.assertEqual("ConfiguredLog.example.test.", events[-1]["fqdn"])

        shown = self.run_cmd("setlog", env=env)
        self.assertIn("Audit log: {}".format(audit), shown.stdout)

    def test_setlog_can_be_configured_before_setcorefile(self):
        audit = self.root / "standalone-audit.log"
        self.run_cmd("setlog", audit)
        config = json.loads((self.root / "dns-edit.conf").read_text())
        self.assertNotIn("corefile", config)
        self.assertEqual(str(audit), config["audit_log"])

        env = os.environ.copy()
        env["DNS_EDIT_AUDIT_LOG"] = ""
        shown = self.run_cmd("setcorefile", env=env)
        self.assertIn("Corefile: /etc/coredns/Corefile", shown.stdout)

    def test_setcorefile_preserves_configured_audit_log(self):
        audit = self.root / "preserved-audit.log"
        self.run_cmd("setlog", audit)
        zfile = self.write("zones/example.zone", zone("example.test", 2026080602))
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))
        self.run_cmd("setcorefile", core)

        config = json.loads((self.root / "dns-edit.conf").read_text())
        self.assertEqual(str(core), config["corefile"])
        self.assertEqual(str(audit), config["audit_log"])

    def test_setlog_rejects_missing_directory(self):
        target = self.root / "missing" / "audit.log"
        proc = self.run_cmd("setlog", target, ok=False)
        self.assertIn("审计日志目录不存在", proc.stderr)
        self.assertFalse((self.root / "dns-edit.conf").exists())

    def test_explicit_corefile_overrides_broken_persisted_config(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026080602))
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))
        (self.root / "dns-edit.conf").write_text("not valid json\n")

        self.run_cmd(
            "add", "override.example.test", "192.0.2.21",
            "--corefile", core, "--no-reload", "--no-backup",
        )
        self.assertIn("override.example.test.\tIN\tA\t192.0.2.21", zfile.read_text())

    def test_add_and_delete_write_json_audit_log(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026080603))
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))

        self.run_cmd(
            "add", "AuditCase.example.test", "192.0.2.30",
            "--corefile", core, "--no-reload", "--no-backup",
        )
        self.run_cmd(
            "del", "auditcase.example.test", "192.0.2.30",
            "--corefile", core, "--no-reload", "--no-backup", "--yes",
        )

        events = [json.loads(line) for line in (self.root / "dns-edit-audit.log").read_text().splitlines()]
        self.assertEqual(["ADD_RECORD", "DELETE_RECORD"], [item["action"] for item in events])
        self.assertEqual("AuditCase.example.test.", events[0]["fqdn"])
        self.assertEqual("auditcase.example.test.", events[1]["fqdn"])
        self.assertEqual("A", events[0]["rrtype"])
        self.assertEqual("192.0.2.30", events[0]["value"])
        self.assertEqual(str(core), events[0]["corefile"])
        for event in events:
            self.assertEqual("success", event["status"])
            self.assertTrue(event["time"])
            self.assertTrue(event["operator"])
            self.assertTrue(event["host"])

    def test_rollback_default_restores_latest_edit_and_writes_audit(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026081701))
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))
        self.run_cmd(
            "add", "one.example.test", "192.0.2.61",
            "--corefile", core, "--no-reload", "--no-backup",
        )
        self.run_cmd(
            "add", "two.example.test", "192.0.2.62",
            "--corefile", core, "--no-reload", "--no-backup",
        )
        serial_before = int(re.search(r"\b(\d{10})\b", zfile.read_text()).group(1))

        proc = self.run_cmd(
            "rollback", "--corefile", core, "--no-reload", "--yes",
        )
        self.assertIn("已回退最近 1 次编辑", proc.stdout)
        restored = zfile.read_text()
        self.assertIn("one.example.test.\tIN\tA\t192.0.2.61", restored)
        self.assertNotIn("two.example.test.", restored)
        self.assertGreater(int(re.search(r"\b(\d{10})\b", restored).group(1)), serial_before)
        entries = sorted((self.root / ".dns-edit-history").glob("entry-*.json"))
        self.assertEqual(1, len(entries))
        events = [json.loads(line) for line in (self.root / "dns-edit-audit.log").read_text().splitlines()]
        self.assertEqual(["ADD_RECORD", "ADD_RECORD", "ROLLBACK"], [item["action"] for item in events])
        self.assertEqual(1, events[-1]["steps"])

    def test_history_lists_newest_first_and_shows_selected_detail(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026081701))
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))
        self.run_cmd(
            "add", "one.example.test", "192.0.2.61",
            "--corefile", core, "--no-reload", "--no-backup",
        )
        self.run_cmd(
            "add", "two.example.test", "192.0.2.62",
            "--corefile", core, "--no-reload", "--no-backup",
        )

        listing = self.run_cmd("history", "--corefile", core)
        self.assertIn("历史数量：2/100", listing.stdout)
        lines = [line for line in listing.stdout.splitlines() if re.match(r"\s*\d+\.", line)]
        self.assertEqual(2, len(lines))
        self.assertIn("添加记录 two.example.test A 192.0.2.62", lines[0])
        self.assertIn("添加记录 one.example.test A 192.0.2.61", lines[1])

        detail = self.run_cmd("history", "2", "--corefile", core)
        self.assertIn("历史序号：2", detail.stdout)
        self.assertIn("操作内容：添加记录 one.example.test A 192.0.2.61", detail.stdout)
        self.assertIn("完整命令：dns-edit add one.example.test 192.0.2.61", detail.stdout)
        self.assertIn("涉及文件：", detail.stdout)
        self.assertIn(str(zfile), detail.stdout)

        missing = self.run_cmd("history", "3", "--corefile", core, ok=False)
        self.assertIn("当前仅有 2 次历史操作", missing.stderr)

    def test_history_keeps_one_hundred_edits_and_rollback_one_hundred(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026081701))
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))
        for index in range(1, 102):
            self.run_cmd(
                "add", "item{}.example.test".format(index), "192.0.2.{}".format(70 + index),
                "--corefile", core, "--no-reload", "--no-backup",
            )
        serial_before = int(re.search(r"\b(\d{10})\b", zfile.read_text()).group(1))

        entries = sorted((self.root / ".dns-edit-history").glob("entry-*.json"))
        self.assertEqual(100, len(entries))
        self.run_cmd(
            "rollback", "100", "--corefile", core, "--no-reload", "--yes",
        )
        restored = zfile.read_text()
        self.assertIn("item1.example.test.\tIN\tA\t192.0.2.71", restored)
        for index in range(2, 102):
            self.assertNotIn("item{}.example.test.".format(index), restored)
        self.assertGreater(int(re.search(r"\b(\d{10})\b", restored).group(1)), serial_before)
        self.assertEqual([], sorted((self.root / ".dns-edit-history").glob("entry-*.json")))

    def test_rollback_requires_y_confirmation(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026081701))
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))
        self.run_cmd(
            "add", "undo.example.test", "192.0.2.88",
            "--corefile", core, "--no-reload", "--no-backup",
        )
        edited = zfile.read_text()
        _, output = self.run_tty_cmd(
            "rollback", "--corefile", core, "--no-reload",
            input_data="n\n", ok=False,
        )
        self.assertIn("未确认", output)
        self.assertEqual(edited, zfile.read_text())
        self.run_tty_cmd(
            "rollback", "--corefile", core, "--no-reload",
            input_data="y\n",
        )
        restored = zfile.read_text()
        self.assertNotIn("undo.example.test.", restored)
        self.assertGreater(
            int(re.search(r"\b(\d{10})\b", restored).group(1)),
            int(re.search(r"\b(\d{10})\b", edited).group(1)),
        )

    def test_rollback_addzone_removes_created_file_and_corefile_block(self):
        template = self.write("zones/db.example.test", zone("example.test", 2026081701))
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(template))
        original_core = core.read_text()
        self.run_cmd(
            "addzone", template.parent, "new.example.test", "--corefile", core,
            "--primary-ip", "192.0.2.10", "--no-reload", "--no-backup",
        )
        created = template.parent / "db.new.example.test"
        self.assertTrue(created.exists())
        self.assertIn("new.example.test", core.read_text())

        self.run_cmd(
            "rollback", "--corefile", core, "--no-reload", "--yes",
        )
        self.assertFalse(created.exists())
        self.assertEqual(original_core, core.read_text())

    def test_record_only_rollback_reloads_coredns(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026081701))
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))
        self.run_cmd(
            "add", "undo.example.test", "192.0.2.89",
            "--corefile", core, "--no-reload", "--no-backup",
        )
        bindir = self.root / "rollback-bin"
        bindir.mkdir()
        action_log = self.root / "rollback-systemctl.log"
        systemctl = bindir / "systemctl"
        systemctl.write_text(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> {}\nexit 0\n".format(action_log)
        )
        systemctl.chmod(0o755)
        self.install_fake_sudo(bindir)
        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        self.run_cmd("rollback", "--corefile", core, "--yes", env=env)
        self.assertEqual(["reload coredns"], action_log.read_text().splitlines())

    def test_structural_rollback_restarts_coredns(self):
        template = self.write("zones/db.example.test", zone("example.test", 2026081701))
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(template))
        self.run_cmd(
            "addzone", template.parent, "new.example.test", "--corefile", core,
            "--primary-ip", "192.0.2.10", "--no-reload", "--no-backup",
        )
        bindir = self.root / "structural-rollback-bin"
        bindir.mkdir()
        action_log = self.root / "structural-rollback-systemctl.log"
        systemctl = bindir / "systemctl"
        systemctl.write_text(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> {}\nexit 0\n".format(action_log)
        )
        systemctl.chmod(0o755)
        self.install_fake_sudo(bindir)
        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        self.run_cmd("rollback", "--corefile", core, "--yes", env=env)
        self.assertEqual(["restart coredns"], action_log.read_text().splitlines())

    def test_list_only_shows_address_records_and_exact_fqdn(self):
        zfile = self.write(
            "zones/example.zone",
            zone(
                "example.test", 2026080604,
                "WebCase IN A 192.0.2.40\nweb6 IN AAAA 2001:db8::40\nmail IN MX 10 mail.example.test.",
            ),
        )
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))

        listing = self.run_cmd("list", "--corefile", core)
        self.assertIn("WebCase.example.test 192.0.2.40", listing.stdout)
        self.assertIn("web6.example.test 2001:db8::40", listing.stdout)
        self.assertNotIn("SOA", listing.stdout)
        self.assertNotIn(" IN NS ", listing.stdout)
        self.assertNotIn("serial:", listing.stdout)
        self.assertNotIn("Corefile:", listing.stdout)
        self.assertNotIn(" IN MX ", listing.stdout)

        exact = self.run_cmd("list", "webcase.example.test", "--corefile", core)
        self.assertEqual("WebCase.example.test 192.0.2.40\n", exact.stdout)

        whole_zone = self.run_cmd("list", "example.test", "--corefile", core)
        self.assertIn("WebCase.example.test 192.0.2.40", whole_zone.stdout)
        self.assertIn("web6.example.test 2001:db8::40", whole_zone.stdout)

    def test_list_supports_at_soa_file_without_origin(self):
        zfile = self.write(
            "zones/no-origin.zone",
            "@ IN SOA ns1.example.test. hostmaster.example.test. (\n"
            "  2026080605 3600 1800 604800 300 )\n"
            "  IN NS ns1.example.test.\n"
            "MixedCase IN A 192.0.2.50\n",
        )
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))
        proc = self.run_cmd("list", "--corefile", core)
        self.assertEqual("MixedCase.example.test 192.0.2.50\n", proc.stdout)

    def test_longest_suffix_selects_more_specific_zone_file(self):
        base = self.write("zones/base.zone", zone("example.test", 2026072301))
        dev = self.write("zones/dev.zone", zone("dev.example.test", 2026072305))
        core = self.write(
            "Corefile",
            "example.test:53 {{\n file {}\n}}\ndev.example.test:53 {{\n file {}\n}}\n".format(base, dev),
        )
        self.run_cmd("add", "api.dev.example.test", "192.0.2.44", "--corefile", core, "--no-reload", "--no-backup")
        self.assertNotIn("api.dev.example.test", base.read_text())
        self.assertIn("api.dev.example.test.\tIN\tA\t192.0.2.44", dev.read_text())
        self.assertIn("2026072306", dev.read_text())

    def test_same_file_multiple_zone_blocks_are_rejected_until_split(self):
        content = zone("example.test", 2026072301, "www IN A 192.0.2.20") + "\n" + zone(
            "dev.example.test", 2026072307, "api IN A 192.0.2.40"
        )
        multi = self.write("zones/multi.zone", content)
        core = self.write(
            "Corefile",
            ".:53 {{\n file {} example.test dev.example.test\n}}\n".format(multi),
        )
        proc = self.run_cmd(
            "add", "new.dev.example.test", "2001:db8::10",
            "--corefile", core, "--no-reload", "--no-backup", ok=False,
        )
        self.assertIn("splitzone", proc.stderr)
        self.assertEqual(content, multi.read_text())

        self.run_cmd("splitzone", multi, "--corefile", core, "--no-reload", "--no-backup")
        base = multi.with_name("multi.example.test.zone")
        dev = multi.with_name("multi.dev.example.test.zone")
        self.assertTrue(base.exists())
        self.assertTrue(dev.exists())
        self.assertIn("file {} example.test.".format(base), core.read_text())
        self.assertIn("file {} dev.example.test.".format(dev), core.read_text())
        self.assertEqual(content, multi.read_text())

        self.run_cmd(
            "add", "new.dev.example.test", "2001:db8::10",
            "--corefile", core, "--no-reload", "--no-backup",
        )
        self.assertIn("2026072302", base.read_text())
        self.assertIn("2026072309", dev.read_text())
        self.assertIn("new.dev.example.test.\tIN\tAAAA\t2001:db8::10", dev.read_text())

    def test_delete_relative_record_by_fqdn(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026072310, "api IN A 192.0.2.40"))
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))
        self.run_cmd("del", "api.example.test", "192.0.2.40", "--corefile", core, "--no-reload", "--no-backup", "--yes")
        text = zfile.read_text()
        self.assertNotIn("api IN A 192.0.2.40", text)
        self.assertIn("2026072311", text)

    def test_delete_requires_confirmation_in_noninteractive_mode(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026072310, "api IN A 192.0.2.40"))
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))
        original = zfile.read_text()
        proc = self.run_cmd(
            "del", "api.example.test", "192.0.2.40",
            "--corefile", core, "--no-reload", "--no-backup", ok=False,
        )
        self.assertIn("需要交互确认", proc.stderr)
        self.assertEqual(original, zfile.read_text())

    def test_delete_specific_record_accepts_yes_confirmation(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026072310, "api IN A 192.0.2.40"))
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))
        _, output = self.run_tty_cmd(
            "del", "api.example.test", "192.0.2.40",
            "--corefile", core, "--no-reload", "--no-backup",
            input_data="y\n",
        )
        self.assertIn("HIGH RISK", output)
        text = zfile.read_text()
        self.assertNotIn("api IN A 192.0.2.40", text)
        self.assertIn("2026072311", text)

    def test_bulk_delete_uses_yes_confirmation(self):
        zfile = self.write(
            "zones/example.zone",
            zone("example.test", 2026072310, "api IN A 192.0.2.40\napi IN AAAA 2001:db8::40"),
        )
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))
        original = zfile.read_text()
        _, output = self.run_tty_cmd(
            "del", "api.example.test",
            "--corefile", core, "--no-reload", "--no-backup",
            input_data="n\n", ok=False,
        )
        self.assertIn("未确认", output)
        self.assertEqual(original, zfile.read_text())

        self.run_tty_cmd(
            "del", "api.example.test",
            "--corefile", core, "--no-reload", "--no-backup",
            input_data="y\n",
        )
        text = zfile.read_text()
        self.assertNotIn("api IN A", text)
        self.assertNotIn("api IN AAAA", text)
        self.assertIn("2026072311", text)

    def test_yes_bypasses_delete_confirmation(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026072310, "api IN A 192.0.2.40"))
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))
        self.run_cmd(
            "del", "api.example.test", "192.0.2.40",
            "--corefile", core, "--no-reload", "--no-backup", "--yes",
        )
        self.assertNotIn("api IN A 192.0.2.40", zfile.read_text())

    def test_unmatched_zone_and_invalid_ip_do_not_modify(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026072301))
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))
        original = zfile.read_text()
        self.run_cmd("add", "app.other.test", "192.0.2.20", "--corefile", core, "--no-reload", ok=False)
        self.run_cmd("add", "app.example.test", "999.2.3.4", "--corefile", core, "--no-reload", ok=False)
        self.assertEqual(original, zfile.read_text())


    def test_file_import_and_named_snippet_are_discovered(self):
        zfile = self.write("zones/imported.zone", zone("imported.test", 2026072312))
        self.write("parts/zones.conf", "imported.test:53 {\n import zonefile\n}\n")
        core = self.write(
            "Corefile",
            "(zonefile) {{\n file {}\n}}\nimport parts/*.conf\n".format(zfile),
        )
        proc = self.run_cmd("list", "--corefile", core)
        self.assertIn("ns1.imported.test 192.0.2.10", proc.stdout)
        self.assertNotIn(str(zfile), proc.stdout)

    def test_addzone_creates_dedicated_file_and_updates_corefile(self):
        zfile = self.write("zones/records.db", zone("csindex", 2026072401))
        core = self.write(
            "Corefile",
            "csindex:53 {{\n bind 10.200.101.200\n file {}\n transfer {{\n  to 10.200.101.201\n }}\n}}\n".format(zfile),
        )
        proc = self.run_cmd(
            "addzone", zfile, "sse.csindex", "--corefile", core,
            "--no-reload", "--no-backup",
        )
        newfile = zfile.with_name("records.sse.csindex.db")
        self.assertNotIn("$ORIGIN sse.csindex.", zfile.read_text())
        self.assertTrue(newfile.exists())
        ztext = newfile.read_text()
        ctext = core.read_text()
        self.assertIn("$ORIGIN sse.csindex.", ztext)
        self.assertRegex(ztext, r"\d{8}01 ; serial")
        self.assertIn("ns1 IN  A    10.200.101.200", ztext)
        self.assertIn("ns2 IN  A    10.200.101.201", ztext)
        self.assertIn("csindex:53 {", ctext)
        self.assertIn("sse.csindex:53 {", ctext)
        self.assertNotIn("csindex:53 sse.csindex:53 {", ctext)
        self.assertIn("file {}".format(zfile), ctext)
        self.assertIn("file {} sse.csindex.".format(newfile), ctext)
        self.assertIn("zone=sse.csindex.", proc.stdout)

    def test_addzone_directory_creates_visible_file_and_record_add_matches_it(self):
        zone_dir = self.root / "zones"
        zone_dir.mkdir()
        base = self.write("zones/db.example.test", zone("example.test", 2026072901))
        core = self.write(
            "Corefile",
            "example.test:53 {{\n bind 10.200.101.200\n file {} example.test\n transfer {{\n  to 10.200.101.201\n }}\n}}\n".format(base),
        )
        self.run_cmd(
            "addzone", zone_dir, "sse.example.test", "--corefile", core,
            "--no-reload", "--no-backup",
        )
        child = zone_dir / "db.sse.example.test"
        self.assertTrue(child.exists())
        self.assertIn("$ORIGIN sse.example.test.", child.read_text())
        self.assertIn("file {} sse.example.test.".format(child), core.read_text())
        self.assertIn("example.test:53 {", core.read_text())
        self.assertIn("sse.example.test:53 {", core.read_text())
        self.assertNotIn("example.test:53 sse.example.test:53 {", core.read_text())

        self.run_cmd(
            "add", "api.sse.example.test", "192.0.2.77", "--corefile", core,
            "--no-reload", "--no-backup",
        )
        self.assertIn("api.sse.example.test.\tIN\tA\t192.0.2.77", child.read_text())
        self.assertNotIn("api.sse.example.test.", base.read_text())
        date_prefix = datetime.date.today().strftime("%Y%m%d")
        self.assertRegex(child.read_text(), date_prefix + r"\d{2}")

        self.run_cmd(
            "delzone", zone_dir, "sse.example.test", "--corefile", core,
            "--no-reload", "--no-backup", "--yes",
        )
        self.assertFalse(child.exists())
        self.assertFalse((zone_dir / "db.sse.example.test").exists())
        self.assertNotIn("sse.example.test", core.read_text())

    def test_addzone_clones_zone_plugins_but_not_process_singletons(self):
        zone_dir = self.root / "zones"
        zone_dir.mkdir()
        base = self.write("zones/db.example.test", zone("example.test", 2026072901))
        core = self.write(
            "Corefile",
            "example.test:53 {{\n"
            " errors\n log\n health\n ready\n prometheus :9153\n"
            " bind 10.200.101.200\n cache 30\n reload\n"
            " file {} example.test\n"
            " transfer {{\n  to 10.200.101.201\n }}\n"
            "}}\n".format(base),
        )
        self.run_cmd(
            "addzone", zone_dir, "new.example.test", "--corefile", core,
            "--no-reload", "--no-backup",
        )
        text = core.read_text()
        self.assertEqual(1, len(re.findall(r"(?m)^\s*health\s*$", text)))
        self.assertEqual(1, len(re.findall(r"(?m)^\s*ready\s*$", text)))
        self.assertEqual(1, len(re.findall(r"(?m)^\s*prometheus\s", text)))
        self.assertEqual(1, len(re.findall(r"(?m)^\s*reload\s*$", text)))
        self.assertEqual(2, len(re.findall(r"(?m)^\s*errors\s*$", text)))
        self.assertEqual(2, len(re.findall(r"(?m)^\s*bind\s+10\.200\.101\.200\s*$", text)))
        self.assertEqual(2, len(re.findall(r"(?m)^\s*transfer\s*\{", text)))

    def test_splitblock_migrates_shared_header_to_independent_blocks(self):
        base = self.write("zones/db.example.test", zone("example.test", 2026072901))
        child = self.write("zones/db.sse.example.test", zone("sse.example.test", 2026072902))
        core = self.write(
            "Corefile",
            "example.test:53 sse.example.test:53 {{\n"
            " errors\n log\n health\n ready\n prometheus :9153\n"
            " bind 10.200.101.200\n cache 30\n reload\n"
            " file {} example.test.\n"
            " file {} sse.example.test.\n"
            " transfer {{\n  to 10.200.101.201\n }}\n"
            "}}\n".format(base, child),
        )
        original = core.read_text()
        dry = self.run_cmd("splitblock", "--corefile", core, "--dry-run")
        self.assertIn("[HIGH RISK]", dry.stdout)
        self.assertEqual(original, core.read_text())

        self.run_cmd(
            "splitblock", "--corefile", core, "--yes", "--no-reload", "--no-backup",
        )
        text = core.read_text()
        self.assertIn("example.test:53 {", text)
        self.assertIn("sse.example.test:53 {", text)
        self.assertNotIn("example.test:53 sse.example.test:53 {", text)
        self.assertEqual(1, len(re.findall(r"(?m)^\s*health\s*$", text)))
        self.assertEqual(1, len(re.findall(r"(?m)^\s*ready\s*$", text)))
        self.assertEqual(1, len(re.findall(r"(?m)^\s*prometheus\s", text)))
        self.assertEqual(1, len(re.findall(r"(?m)^\s*reload\s*$", text)))
        self.assertEqual(2, len(re.findall(r"(?m)^\s*file\s+", text)))

        no_op = self.run_cmd(
            "splitblock", "--corefile", core, "--yes", "--no-reload", "--no-backup",
        )
        self.assertIn("没有需要拆分", no_op.stdout)

    def test_splitblock_rejects_one_file_loading_multiple_zones(self):
        shared = self.write("zones/records.db", zone("example.test", 2026072901))
        core = self.write(
            "Corefile",
            "example.test:53 sse.example.test:53 {{\n file {}\n}}\n".format(shared),
        )
        proc = self.run_cmd(
            "splitblock", "--corefile", core, "--yes", "--no-reload", ok=False,
        )
        self.assertIn("splitzone", proc.stderr)

    def test_addzone_sync_slave_dry_run_only_reads_remote(self):
        zone_dir = self.root / "zones"
        zone_dir.mkdir()
        base = self.write("zones/db.example.test", zone("example.test", 2026072901))
        core = self.write(
            "Corefile",
            "example.test:53 {{\n bind 10.200.101.200\n file {} example.test\n transfer {{\n  to 10.200.101.201\n }}\n}}\n".format(base),
        )
        remote = self.write("slave/Corefile", ".:53 {\n forward . 1.1.1.1\n}\n")
        old_remote = remote.read_text()
        env, log = self.fake_ssh_env(remote)
        env["FAKE_SSH_REJECT_READ_STDIN"] = "1"
        proc = self.run_cmd(
            "addzone", zone_dir, "ssh.example.test", "--corefile", core,
            "--sync-slave", "--dry-run", env=env,
            input_data="caller-stdin-must-not-be-consumed\n",
        )
        self.assertIn("Slave 10.200.101.201", proc.stdout)
        self.assertIn("secondary zone ssh.example.test.", proc.stdout)
        self.assertEqual(old_remote, remote.read_text())
        self.assertFalse((zone_dir / "db.ssh.example.test").exists())
        self.assertIn(" cat -- /etc/coredns/Corefile", log.read_text())
        self.assertNotIn("write restart=", log.read_text())

    def test_addzone_sync_slave_no_reload_updates_secondary_block(self):
        zone_dir = self.root / "zones"
        zone_dir.mkdir()
        base = self.write("zones/db.example.test", zone("example.test", 2026072901))
        core = self.write(
            "Corefile",
            "example.test:53 {{\n bind 10.200.101.200\n file {} example.test\n transfer {{\n  to 10.200.101.201\n }}\n}}\n".format(base),
        )
        remote = self.write("slave/Corefile", ".:53 {\n forward . 1.1.1.1\n}\n")
        env, log = self.fake_ssh_env(remote)
        self.run_cmd(
            "addzone", zone_dir, "ssh.example.test", "--corefile", core,
            "--sync-slave", "--no-reload", "--no-backup", env=env,
        )
        remote_text = remote.read_text()
        self.assertEqual(1, remote_text.count("ssh.example.test:53"))
        self.assertIn("bind 10.200.101.201", remote_text)
        self.assertIn("transfer from 10.200.101.200", remote_text)
        self.assertIn("write restart=false", log.read_text().lower())

    def test_delzone_sync_slave_removes_independent_secondary_block(self):
        zone_dir = self.root / "zones"
        zone_dir.mkdir()
        base = self.write("zones/db.example.test", zone("example.test", 2026072901))
        child = self.write("zones/db.old.example.test", zone("old.example.test", 2026072902))
        core = self.write(
            "Corefile",
            "example.test:53 {{\n bind 10.200.101.200\n file {} example.test\n transfer {{\n  to 10.200.101.201\n }}\n}}\n"
            "old.example.test:53 {{\n bind 10.200.101.200\n file {} old.example.test\n transfer {{\n  to 10.200.101.201\n }}\n}}\n".format(base, child),
        )
        remote = self.write(
            "slave/Corefile",
            "example.test:53 {\n secondary {\n  transfer from 10.200.101.200\n }\n}\n\n"
            "old.example.test:53 {\n secondary {\n  transfer from 10.200.101.200\n }\n}\n",
        )
        env, log = self.fake_ssh_env(remote)
        self.run_cmd(
            "delzone", zone_dir, "old.example.test", "--corefile", core,
            "--sync-slave", "--require-slave-sync", "--yes",
            "--no-reload", "--no-backup", env=env,
        )
        self.assertFalse(child.exists())
        self.assertNotIn("old.example.test", core.read_text())
        self.assertNotIn("old.example.test", remote.read_text())
        self.assertIn("example.test:53", remote.read_text())
        self.assertIn("write restart=false", log.read_text().lower())

    def test_addzone_sync_slave_existing_zone_is_not_duplicated(self):
        zone_dir = self.root / "zones"
        zone_dir.mkdir()
        base = self.write("zones/db.example.test", zone("example.test", 2026072901))
        core = self.write(
            "Corefile",
            "example.test:53 {{\n bind 10.200.101.200\n file {} example.test\n transfer {{\n  to 10.200.101.201\n }}\n}}\n".format(base),
        )
        remote = self.write(
            "slave/Corefile",
            "ssh.example.test:53 {\n secondary {\n  transfer from 10.200.101.200\n }\n}\n",
        )
        old_remote = remote.read_text()
        env, log = self.fake_ssh_env(remote)
        proc = self.run_cmd(
            "addzone", zone_dir, "ssh.example.test", "--corefile", core,
            "--sync-slave", "--no-reload", "--no-backup", env=env,
        )
        self.assertIn("跳过重复", proc.stdout)
        self.assertEqual(old_remote, remote.read_text())
        self.assertNotIn("write restart=", log.read_text())

    def test_addzone_sync_slave_best_effort_failure_keeps_master_change(self):
        zone_dir = self.root / "zones"
        zone_dir.mkdir()
        base = self.write("zones/db.example.test", zone("example.test", 2026072901))
        core = self.write(
            "Corefile",
            "example.test:53 {{\n bind 10.200.101.200\n file {} example.test\n transfer {{\n  to 10.200.101.201\n }}\n}}\n".format(base),
        )
        remote = self.write("slave/Corefile", ".:53 {\n forward . 1.1.1.1\n}\n")
        env, _ = self.fake_ssh_env(remote, fail_read=True)
        proc = self.run_cmd(
            "addzone", zone_dir, "best.example.test", "--corefile", core,
            "--sync-slave", "--no-reload", "--no-backup", env=env,
        )
        self.assertIn("[WARN]", proc.stdout)
        self.assertTrue((zone_dir / "db.best.example.test").exists())
        self.assertIn("best.example.test", core.read_text())

    def test_addzone_require_slave_sync_write_failure_rolls_back_master(self):
        zone_dir = self.root / "zones"
        zone_dir.mkdir()
        base = self.write("zones/db.example.test", zone("example.test", 2026072901))
        core = self.write(
            "Corefile",
            "example.test:53 {{\n bind 10.200.101.200\n file {} example.test\n transfer {{\n  to 10.200.101.201\n }}\n}}\n".format(base),
        )
        old_core = core.read_text()
        remote = self.write("slave/Corefile", ".:53 {\n forward . 1.1.1.1\n}\n")
        old_remote = remote.read_text()
        env, _ = self.fake_ssh_env(remote, fail_write=True)
        proc = self.run_cmd(
            "addzone", zone_dir, "strict.example.test", "--corefile", core,
            "--require-slave-sync", "--no-reload", "--no-backup", env=env,
            ok=False,
        )
        self.assertIn("已恢复 Master", proc.stderr)
        self.assertEqual(old_core, core.read_text())
        self.assertEqual(old_remote, remote.read_text())
        self.assertFalse((zone_dir / "db.strict.example.test").exists())

    def test_addzone_recreate_uses_secondary_serial_floor(self):
        zone_dir = self.root / "zones"
        zone_dir.mkdir()
        base = self.write("zones/db.example.test", zone("example.test", 2026072901))
        core = self.write(
            "Corefile",
            "example.test:53 {{\n bind 10.200.101.200\n file {} example.test\n transfer {{\n  to 10.200.101.201\n }}\n}}\n".format(base),
        )
        bindir = self.root / "fake-bin"
        bindir.mkdir()
        dig = bindir / "dig"
        serial_floor = int(datetime.date.today().strftime("%Y%m%d") + "98")
        dig.write_text(
            "#!/bin/sh\n"
            "echo 'sse.example.test. 300 IN SOA ns1.sse.example.test. "
            "admin.sse.example.test. {} 3600 1800 604800 300'\n".format(serial_floor)
        )
        dig.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        self.run_cmd(
            "addzone", zone_dir, "sse.example.test", "--corefile", core,
            "--no-reload", "--no-backup", env=env,
        )
        child = zone_dir / "db.sse.example.test"
        self.assertIn("{} ; serial".format(serial_floor + 1), child.read_text())

    def test_direct_list_shows_zone_metadata_and_records(self):
        base = self.write(
            "zones/db.example.test",
            zone("example.test", 2026072901, "www IN A 192.0.2.20\nmail IN MX 10 mail.example.test."),
        )
        child = self.write(
            "zones/db.dev.example.test",
            zone("dev.example.test", 2026072905, "api IN A 192.0.2.44"),
        )
        core = self.write(
            "Corefile",
            "example.test:53 {{\n bind 10.200.101.200\n file {}\n transfer {{\n  to 10.200.101.201\n }}\n}}\n"
            "dev.example.test:53 {{\n file {}\n}}\n".format(base, child),
        )
        proc = self.run_cmd("list", "--details", "--corefile", core)
        self.assertIn("Mode: direct-zone-files", proc.stdout)
        self.assertIn("- zone: example.test.", proc.stdout)
        self.assertIn("file: {}".format(base), proc.stdout)
        self.assertIn("file_status: ok", proc.stdout)
        self.assertIn("serial: 2026072901", proc.stdout)
        self.assertIn("bind: 10.200.101.200", proc.stdout)
        self.assertIn("transfer_to: 10.200.101.201", proc.stdout)
        self.assertIn("www IN A 192.0.2.20", proc.stdout)
        self.assertIn("mail IN MX 10 mail.example.test.", proc.stdout)
        self.assertIn("api IN A 192.0.2.44", proc.stdout)

        filtered = self.run_cmd("list", "dev.example.test", "--details", "--corefile", core)
        self.assertIn("- zone: dev.example.test.", filtered.stdout)
        self.assertIn("api IN A 192.0.2.44", filtered.stdout)
        self.assertNotIn("- zone: example.test.", filtered.stdout)

    def test_enabledirect_migrates_source_runtime_to_visible_zone_files(self):
        source, base, child, core = self.enable_single_source()
        zone_dir = self.root / "direct-zones"
        proc = self.run_cmd(
            "enabledirect", zone_dir, "--corefile", core, "--dry-run",
        )
        self.assertIn("[DRY-RUN]", proc.stdout)
        self.assertFalse(zone_dir.exists())
        self.assertIn("dns-edit-source:", core.read_text())

        self.run_cmd(
            "enabledirect", zone_dir, "--corefile", core,
            "--no-reload", "--no-backup",
        )
        self.assertFalse((self.root / ".dns-edit-runtime" / "records.csindex.db").exists())
        self.assertFalse((self.root / ".dns-edit-runtime" / "records.sse.csindex.db").exists())
        self.assertNotIn("dns-edit-source:", core.read_text())
        csfile = zone_dir / "db.csindex"
        ssefile = zone_dir / "db.sse.csindex"
        self.assertTrue(csfile.exists())
        self.assertTrue(ssefile.exists())
        self.assertIn("$ORIGIN csindex.", csfile.read_text())
        self.assertIn("$ORIGIN sse.csindex.", ssefile.read_text())
        self.assertIn("file {} csindex.".format(csfile), core.read_text())
        self.assertIn("file {} sse.csindex.".format(ssefile), core.read_text())
        self.assertTrue(source.exists())
        self.assertTrue(base.exists())
        self.assertTrue(child.exists())

        self.run_cmd(
            "add", "api.sse.csindex", "192.0.2.88", "--corefile", core,
            "--no-reload", "--no-backup",
        )
        self.assertIn("api.sse.csindex.\tIN\tA\t192.0.2.88", ssefile.read_text())
        self.assertNotIn("api.sse.csindex.", csfile.read_text())

    def test_addzone_directory_rejects_source_mode_until_migrated(self):
        source, _, _, core = self.enable_single_source()
        zone_dir = self.root / "direct-zones"
        zone_dir.mkdir()
        proc = self.run_cmd(
            "addzone", zone_dir, "new.csindex",
            "--corefile", core, ok=False,
        )
        self.assertIn("enabledirect", proc.stderr)
        self.assertTrue(source.exists())

    def test_addzone_dry_run_and_duplicate_are_safe(self):
        zfile = self.write("zones/records.db", zone("csindex", 2026072401))
        core = self.write(
            "Corefile",
            "csindex:53 {{\n bind 10.200.101.200\n file {}\n}}\n".format(zfile),
        )
        old_zone = zfile.read_text()
        old_core = core.read_text()
        newfile = zfile.with_name("records.sse.csindex.db")
        proc = self.run_cmd(
            "addzone", zfile, "sse.csindex", "--corefile", core, "--dry-run",
        )
        self.assertIn("[DRY-RUN]", proc.stdout)
        self.assertEqual(old_zone, zfile.read_text())
        self.assertEqual(old_core, core.read_text())
        self.assertFalse(newfile.exists())

        self.run_cmd(
            "addzone", zfile, "sse.csindex", "--corefile", core,
            "--no-reload", "--no-backup",
        )
        changed_core = core.read_text()
        changed_new = newfile.read_text()
        proc = self.run_cmd(
            "addzone", zfile, "sse.csindex", "--corefile", core,
            "--no-reload", ok=False,
        )
        self.assertIn("已在 Corefile 中加载", proc.stderr)
        self.assertEqual(old_zone, zfile.read_text())
        self.assertEqual(changed_core, core.read_text())
        self.assertEqual(changed_new, newfile.read_text())

    def test_addzone_root_block_keeps_root_header(self):
        zfile = self.write("zones/records.db", zone("csindex", 2026072401))
        core = self.write(
            "Corefile",
            ".:53 {{\n bind 10.200.101.200\n file {} csindex\n}}\n".format(zfile),
        )
        self.run_cmd(
            "addzone", zfile, "sse.csindex", "--corefile", core,
            "--no-reload", "--no-backup",
        )
        newfile = zfile.with_name("records.sse.csindex.db")
        ctext = core.read_text()
        self.assertIn(".:53 {", ctext)
        self.assertIn("sse.csindex:53", ctext)
        self.assertIn("file {} csindex".format(zfile), ctext)
        self.assertIn("file {} sse.csindex.".format(newfile), ctext)

    def test_delzone_requires_exact_zone_and_updates_corefile(self):
        csfile = self.write("zones/csindex.db", zone("csindex", 2026072401))
        ssefile = self.write("zones/sse.csindex.db", zone("sse.csindex", 2026072401))
        core = self.write(
            "Corefile",
            "csindex:53 sse.csindex:53 {{\n bind 10.200.101.200\n file {} csindex\n file {} sse.csindex\n}}\n".format(csfile, ssefile),
        )
        old_zone = ssefile.read_text()
        old_core = core.read_text()
        _, output = self.run_tty_cmd(
            "delzone", ssefile, "sse.csindex", "--corefile", core,
            "--no-reload", "--no-backup", input_data="wrong.csindex\n", ok=False,
        )
        self.assertIn("HIGH RISK", output)
        self.assertEqual(old_zone, ssefile.read_text())
        self.assertEqual(old_core, core.read_text())

        self.run_tty_cmd(
            "delzone", ssefile, "sse.csindex", "--corefile", core,
            "--no-reload", "--no-backup", input_data="sse.csindex\n",
        )
        self.assertNotIn("$ORIGIN sse.csindex.", ssefile.read_text())
        self.assertNotIn("sse.csindex", core.read_text())
        self.assertIn("csindex:53 {", core.read_text())
        self.assertIn(str(csfile), core.read_text())

    def test_addzone_rejects_imported_corefile_edit(self):
        zfile = self.write("zones/imported.db", zone("imported.test", 2026072401))
        self.write(
            "parts/zone.conf",
            "imported.test:53 {{\n bind 192.0.2.10\n file {}\n}}\n".format(zfile),
        )
        core = self.write("Corefile", "import parts/*.conf\n")
        proc = self.run_cmd(
            "addzone", zfile, "new.test", "--corefile", core,
            "--no-reload", ok=False,
        )
        self.assertIn("import/snippet", proc.stderr)
        self.assertNotIn("$ORIGIN new.test.", zfile.read_text())

    def test_enablesource_dry_run_then_migrates_from_loaded_files(self):
        source, base, child, core = self.make_independent_zones()
        old_source = source.read_text()
        old_core = core.read_text()
        proc = self.run_cmd("enablesource", source, "--corefile", core, "--dry-run")
        self.assertIn("[DRY-RUN]", proc.stdout)
        self.assertEqual(old_source, source.read_text())
        self.assertEqual(old_core, core.read_text())
        self.assertFalse((self.root / ".dns-edit-runtime").exists())

        self.run_cmd(
            "enablesource", source, "--corefile", core,
            "--no-reload", "--no-backup",
        )
        source_text = source.read_text()
        core_text = core.read_text()
        base_runtime = self.root / ".dns-edit-runtime" / "records.csindex.db"
        child_runtime = self.root / ".dns-edit-runtime" / "records.sse.csindex.db"
        self.assertIn("# dns-edit-source: {}".format(source), core_text)
        self.assertIn(str(base_runtime), core_text)
        self.assertIn(str(child_runtime), core_text)
        self.assertNotIn("old.invalid", source_text)
        self.assertIn("2026072406", source_text)
        self.assertIn("codex-sync-20260724 IN A 192.0.2.246", source_text)
        self.assertIn("2026072405", source_text)
        self.assertIn("AUTO-GENERATED BY dns-edit", base_runtime.read_text())
        self.assertIn("SOURCE: {}".format(source), child_runtime.read_text())
        self.assertEqual("2026072406" in base.read_text(), True)

    def test_single_source_add_uses_longest_suffix_and_regenerates_runtime(self):
        source, _, _, core = self.enable_single_source()
        base_runtime = self.root / ".dns-edit-runtime" / "records.csindex.db"
        child_runtime = self.root / ".dns-edit-runtime" / "records.sse.csindex.db"
        old_base_runtime = base_runtime.read_text()
        self.run_cmd(
            "add", "new.sse.csindex", "192.0.2.77", "--corefile", core,
            "--no-reload", "--no-backup",
        )
        text = source.read_text()
        self.assertIn("new.sse.csindex.\tIN\tA\t192.0.2.77", text)
        self.assertIn("2026072406", child_runtime.read_text())
        self.assertIn("new.sse.csindex.\tIN\tA\t192.0.2.77", child_runtime.read_text())
        self.assertEqual(old_base_runtime, base_runtime.read_text())
        self.assertEqual(text.count("2026072406"), 2)

    def test_single_source_list_shows_source_and_runtime(self):
        source, _, _, core = self.enable_single_source()
        proc = self.run_cmd("list", "--details", "--corefile", core)
        self.assertIn("Mode: source-runtime", proc.stdout)
        self.assertIn("Source: {}".format(source), proc.stdout)
        self.assertIn("source: {}".format(source), proc.stdout)
        self.assertIn("runtime:", proc.stdout)
        self.assertIn("runtime_status: ok", proc.stdout)
        self.assertIn("serial: 2026072405", proc.stdout)
        self.assertIn("api IN A 192.0.2.50", proc.stdout)
        self.assertIn("records.sse.csindex.db", proc.stdout)

    def test_single_source_delete_keeps_high_risk_confirmation(self):
        source, _, _, core = self.enable_single_source()
        old_source = source.read_text()
        proc = self.run_cmd(
            "del", "api.sse.csindex", "192.0.2.50", "--corefile", core,
            "--no-reload", "--no-backup", ok=False,
        )
        self.assertIn("需要交互确认", proc.stderr)
        self.assertEqual(old_source, source.read_text())
        self.run_cmd(
            "del", "api.sse.csindex", "192.0.2.50", "--corefile", core,
            "--no-reload", "--no-backup", "--yes",
        )
        self.assertNotIn("api IN A 192.0.2.50", source.read_text())
        runtime = self.root / ".dns-edit-runtime" / "records.sse.csindex.db"
        self.assertNotIn("api IN A 192.0.2.50", runtime.read_text())

    def test_single_source_addzone_sync_slave_updates_secondary_block(self):
        source, _, _, core = self.enable_single_source()
        remote = self.write("slave/Corefile", ".:53 {\n forward . 1.1.1.1\n}\n")
        env, _ = self.fake_ssh_env(remote)
        self.run_cmd(
            "addzone", source, "ssh.csindex", "--corefile", core,
            "--sync-slave", "--no-reload", "--no-backup", env=env,
        )
        remote_text = remote.read_text()
        self.assertIn("ssh.csindex:53", remote_text)
        self.assertIn("bind 10.200.101.201", remote_text)
        self.assertIn("transfer from 10.200.101.200", remote_text)
        self.assertTrue((self.root / ".dns-edit-runtime" / "records.ssh.csindex.db").exists())

    def test_single_source_addzone_and_delzone_update_source_runtime_corefile(self):
        source, _, _, core = self.enable_single_source()
        self.run_cmd(
            "addzone", source, "new.csindex", "--corefile", core,
            "--no-reload", "--no-backup",
        )
        runtime = self.root / ".dns-edit-runtime" / "records.new.csindex.db"
        self.assertTrue(runtime.exists())
        self.assertIn("$ORIGIN new.csindex.", source.read_text())
        self.assertIn(str(runtime), core.read_text())
        old_source = source.read_text()
        old_core = core.read_text()
        _, output = self.run_tty_cmd(
            "delzone", source, "new.csindex", "--corefile", core,
            "--no-reload", "--no-backup", input_data="wrong.csindex\n", ok=False,
        )
        self.assertIn("HIGH RISK", output)
        self.assertEqual(old_source, source.read_text())
        self.assertEqual(old_core, core.read_text())
        self.run_tty_cmd(
            "delzone", source, "new.csindex", "--corefile", core,
            "--no-reload", "--no-backup", input_data="new.csindex\n",
        )
        self.assertFalse(runtime.exists())
        self.assertNotIn("$ORIGIN new.csindex.", source.read_text())
        self.assertNotIn("new.csindex", core.read_text())

    def test_enablesource_restarts_when_corefile_changes(self):
        source, _, _, core = self.make_independent_zones()
        bindir = self.root / "restart-bin"
        bindir.mkdir()
        action_log = self.root / "systemctl-action.log"
        systemctl = bindir / "systemctl"
        systemctl.write_text(
            "#!/bin/sh\nprintf '%s\n' \"$*\" > {}\nexit 0\n".format(action_log)
        )
        systemctl.chmod(0o755)
        self.install_fake_sudo(bindir)
        dig = bindir / "dig"
        dig.write_text(textwrap.dedent(
            """\
            #!/bin/sh
            case "$2" in
              csindex.) echo 'csindex. 300 IN SOA ns1.csindex. hostmaster.csindex. 2026072406 3600 1800 604800 300' ;;
              sse.csindex.) echo 'sse.csindex. 300 IN SOA ns1.sse.csindex. hostmaster.sse.csindex. 2026072405 3600 1800 604800 300' ;;
              *) exit 1 ;;
            esac
            """
        ))
        dig.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        proc = self.run_cmd(
            "enablesource", source, "--corefile", core, "--no-backup", env=env,
        )
        self.assertIn("restart coredns", action_log.read_text())
        self.assertIn("Corefile 已重新加载", proc.stdout)

    def test_single_source_reload_failure_rolls_back_source_and_runtime(self):
        source, _, _, core = self.enable_single_source()
        runtime = self.root / ".dns-edit-runtime" / "records.csindex.db"
        old_source = source.read_text()
        old_runtime = runtime.read_text()
        bindir = self.root / "failing-bin"
        bindir.mkdir()
        systemctl = bindir / "systemctl"
        systemctl.write_text("#!/bin/sh\nexit 1\n")
        systemctl.chmod(0o755)
        self.install_fake_sudo(bindir)
        pidof = bindir / "pidof"
        pidof.write_text("#!/bin/sh\nexit 1\n")
        pidof.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        proc = self.run_cmd(
            "add", "rollback.csindex", "192.0.2.88", "--corefile", core,
            "--no-backup", env=env, ok=False,
        )
        self.assertIn("已恢复 source 和运行文件", proc.stderr)
        self.assertEqual(old_source, source.read_text())
        self.assertEqual(old_runtime, runtime.read_text())

    def test_record_add_and_delete_reload_coredns_for_axfr(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026072320))
        core = self.write("Corefile", "example.test:53 {{\n bind test-only\n file {}\n}}\n".format(zfile))
        bindir = self.root / "restart-bin"
        bindir.mkdir()
        action_log = self.root / "systemctl-action.log"
        systemctl = bindir / "systemctl"
        systemctl.write_text(
            "#!/bin/sh\nprintf '%s\n' \"$*\" >> {}\nexit 0\n".format(action_log)
        )
        systemctl.chmod(0o755)
        self.install_fake_sudo(bindir)
        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        sudo_log = self.root / "sudo-action.log"
        env["FAKE_SUDO_LOG"] = str(sudo_log)

        self.run_cmd("add", "api.example.test", "192.0.2.241", "--corefile", core, env=env)
        self.run_cmd(
            "del", "api.example.test", "192.0.2.241", "--corefile", core,
            "--yes", env=env,
        )
        self.assertEqual(["reload coredns", "reload coredns"], action_log.read_text().splitlines())
        if os.geteuid() == 0:
            self.assertFalse(sudo_log.exists())
        else:
            expected = "-n {} reload coredns".format(systemctl)
            self.assertEqual([expected, expected], sudo_log.read_text().splitlines())

    def test_record_edit_refreshes_slave_when_notify_is_missed(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026072320))
        core = self.write(
            "Corefile",
            "example.test:53 {{\n"
            " bind 127.0.0.1\n"
            " file {} example.test.\n"
            " transfer {{\n  to 10.0.0.2\n }}\n"
            "}}\n".format(zfile),
        )
        bindir = self.root / "secondary-refresh-bin"
        bindir.mkdir()
        action_log = self.root / "secondary-refresh-systemctl.log"
        ssh_log = self.root / "secondary-refresh-ssh.log"
        systemctl = bindir / "systemctl"
        systemctl.write_text(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> {}\nexit 0\n".format(action_log)
        )
        systemctl.chmod(0o755)
        self.install_fake_sudo(bindir)
        ssh = bindir / "ssh"
        ssh.write_text(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$FAKE_SSH_LOG\"\ncat >/dev/null\nexit 0\n"
        )
        ssh.chmod(0o755)
        dig = bindir / "dig"
        dig.write_text(textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import os
            import re
            import sys
            server = sys.argv[1]
            zone_name = sys.argv[2]
            text = open(os.environ["FAKE_ZONE_FILE"]).read()
            serial = int(re.search(r"\\b(\\d{10})\\b", text).group(1))
            refreshed = os.path.exists(os.environ["FAKE_SSH_LOG"])
            if server == "@10.0.0.2" and not refreshed:
                serial -= 1
            print("{} 300 IN SOA ns1. hostmaster. {} 3600 1800 604800 300".format(zone_name, serial))
            """
        ))
        dig.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        env["FAKE_ZONE_FILE"] = str(zfile)
        env["FAKE_SSH_LOG"] = str(ssh_log)

        proc = self.run_cmd(
            "add", "retry.example.test", "192.0.2.242", "--corefile", core,
            env=env,
        )
        self.assertIn("自动通过 SSH reload Slave CoreDNS 主动拉取", proc.stdout)
        self.assertIn("Slave 10.0.0.2 CoreDNS reload 成功", proc.stdout)
        self.assertIn("serial 均已同步", proc.stdout)
        self.assertEqual(["reload coredns"], action_log.read_text().splitlines())
        self.assertIn("root@10.0.0.2 sh -s -- reload coredns", ssh_log.read_text())

    def test_record_edit_restarts_slave_when_slave_reload_does_not_sync(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026072320))
        core = self.write(
            "Corefile",
            "example.test:53 {{\n"
            " bind 127.0.0.1\n"
            " file {} example.test.\n"
            " transfer {{\n  to 10.0.0.2\n }}\n"
            "}}\n".format(zfile),
        )
        bindir = self.root / "secondary-restart-bin"
        bindir.mkdir()
        action_log = self.root / "secondary-restart-systemctl.log"
        ssh_log = self.root / "secondary-restart-ssh.log"
        systemctl = bindir / "systemctl"
        systemctl.write_text(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> {}\nexit 0\n".format(action_log)
        )
        systemctl.chmod(0o755)
        self.install_fake_sudo(bindir)
        ssh = bindir / "ssh"
        ssh.write_text(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$FAKE_SSH_LOG\"\ncat >/dev/null\nexit 0\n"
        )
        ssh.chmod(0o755)
        dig = bindir / "dig"
        dig.write_text(textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import os
            import re
            import sys
            server = sys.argv[1]
            zone_name = sys.argv[2]
            text = open(os.environ["FAKE_ZONE_FILE"]).read()
            serial = int(re.search(r"\\b(\\d{10})\\b", text).group(1))
            actions = 0
            if os.path.exists(os.environ["FAKE_SSH_LOG"]):
                actions = len(open(os.environ["FAKE_SSH_LOG"]).read().splitlines())
            if server == "@10.0.0.2" and actions < 2:
                serial -= 1
            print("{} 300 IN SOA ns1. hostmaster. {} 3600 1800 604800 300".format(zone_name, serial))
            """
        ))
        dig.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        env["FAKE_ZONE_FILE"] = str(zfile)
        env["FAKE_SSH_LOG"] = str(ssh_log)

        proc = self.run_cmd(
            "add", "restart.example.test", "192.0.2.243", "--corefile", core,
            env=env,
        )
        self.assertIn("自动 restart Slave CoreDNS 后再校验一次", proc.stdout)
        self.assertIn("Slave 10.0.0.2 CoreDNS restart 成功", proc.stdout)
        self.assertIn("serial 均已同步", proc.stdout)
        self.assertEqual(["reload coredns"], action_log.read_text().splitlines())
        ssh_actions = ssh_log.read_text().splitlines()
        self.assertEqual(2, len(ssh_actions))
        self.assertIn("root@10.0.0.2 sh -s -- reload coredns", ssh_actions[0])
        self.assertIn("root@10.0.0.2 sh -s -- restart coredns", ssh_actions[1])

    def test_legacy_interface_is_retained(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026072320))
        bindir = self.root / "bin"
        bindir.mkdir()
        systemctl = bindir / "systemctl"
        systemctl.write_text("#!/bin/sh\nexit 0\n")
        systemctl.chmod(0o755)
        self.install_fake_sudo(bindir)
        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        self.run_cmd(zfile, "add", "legacy IN A 192.0.2.88", env=env)
        text = zfile.read_text()
        self.assertIn("legacy IN A 192.0.2.88", text)
        self.assertIn("2026072321", text)

    def test_ambiguous_same_zone_in_different_files_is_rejected(self):
        one = self.write("zones/one.zone", zone("example.test", 2026072301))
        two = self.write("zones/two.zone", zone("example.test", 2026072302))
        core = self.write(
            "Corefile",
            "example.test:53 {{\n file {}\n}}\nexample.test:54 {{\n file {}\n}}\n".format(one, two),
        )
        proc = self.run_cmd("add", "app.example.test", "192.0.2.20", "--corefile", core, "--no-reload", ok=False)
        self.assertIn("同时匹配多个", proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
