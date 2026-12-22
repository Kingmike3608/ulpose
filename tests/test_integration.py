"""Tests in real environments, without mocks. They need an Apple silicon Mac and, the first time, a network connection.
The classes are independent, so parts can run at the same time: python3 -m unittest tests.test_integration.Linux"""
import json
import os
import secrets
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ulpose import Error, images, project
from ulpose.envs import HOME, Env

ALPINE = {"image": "alpine:3.22", "profile": "minimal"}


class Case(unittest.TestCase):
    options = None

    @classmethod
    def setUpClass(cls):
        if cls.options:
            cls.env = Env.create(name=f"t-{secrets.token_hex(3)}", **cls.options)
            cls.addClassCleanup(cls.env.destroy)

    def setUp(self):
        warnings.filterwarnings("ignore", "subprocess .* is still running", ResourceWarning)  # VMs outlive their creator
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name).resolve()

    def new(self, **options):
        env = Env.create(name=f"t-{secrets.token_hex(3)}", **options)
        self.addCleanup(env.destroy)
        return env

    def out(self, command, env=None, **options):
        r = (env or self.env).run(command, **options)
        self.assertEqual(r["exit_code"], 0, r["output"])
        return r["output"].strip()


class Linux(Case):
    options = ALPINE

    def test_exit_codes_and_crashes(self):
        self.assertEqual(self.env.run("exit 3")["exit_code"], 3)
        r = self.env.run("kill -SEGV $$")
        self.assertEqual((r["exit_code"], r["signal"]), (139, "SIGSEGV"))
        self.assertEqual(self.env.run("exit 3")["execution"], "virtualized")

    def test_timeout_kills_every_process(self):
        r = self.env.run("sleep 301 & setsid sleep 301 & sleep 301", timeout=1)
        self.assertTrue(r["timed_out"])
        self.assertIsNone(r["exit_code"])
        self.assertEqual(self.out("pgrep -f 'sleep 30[1]' | wc -l"), "0")

    def test_output_is_bounded(self):
        r = self.env.run("yes | head -c 5000000")
        self.assertEqual(r["output_bytes"], 5_000_000)
        self.assertLess(len(r["output"]), 70_000)

    def test_variables_do_not_leak(self):
        value = "secret-" + secrets.token_hex(8)
        with ThreadPoolExecutor(1) as pool:
            job = pool.submit(self.env.run, 'sleep 1; test "$TOKEN" && echo got it', env={"TOKEN": value})
            time.sleep(0.6)
            self.assertNotIn(value, subprocess.run(["ps", "-axww", "-o", "command"], capture_output=True, text=True).stdout)
            self.assertIn("got it", job.result()["output"])
        self.assertNotIn(value, (HOME / "audit.jsonl").read_text())

    def test_push_and_pull(self):
        for name in ("a.txt", ".env", "node_modules/x.js", "sub/ü n.txt"):
            (self.dir / name).parent.mkdir(exist_ok=True)
            (self.dir / name).write_text(name)
        (self.dir / "run.sh").write_text("#!/bin/sh\necho ran")
        (self.dir / "run.sh").chmod(0o755)
        (self.dir / "link").symlink_to("a.txt")
        self.assertEqual(self.env.push(self.dir, "/work/p")["skipped_as_secrets"], [".env"])
        self.assertEqual(self.out("cd p; ./run.sh; cat link 'sub/ü n.txt'; ls .env node_modules 2>/dev/null; touch built"), "ran\na.txtsub/ü n.txt")
        (self.dir / "a.txt").unlink()
        self.env.push(self.dir, "/work/p")
        self.assertEqual(self.out("cd p; ls"), "built\nlink\nrun.sh\nsub")  # a.txt is gone, build output is not
        self.env.pull("p", self.dir / "back")
        self.assertEqual((self.dir / "back/p/sub/ü n.txt").read_text(), "sub/ü n.txt")

    def test_hostile_archives_are_refused(self):
        self.out("mkdir -p evil && ln -sf /etc evil/abs && ln -sf ../../../../outside evil/up")
        with self.assertRaisesRegex(Error, "unsafe"):
            self.env.pull("evil", self.dir)
        self.assertEqual([p for p in self.dir.rglob("*") if p.is_symlink()], [])
        with self.assertRaisesRegex(Error, "cannot copy"):
            self.env.pull("missing", self.dir)

    def test_port_forwarding(self):
        self.env.spawn("nc -lk -p 8000 -e echo hello")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.env.forward(8000, port)
        with socket.create_connection(("127.0.0.1", port), 5) as s:
            self.assertEqual(s.recv(100), b"hello\n")

    def test_memory_limit(self):
        r = self.env.run("""awk 'BEGIN {for (i = 0; ; i++) a[i] = sprintf("%1000d", i)}'""", timeout=60)
        self.assertEqual((r["signal"], r.get("out_of_memory")), ("SIGKILL", True), r)
        self.assertLess(r["seconds"], 5)
        self.assertEqual(self.out("echo alive"), "alive")

    def test_fork_bomb(self):
        r = self.env.run("f() { f | f & }; f; sleep 30", timeout=2)
        self.assertTrue(r["timed_out"] or r["exit_code"], r)
        self.assertLess(int(self.out("ls /proc | grep -c '^[0-9]'")), 100)


