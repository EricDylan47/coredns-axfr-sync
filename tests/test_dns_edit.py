#!/usr/bin/env python3
import errno
import os
import pty
import pathlib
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

    def run_cmd(self, *args, ok=True, env=None, input_data=None):
        proc = subprocess.run(
            [str(SCRIPT)] + [str(item) for item in args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            env=env,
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
            env=env,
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

    def test_same_file_multiple_zone_blocks(self):
        content = zone("example.test", 2026072301, "www IN A 192.0.2.20") + "\n" + zone(
            "dev.example.test", 2026072307, "api IN A 192.0.2.40"
        )
        multi = self.write("zones/multi.zone", content)
        core = self.write(
            "Corefile",
            ".:53 {{\n file {} example.test dev.example.test\n}}\n".format(multi),
        )
        self.run_cmd("add", "new.dev.example.test", "2001:db8::10", "--corefile", core, "--no-reload", "--no-backup")
        text = multi.read_text()
        first, second = text.split("$ORIGIN dev.example.test.", 1)
        self.assertIn("2026072301", first)
        self.assertIn("2026072308", second)
        self.assertIn("new.dev.example.test.\tIN\tAAAA\t2001:db8::10", second)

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

    def test_bulk_delete_requires_exact_fqdn_confirmation(self):
        zfile = self.write(
            "zones/example.zone",
            zone("example.test", 2026072310, "api IN A 192.0.2.40\napi IN AAAA 2001:db8::40"),
        )
        core = self.write("Corefile", "example.test:53 {{\n file {}\n}}\n".format(zfile))
        original = zfile.read_text()
        _, output = self.run_tty_cmd(
            "del", "api.example.test",
            "--corefile", core, "--no-reload", "--no-backup",
            input_data="api.other.test\n", ok=False,
        )
        self.assertIn("确认内容不匹配", output)
        self.assertEqual(original, zfile.read_text())

        self.run_tty_cmd(
            "del", "api.example.test",
            "--corefile", core, "--no-reload", "--no-backup",
            input_data="api.example.test\n",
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
        self.assertIn("imported.test.", proc.stdout)
        self.assertIn(str(zfile), proc.stdout)

    def test_legacy_interface_is_retained(self):
        zfile = self.write("zones/example.zone", zone("example.test", 2026072320))
        bindir = self.root / "bin"
        bindir.mkdir()
        systemctl = bindir / "systemctl"
        systemctl.write_text("#!/bin/sh\nexit 0\n")
        systemctl.chmod(0o755)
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
