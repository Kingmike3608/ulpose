"""Tests in real environments, without mocks. They need an Apple silicon Mac and, the first time, a network connection.
The classes are independent, so parts can run at the same time: python3 -m unittest tests.test_integration.Linux"""
import io
import json
import os
import secrets
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import unittest.mock
import warnings
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ulpose import Error, host, images, project
from ulpose.envs import HOME, Env, built, collect_garbage, prepared, set_remote

ALPINE = {"image": "alpine:3.22", "profile": "minimal"}
MAC = sys.platform == "darwin"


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

    def forward(self, env):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        address, port = env.forward(8000, port).split(":")
        return address, int(port)


class Linux(Case):
    options = ALPINE

    def test_exit_codes_and_crashes(self):
        self.assertEqual(self.env.run("exit 3")["exit_code"], 3)
        r = self.env.run("kill -SEGV $$")
        self.assertEqual((r["exit_code"], r["signal"]), (139, "SIGSEGV"))
        self.assertEqual(r["execution"], "virtualized" if MAC else "containerized")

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
        def entry(name, kind=tarfile.REGTYPE, link=""):
            info = tarfile.TarInfo(name)
            info.type, info.linkname, info.size = kind, link, 4 * (kind == tarfile.REGTYPE)
            return info

        config = self.dir / ".git/config"
        config.parent.mkdir()
        config.write_text("good")
        folder = entry("out", tarfile.DIRTYPE)
        for name, members in {"another file": [entry(".git/config")], "absolute": [entry("/etc/x")], "parent": [entry("out/../../x")],
                              "absolute link": [folder, entry("out/l", tarfile.SYMTYPE, "/etc")],
                              "symbolic link": [folder, entry("out/l", tarfile.SYMTYPE, "../.git"), entry("out/l/config")],
                              "hard link": [folder, entry("out/l", tarfile.LNKTYPE, ".git/config"), entry("out/l")]}.items():
            with tarfile.open(self.dir / "a.tar", "w") as t:
                for m in members:
                    t.addfile(m, io.BytesIO(b"evil"))
            self.env.push(self.dir / "a.tar", "/tmp")
            self.out("printf '#!/bin/sh\ncat /tmp/a.tar' > /tmp/tar && chmod +x /tmp/tar")
            with self.subTest(name), unittest.mock.patch.object(self.env, "tar", "/tmp/tar"), self.assertRaisesRegex(Error, "refusing|unsafe"):
                self.env.pull("out", self.dir)  # the guest answers with an archive of its choice
            self.assertEqual(config.read_text(), "good")
            self.assertEqual([p for p in self.dir.rglob("*") if p.is_symlink()], [])
        with self.assertRaisesRegex(Error, "cannot copy"):
            self.env.pull("missing", self.dir)

    def test_port_forwarding(self):
        self.env.spawn("nc -lk -p 8000 -e echo hello")
        with socket.create_connection(self.forward(self.env), 5) as s:
            self.assertEqual(s.recv(100), b"hello\n")

    def test_memory_limit(self):
        r = self.env.run("""awk 'BEGIN {for (i = 0; ; i++) a[i] = sprintf("%1000d", i)}'""", timeout=60)
        self.assertEqual((r["signal"], r.get("out_of_memory")), ("SIGKILL", True if MAC else None), r)
        self.assertLess(r["seconds"], 5)
        self.assertEqual(self.out("echo alive"), "alive")

    def test_graphics(self):
        env = self.new(**ALPINE)
        self.out("apk add -q xterm", env)
        blank = env.screenshot()
        env.spawn("xterm")
        self.assertIn("xterm", env.input("search", "--sync", "--onlyvisible", "--name", ".", "getwindowname", "%@"))  # waits for a window
        env.input("mousemove", "50", "50", "type", "--delay", "20", "echo typed > /tmp/f\n")
        self.assertEqual(self.out("sleep 0.5; cat /tmp/f", env), "typed")
        self.assertNotEqual(env.screenshot(), blank)
        env.stop()
        self.assertEqual(env.screenshot(), blank)  # a new display, because the old one ended with the environment

    def test_fork_bomb(self):
        try:
            r = self.env.run("f() { f | f & }; f; while :; do :; done", timeout=2)  # the loop itself needs no new process
            self.assertTrue(r["timed_out"] or r["exit_code"], r)
        except Error:
            self.assertFalse(MAC)  # short of memory, the kernel may also kill a container's first process, which stops the container
        if not MAC:
            self.env.stop()  # containers do not track which processes a command left behind, so only a restart ends them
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

    def test_a_failed_resume_loses_nothing(self):
        env = self.new(**ALPINE)
        pid = env.spawn("sleep 1000")["pid"]
        env.suspend()
        saved = env.dir / "state.vzsave"
        saved.chmod(0)  # macOS refuses to open it with the same error while the screen is locked
        with self.assertRaisesRegex(Error, "still saved"):
            env.run("true")
        saved.chmod(0o600)
        self.out(f"kill -0 {pid} && echo kept > /root/f", env)
        env.suspend()
        env.stop()  # gives up the program
        self.assertEqual(self.out("cat /root/f", env), "kept")

    def test_snapshots_are_independent(self):
        env, image = self.new(**ALPINE), f"t-{secrets.token_hex(3)}"
        self.out("echo one > /root/f", env)
        env.snapshot(image)
        self.addCleanup(lambda: [images.path(image).with_suffix(s).unlink(missing_ok=True) for s in (".img", ".json")])
        self.out("echo two > /root/f", env)
        copy = self.new(image=image, profile="minimal")
        self.assertEqual(self.out("cat /root/f", copy), "one")
        with self.assertRaisesRegex(Error, "already"):
            env.snapshot(image)

    def test_an_image_builder_that_crashes_starts_over(self):
        name, run = f"t-{secrets.token_hex(3)}", images.vm.run_to_completion
        images.boot_assets()  # these come from a builder too, but not from the one tested here
        self.addCleanup(lambda: [images.path(name).with_suffix(s).unlink(missing_ok=True) for s in (".img", ".json")])
        with unittest.mock.patch.object(images, "slug", return_value=name), \
             unittest.mock.patch.object(images.vm, "run_to_completion", lambda d, _: (run(d, 60), run(d, 20))):  # the second start finds a used disk
            images.ensure("busybox:1.37-musl", "arm64")
        self.assertEqual(self.out("echo works", self.new(image=name, profile="minimal")), "works")

    def test_idle_environments_shut_down(self):
        env, temporary, forwarded = [self.new(**ALPINE, idle=2, temp=temp) for temp in (False, True, False)]
        self.out("echo kept > /root/f", env)
        self.out("true", temporary)
        self.forward(forwarded)
        self.assertEqual(self.out("sleep 4; echo busy is not idle", env), "busy is not idle")
        pid = env.spawn("sleep 1000")["pid"]
        for _ in range(8):
            time.sleep(0.5)
            self.out(f"kill -0 {pid}", env)  # it was not started anew: short commands are use as well
        time.sleep(5)
        self.assertEqual([e.state() for e in (env, temporary, forwarded)], ["stopped", "stopped", "running"])
        self.assertEqual(self.out("cat /root/f", env), "kept")
        collect_garbage()
        self.assertTrue(temporary.dir.exists())  # this process may still want to use it

    def test_environments_of_a_killed_program_are_removed(self):
        for target in ("linux", "macos") if MAC else ("linux",):
            code = f"""from ulpose.envs import Env
env = Env.create(os={target!r}, image="alpine:3.22", profile="minimal", temp=True)
print(env.name, flush=True)
env.run("sleep 10")"""
            with self.subTest(target), subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True) as p:
                env = Env.get(p.stdout.readline().strip())
                self.addCleanup(env.destroy)
                collect_garbage()
                self.assertTrue(env.dir.exists())
                p.kill()
                p.wait()
                collect_garbage()
                self.assertFalse(env.dir.exists())
                if target == "linux":
                    self.assertNotEqual(env.state(), "running")

    def test_images_with_their_own_user_and_start_command(self):
        env = self.new(image="quay.io/prometheus/node-exporter:v1.9.1", profile="minimal")  # as "nobody", and takes no other command
        self.assertEqual(self.out("id -u; pwd", env), "0\n/work")
        env.stop()
        self.assertEqual(self.out("id -u; pwd", env), "0\n/work")

    @unittest.skipIf(MAC, "a virtual machine asks its programs to end first, and they report that themselves")
    def test_a_stopped_environment_is_not_a_failed_command(self):
        env = self.new(**ALPINE)
        self.out("true", env)
        with ThreadPoolExecutor(1) as pool:
            job = pool.submit(env.run, "sleep 30")
            time.sleep(1)
            env.stop()
            with self.assertRaisesRegex(Error, "stopped while the command was running"):
                job.result()

    def test_a_slow_start_does_not_count_as_idle(self):
        env = self.new(**ALPINE, idle=2)  # stops after one second without use
        config = json.loads((env.dir / "vm.json").read_text())
        init = (images.PKG / "guest/init").read_bytes().replace(b"\nmount", b"\nsleep 3\nmount", 1)
        (env.dir / "initrd").write_bytes(Path(config["initrd"]).read_bytes() + images.cpio([("init", 0o100755, init)]))
        (env.dir / "vm.json").write_text(json.dumps({**config, "initrd": str(env.dir / "initrd")}))
        self.assertEqual(self.out("echo started", env), "started")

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

    def test_cached_files_do_not_pile_up(self):
        env = self.new(image="alpine:3.22", profile="standard")
        for i in range(4):
            self.out(f"dd if=/dev/zero of=/big{i} bs=1M count=300 2>/dev/null", env)
            time.sleep(0.5)
        self.assertLess(env.stats()["memory_mb"], 900)  # of 2 GB; without trimming, about 1300

    def test_deleted_files_give_their_space_back(self):
        env = self.new(image="alpine:3.22")
        self.out("dd if=/dev/urandom of=/big bs=1M count=200 2>/dev/null; sync", env)
        self.assertGreater(env.stats()["disk_mb"], 200)
        self.out("rm /big", env)
        env.stop()
        self.assertLess(env.stats()["disk_mb"], 20)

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
    def program(code, bits=64):
        """A minimal Windows program that consists of the given machine code."""
        machine, header, flags, magic, base, size = {64: (0x8664, 240, 0x22, 0x20B, 0x140000000, "Q"), 32: (0x14C, 224, 0x102, 0x10B, 0x400000 << 32, "I")}[bits]
        head = b"MZ".ljust(60, b"\0") + struct.pack("<I", 64)
        coff = b"PE\0\0" + struct.pack("<HHIIIHH", machine, 1, 0, 0, 0, header, flags)
        optional = struct.pack(f"<HBBIIIIIQIIHHHHHHIIIIHH4{size}II", magic, 14, 0, 512, 0, 0, 4096, 4096, base, 4096, 512, 6, 0, 0, 0, 6, 0,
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
        programs = {
            "ok": (b"\xb8\x2a\0\0\0\xc3", 42),  # mov eax, 42; ret
            "crash": (b"\x31\xc0\x8b\x00\xc3", 0xC0000005),  # reads address 0: an access violation, handled by Wine
            "divide": (b"\x31\xd2\x31\xc9\xf7\xf1\xc3", 0xC0000094),  # by zero
        }
        for name, (code, _) in programs.items():
            for bits in (64, 32):
                (self.dir / f"{name}{bits}.exe").write_bytes(self.program(code, bits))
        self.env.push(self.dir)
        for name, (_, expected) in programs.items():
            for bits in (64, 32):
                with self.subTest(name, bits=bits):
                    r = self.env.run(f"{name}{bits}.exe")
                    self.assertEqual(r["exit_code"], expected, r["output"])
                    self.assertEqual("page fault" in r["output"], name == "crash", r["output"])
                    self.assertNotIn("rosetta error", r["output"])
        (self.dir / "low-byte-zero.exe").write_bytes(self.program(b"\xb8\x00\x01\0\0\xc3"))  # exit code 256 is a failure too
        self.env.push(self.dir)
        self.assertEqual(self.env.run("low-byte-zero.exe")["exit_code"], 256)
        self.assertNotEqual(self.env.call("low-byte-zero.exe"), 0)

    def test_graphics(self):
        self.assertTrue(self.env.run("notepad", timeout=3)["timed_out"])  # no display yet: windows work anyway, as silent installers need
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

    def test_temporary_folder(self):
        real = Path(os.confstr(65537)).resolve()  # what mktemp uses on a Mac: _CS_DARWIN_USER_TEMP_DIR
        if HOME.resolve().is_relative_to(real.parent):
            self.skipTest("ULPOSE_HOME is inside the Mac's temporary folder, where this does not work")
        env = self.new(os="macos")
        made = Path(self.out(f"d=$(mktemp -d -t {env.name}) && touch $d/f && echo $d", env))
        self.assertTrue((made / "f").exists() and made.is_relative_to(env.dir.resolve()), made)
        with tempfile.NamedTemporaryFile("w+", dir=real) as f:
            f.write("private")
            f.flush()
            for command in (f"cat {f.name}", f"echo x > {f.name}", f"rm -f {f.name}", f"ls {real}", f"touch {real}/{env.name}"):
                with self.subTest(command=command):
                    self.assertNotEqual(env.run(command)["exit_code"], 0)
            self.assertEqual(Path(f.name).read_text(), "private")
        env.destroy()
        self.assertEqual((made.exists(), list(real.glob(f"{env.name}*"))), (False, []))

    def test_home_inside_the_temporary_folder(self):
        with tempfile.TemporaryDirectory(dir=os.confstr(65537)) as d, unittest.mock.patch("ulpose.envs.HOME", Path(d)):
            with self.new(os="macos", temp=True) as env:
                self.out('realpath "$PWD"', env)  # looks at every parent folder, as Git and Node do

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

    def test_a_hidden_failure_is_not_a_pass(self):
        for target, image in (("linux", "debian:trixie-slim"), ("linux", "alpine:3.22"), ("macos", None)):
            for command in ("sh -c 'echo bad; exit 3' | tail -1", "sh -c 'echo bad; exit 3'; echo done"):
                with self.subTest(target=target, image=image, command=command):
                    r = project.test(self.dir, target, image=image, test=command)
                    self.assertEqual((r["status"], r["exit_code"], r["output"][:3]), ("failed", 3, "bad"), r)
            with self.subTest(target=target, image=image, setup=True):
                self.assertIn("setup failed", project.test(self.dir, target, image=image, setup="false | cat", test="true").get("reason", ""))
        self.assertIn("&&", project.test(self.dir, "windows", test="ver | more")["reason"])

    def test_nothing_to_run_is_not_a_pass(self):
        self.assertEqual(project.test(self.dir, "linux")["status"], "error")


class Dockerfiles(Case):
    DOCKERFILE = """FROM alpine:3.22
ENV GREETING="good  morning"
WORKDIR /srv/app
RUN adduser -D tester && cat /proc/sys/kernel/random/uuid > /step
COPY . .
RUN printf + >> code
USER tester
"""
    CHECK = r"""echo "$GREETING|$PWD|$(id -u):$(id -g)|$HOME|$(ls .env check.sh code 2>/dev/null | tr '\n' ' ')|$(cat code)|$(cat /step)"; echo seen > /dev/stderr"""

    def test_a_project_runs_in_the_image_that_it_describes(self):
        for name, text in {"Dockerfile": self.DOCKERFILE, "check.sh": self.CHECK, ".dockerignore": "check.sh", ".env": "SECRET=1", "code": "one",
                           "ulpose.json": '{"linux": {"image": "./Dockerfile", "test": "sh check.sh"}}'}.items():
            (self.dir / name).write_text(text)
        image = built(self.dir, "./Dockerfile", host.detect()["arch"])
        self.addCleanup(images.remove, image)
        self.addCleanup(images.remove, f"{image}-layers")
        r = project.test(self.dir)
        self.assertEqual((r["status"], r.get("image")), ("passed", "./Dockerfile"), r)
        self.assertLess(r["prepare_seconds"], 0.5)  # the image was there already
        seen, line = sorted(r["output"].splitlines(), key=len)  # stdout and stderr can arrive in any order
        *found, step = line.split("|")
        self.assertEqual((seen, found), ("seen", ["good  morning", "/srv/app", "1000:1000", "/home/tester", "check.sh code ", "one+"]))
        (self.dir / "code").write_text("two")
        (self.dir / "Dockerfile").write_text(self.DOCKERFILE + "USER 1234\n")
        r = project.test(self.dir)
        self.assertIn(f"good  morning|/srv/app|1234:0|/|check.sh code |two+|{step}\n", r.get("output", ""), r)  # RUN did not run again
        (self.dir / "Dockerfile").write_text(self.DOCKERFILE + "RUN echo the reason; exit 7\n")
        r = project.test(self.dir)
        self.assertEqual((r["status"], "the reason" in r["reason"], r.get("exit_code")), ("error", True, None), r)


@unittest.skipUnless(os.environ.get("ULPOSE_TEST_REMOTE"), "set ULPOSE_TEST_REMOTE to the user@host of a Linux machine with this one's architecture")
class Remote(Case):
    def test_everything(self):
        set_remote("t", os.environ["ULPOSE_TEST_REMOTE"], "linux", host.detect()["arch"])
        self.addCleanup(set_remote, "t")
        env = self.new(backend="remote:t")
        r = env.run("exit 3")
        self.assertEqual((r["exit_code"], r["execution"]), (3, "remote"))
        (self.dir / "a file").write_text("text")
        env.push(self.dir)
        self.assertEqual(env.run('cat "a file"; echo "$X"', env={"X": 'q"$x'})["output"], 'textq"$x\n')
        env.pull("a file", self.dir / "back")
        self.assertEqual((self.dir / "back/a file").read_text(), "text")
        self.assertTrue(env.run("sleep 311 & sleep 312", timeout=1)["timed_out"])
        self.assertEqual(self.out("pgrep -f 'sleep 31[12]' | wc -l", env), "0")
        job = env.spawn("echo started; sleep 313")
        self.assertEqual(self.out(f"sleep 0.2; cat '{job['log']}'", env), "started")
        other = self.new(backend="remote:t")
        env.destroy()
        self.assertEqual(self.out(f"pgrep -f 'sleep 31[3]' | wc -l; ls ~/ulpose-envs", other), f"0\n{other.name}")


@unittest.skipUnless(MAC, "uses an environment as the Linux machine")
class LinuxHost(Case):
    """The same tests on a Linux host, where environments are containers, and over SSH."""
    SETUP = """export DEBIAN_FRONTEND=noninteractive; apt-get update -qq && apt-get install -y -qq --no-install-recommends python3 procps ca-certificates \\
podman catatonit netavark aardvark-dns nftables docker.io docker-cli tini iptables openssh-client openssh-server >/dev/null
ssh-keygen -q -t ed25519 -N '' -f /root/.ssh/id_ed25519 && cp /root/.ssh/id_ed25519.pub /root/.ssh/authorized_keys && ssh-keygen -A
sed 's/^/127.0.0.1 /' /etc/ssh/ssh_host_ed25519_key.pub > /root/.ssh/known_hosts"""
    CONTAINER_TESTS = "Linux " + " ".join("Lifecycle.test_" + t for t in (
        "snapshots_are_independent", "no_network", "mounts", "many_at_once", "idle_environments_shut_down", "environments_of_a_killed_program_are_removed",
        "images_with_their_own_user_and_start_command", "a_stopped_environment_is_not_a_failed_command")) + " Dockerfiles"

    def check(self, prepare, tests, count):
        env = self.new(image=prepared("cache-linux-host-tests", "debian:trixie-slim", "arm64", self.SETUP), profile="full")
        env.push(Path(__file__).parents[1])
        r = env.run(f"{prepare}\npython3 -m unittest {' '.join('tests.test_integration.' + t for t in tests.split())}", timeout=140)
        self.assertEqual(r["exit_code"], 0, r["output"])
        self.assertRegex(r["output"], rf"(?m)^Ran {count} tests? in")
        self.assertNotIn("skipped", r["output"])

    def test_podman(self):
        self.check("", self.CONTAINER_TESTS, 19)

    def test_docker(self):
        self.check("chmod -x /usr/bin/podman; dockerd >/tmp/dockerd.log 2>&1 & while ! docker info >/dev/null 2>&1; do sleep 0.2; done", self.CONTAINER_TESTS, 19)

    def test_ssh(self):
        self.check("mkdir -p /run/sshd; /usr/sbin/sshd; export ULPOSE_TEST_REMOTE=root@127.0.0.1", "Remote", 1)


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