class Lifecycle(Case):
    def test_files_survive_a_stop_and_processes_a_suspend(self):
        env = self.new(**ALPINE)
        self.out("echo kept > /root/f", env)
        env.stop()
        self.assertEqual(env.state(), "stopped")
        self.assertEqual(self.out("cat /root/f", env), "kept")
        pid = env.spawn("sleep 1000")["pid"]
        env.suspend()
        self.assertEqual(env.state(), "suspended")
        self.out(f"kill -0 {pid}", env)
        self.assertLess(abs(int(self.out("date +%s", env)) - time.time()), 3)

    def test_snapshots_are_independent(self):
        env, image = self.new(**ALPINE), f"t-{secrets.token_hex(3)}"
        self.out("echo one > /root/f", env)
        env.snapshot(image)
        self.addCleanup(lambda: [images.path(image).with_suffix(s).unlink() for s in (".img", ".json")])
        self.out("echo two > /root/f", env)
        copy = self.new(image=image, profile="minimal")
        self.assertEqual(self.out("cat /root/f", copy), "one")
        with self.assertRaisesRegex(Error, "already taken"):
            env.snapshot(image)

    def test_idle_environments_shut_down(self):
        env, temporary = self.new(**ALPINE, idle=2), self.new(**ALPINE, idle=2, temp=True)
        self.out("echo kept > /root/f", env)
        self.out("true", temporary)
        self.assertEqual(self.out("sleep 4; echo busy is not idle", env), "busy is not idle")
        time.sleep(4)
        self.assertEqual((env.state(), temporary.state()), ("stopped", "stopped"))
        self.assertEqual(self.out("cat /root/f", env), "kept")

    def test_no_network(self):
        env = self.new(**ALPINE, net=False)
        self.assertEqual(self.out("ls /sys/class/net", env), "lo")

    def test_mounts(self):
        (self.dir / "f").write_text("host")
        ro, rw = self.new(**ALPINE, mount=str(self.dir)), self.new(**ALPINE, mount=f"{self.dir}:rw")
        self.assertEqual(self.out("cat f", ro), "host")
        self.assertNotEqual(ro.run("echo x > g")["exit_code"], 0)
        self.assertNotEqual(ro.run("mount -o remount,rw /work; echo x > g")["exit_code"], 0)
        self.out("echo guest > g", rw)
        self.assertEqual((self.dir / "g").read_text(), "guest\n")
        self.assertEqual(self.out("cat g", ro), "guest")

    def test_disk_limit(self):
        env = self.new(**ALPINE, disk_gb=12)
        self.assertGreater(int(self.out("df -k / | awk 'END {print $2}'", env)), 11 << 20)
        with self.assertRaisesRegex(Error, "disk limit"):
            Env.create(**ALPINE, disk_gb=1)

    def test_many_at_once(self):
        with ThreadPoolExecutor(5) as pool:
            done = threading.Event()
            watcher = pool.submit(lambda: [Env.overview() for _ in iter(done.is_set, True)])
            try:
                envs = list(pool.map(lambda _: self.new(**ALPINE), range(4)))
                self.assertEqual(list(pool.map(lambda e: self.out("hostname", e), envs)), [e.name for e in envs])
                list(pool.map(Env.destroy, envs))
            finally:
                done.set()
            self.assertGreater(len(watcher.result()), 5)  # listing never fails, whatever else is going on


class X86(Case):
    options = {"arch": "x86_64", "image": "debian:trixie-slim", "profile": "minimal"}

    def test_runs_x86_64_programs(self):
        self.assertEqual(self.out("uname -m; dpkg --print-architecture"), "x86_64\namd64")

    def test_translation_survives_a_suspend(self):
        self.out("true")
        self.env.suspend()
        self.assertEqual(self.out("dpkg --print-architecture"), "amd64")


class Windows(Case):
    options = {"os": "windows"}

    @staticmethod
    def program(code):
        """A minimal 64-bit Windows program that consists of the given machine code."""
        head = b"MZ".ljust(60, b"\0") + struct.pack("<I", 64)
        coff = b"PE\0\0" + struct.pack("<HHIIIHH", 0x8664, 1, 0, 0, 0, 240, 0x22)
        optional = struct.pack("<HBBIIIIIQIIHHHHHHIIIIHHQQQQII", 0x20B, 14, 0, 512, 0, 0, 4096, 4096, 0x140000000, 4096, 512, 6, 0, 0, 0, 6, 0,
                               0, 8192, 512, 0, 3, 0x8100, 1 << 20, 4096, 1 << 20, 4096, 0, 16) + bytes(128)
        section = b".text\0\0\0" + struct.pack("<IIIIIIHHI", len(code), 4096, 512, 512, 0, 0, 0, 0, 0x60000020)
        return (head + coff + optional + section).ljust(512, b"\0") + code.ljust(512, b"\0")

    def test_commands(self):
        self.assertIn("Microsoft Windows 10", self.out("ver"))
        r = self.env.run('echo "a & b" %MY_VAR%\nexit 5', env={"MY_VAR": 'c "d"'})
        self.assertEqual((r["exit_code"], r["output"].strip()), (5, '"a & b" c "d"'))
        self.assertIn("not Windows", r["note"])
        self.out("echo x> ü.txt")
        self.assertEqual(self.env._posix("ls /work/ü.txt").returncode, 0)
        with self.assertRaisesRegex(Error, "cannot represent"):
            self.env.run("echo 日本")

    def test_programs_and_crashes(self):
        (self.dir / "ok.exe").write_bytes(self.program(b"\xb8\x2a\0\0\0\xc3"))  # mov eax, 42; ret
        (self.dir / "crash.exe").write_bytes(self.program(b"\x31\xc0\x8b\x00\xc3"))  # reads address 0
        self.env.push(self.dir)
        self.assertEqual(self.env.run("ok.exe")["exit_code"], 42)
        r = self.env.run("crash.exe")
        self.assertEqual(r["exit_code"], 0xC0000005, r["output"])  # an access violation, handled by Wine
        self.assertIn("page fault", r["output"])
        self.assertNotIn("rosetta error", r["output"])
        (self.dir / "low-byte-zero.exe").write_bytes(self.program(b"\xb8\x00\x01\0\0\xc3"))  # exit code 256 is a failure too
        self.env.push(self.dir)
        self.assertEqual(self.env.run("low-byte-zero.exe")["exit_code"], 256)
        self.assertNotEqual(self.env.call("low-byte-zero.exe"), 0)

    def test_graphics(self):
        blank = self.env.screenshot()
        self.env.spawn("notepad")
        end = time.time() + 20
        while (shot := self.env.screenshot()) == blank and time.time() < end:
            time.sleep(0.5)
        self.assertNotEqual(shot, blank)
        self.env.input("type", "hello")
        while (typed := self.env.screenshot()) == shot and time.time() < end:
            time.sleep(0.5)
        self.assertNotEqual(typed, shot)


class MacOS(Case):
    options = {"os": "macos"}

    def test_confinement(self):
        self.assertEqual(self.out("sw_vers -productName; echo x > f; cat f"), "macOS\nx")
        for command in (f"echo x > {HOME}/escape", "echo x > /private/tmp/ulpose-escape", f"ls {Path.home()}", f"cat {HOME}/id_ed25519"):
            with self.subTest(command=command):
                self.assertNotEqual(self.env.run(command)["exit_code"], 0)
        self.assertFalse((HOME / "escape").exists() or Path("/private/tmp/ulpose-escape").exists())

    def test_host_variables_stay_out(self):
        os.environ["ULPOSE_TEST_SECRET"] = "x"
        self.assertNotIn("ULPOSE_TEST_SECRET", self.out("env"))

    def test_network_switch(self):
        with socket.create_server(("127.0.0.1", 0)) as s:
            command = f"nc -z -w 2 127.0.0.1 {s.getsockname()[1]}"
            self.out(command)
            self.assertNotEqual(self.new(os="macos", net=False).run(command)["exit_code"], 0)

    def test_timeout_and_background(self):
        self.assertTrue(self.env.run("sleep 302 & sleep 302", timeout=1)["timed_out"])
        self.assertNotEqual(subprocess.run(["pgrep", "-f", "sleep 302"]).returncode, 0)
        job = self.env.spawn("echo started; sleep 1")
        time.sleep(0.5)
        self.assertEqual(self.out(f"cat {job['log']}"), "started")


class Projects(Case):
    def test_matrix(self):
        config = {"linux": {"image": "alpine:3.22", "setup": f"echo {secrets.token_hex(4)} > dep", "test": "cat dep"},
                  "macos": {"test": "exit 9"}, "windows": {"test": "ver"}}
        (self.dir / "ulpose.json").write_text(json.dumps(config))
        r = project.matrix(self.dir, ["linux", "macos", "windows", "windows/arm64"])["results"]
        self.assertEqual([x["status"] for x in r], ["passed", "failed", "passed", "unavailable"], r)
        self.assertEqual([x.get("execution") for x in r], ["virtualized", "native", "compatibility-layer", None])
        self.assertEqual(r[0]["image"], "alpine:3.22")
        self.assertEqual(r[1]["exit_code"], 9)
        again = project.test(self.dir, "linux")
        self.assertEqual(again["status"], "passed")
        self.assertLess(again["prepare_seconds"], 0.5)  # the setup step came from the cache
        for name in images.available():
            if images.info(name).get("setup") == config["linux"]["setup"]:
                images.path(name).unlink()
                images.path(name).with_suffix(".json").unlink()

    def test_nothing_to_run_is_not_a_pass(self):
        self.assertEqual(project.test(self.dir, "linux")["status"], "error")


class Agent(Case):
    def test_session(self):
        (self.dir / "f.txt").write_text("from host")
        p = subprocess.Popen([sys.executable, "-m", "ulpose", "mcp", "--root", str(self.dir)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)  # cleanups run in reverse: end the input, let the server exit, then close
        self.addCleanup(p.wait, 30)
        self.addCleanup(p.stdin.close)
        replies, arrived = {}, threading.Condition()

        def read():
            for line in p.stdout:
                with arrived:
                    m = json.loads(line)
                    replies[m["id"]] = {**m, "at": time.time()}
                    arrived.notify_all()

        threading.Thread(target=read, daemon=True).start()
        ids = iter(range(1, 100))

        def send(method, **params):
            i = next(ids)
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n")
            p.stdin.flush()
            return i

        def wait(i):
            with arrived:
                self.assertTrue(arrived.wait_for(lambda: i in replies, 60))
            return replies[i]["result"]

        def tool(name, **arguments):
            r = wait(send("tools/call", name=name, arguments=arguments))
            self.assertFalse(r.get("isError"), r)
            return json.loads(r["content"][0]["text"])

        self.assertIn("instructions", wait(send("initialize", protocolVersion="2025-06-18")))
        self.assertGreaterEqual(len(wait(send("tools/list"))["tools"]), 15)
        name = tool("create_environment", image="alpine:3.22", profile="minimal")["name"]
        try:
            self.assertEqual(tool("push_files", environment=name)["files"], 1)
            self.assertEqual(tool("run_command", environment=name, command="cat f.txt")["output"], "from host")
            slow = send("tools/call", name="run_command", arguments={"environment": name, "command": "sleep 1"})
            quick = send("ping")
            wait(slow), wait(quick)
            self.assertLess(replies[quick]["at"], replies[slow]["at"])  # one slow command does not block the server
            for call in ({"name": "pull_files", "arguments": {"environment": name, "source": "f.txt", "destination": "/tmp"}},
                         {"name": "create_environment", "arguments": {"mount": "/"}}):
                self.assertIn("outside", wait(send("tools/call", **call))["content"][0]["text"])
            self.assertIn(name, [e["name"] for e in tool("list_environments")])
        finally:
            tool("destroy_environment", environment=name)


if __name__ == "__main__":
    unittest.main()
