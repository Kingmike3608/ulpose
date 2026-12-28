"""Fast checks that start no environment, so they run on any OS."""
import errno
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("ULPOSE_HOME", tempfile.mkdtemp())  # keep the user's own environments out of this

from ulpose import Error, envs, host, images, mcp, project, vm  # noqa: E402

MAC = {"os": "macos", "arch": "arm64", "hypervisor": True, "compiler": True, "rosetta": True, "rosetta_linux": True}
LINUX = {"os": "linux", "arch": "x86_64", "container_cli": "podman"}
WINDOWS = {"os": "windows", "arch": "x86_64", "container_cli": "docker"}
REAL_WINDOWS = {"name": "pc", "target": "me@pc", "os": "windows", "arch": "x86_64"}


class Selection(unittest.TestCase):
    def test_every_host_and_target(self):
        cases = [  # host, target, arch, expected execution, or a word the refusal must contain
            (MAC, "linux", "arm64", "virtualized"), (MAC, "linux", "x86_64", "virtualized"),
            (MAC, "windows", "x86_64", "compatibility-layer"), (MAC, "windows", "arm64", Error("licence")),
            (MAC, "macos", "arm64", "native"), (MAC, "macos", "x86_64", "native"),
            (LINUX, "linux", "x86_64", "containerized"), (LINUX, "linux", "arm64", Error("arm64 CPU")),
            (LINUX, "windows", "x86_64", "compatibility-layer"), (LINUX, "macos", "arm64", Error("Apple")),
            (WINDOWS, "linux", "x86_64", "containerized"), (WINDOWS, "macos", "arm64", Error("Apple")),
        ]
        for h, target, arch, expected in cases:
            with self.subTest(host=h["os"], target=target, arch=arch):
                if isinstance(expected, Error):
                    with self.assertRaisesRegex(Error, str(expected)):
                        host.select(h, target, arch)
                else:
                    self.assertEqual(host.select(h, target, arch)["execution"], expected)

    def test_missing_parts_are_named(self):
        for change, hint in (({"hypervisor": False}, "hardware virtualization"), ({"compiler": False}, "xcode-select"),
                             ({"arch": "x86_64"}, "Apple silicon"), ({"rosetta_linux": False}, "install-rosetta")):
            with self.assertRaisesRegex(Error, hint):
                host.select({**MAC, **change}, "linux", "x86_64")
        with self.assertRaisesRegex(Error, "Podman"):
            host.select({**LINUX, "container_cli": None}, "linux", "x86_64")

    def test_compatibility_layers_are_labelled_and_can_be_refused(self):
        self.assertIn("not Windows", host.select(MAC, "windows", "x86_64")["note"])
        with self.assertRaisesRegex(Error, "excluded by your options"):
            host.select(MAC, "windows", "x86_64", real=True)
        self.assertEqual(host.select(MAC, "windows", "x86_64", [REAL_WINDOWS], real=True)["execution"], "remote")

    def test_unknown_names(self):
        with self.assertRaises(Error):
            host.select(MAC, "beos", "arm64")
        with self.assertRaises(Error):
            host.select(MAC, "linux", "arm64", backend="firecracker")


class Environments(unittest.TestCase):
    def test_limits_that_a_backend_does_not_have_are_refused(self):
        for backend in (envs.Container, envs.Native, envs.Remote):
            for option in ({"disk_gb": 20}, {"nested": True}):
                env = backend({"name": "x", "backend": "remote:x"})
                with self.subTest(backend=backend.__name__, **option), self.assertRaisesRegex(Error, "no disk limit and no nested virtualization"):
                    env._create(LINUX, **{"mount": None, "disk_gb": None, "nested": False, **option})

    def test_only_abandoned_environments_are_garbage(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.object(envs, "HOME", Path(home)):
            envs.set_remote("pc", "me@pc", "linux", "arm64")
            with mock.patch.object(host, "detect", return_value=MAC):
                owned = envs.Env.create(os="macos", name="owned", temp=True)
            locked = {"claimed": True}
            for name, backend, change in (("abandoned", "native", locked), ("permanent", "native", {"temp": False}),
                                          ("on-pc", "remote:pc", locked), ("on-forgotten-pc", "remote:gone", locked),
                                          # an older version made these, and locked nothing
                                          ("old-running", "native", {}), ("old-gone", "remote:gone", {}), ("old-new", "remote:gone", {"created": time.time()})):
                env = envs.BACKENDS[backend.split(":")[0]]({"name": name, "backend": backend, "temp": True, "created": 0, **change})
                env.dir.mkdir()
                env._save()
            envs.collect_garbage()
            self.assertEqual([e.name for e in envs.Env.list()], ["old-new", "old-running", "on-pc", "owned", "permanent"])
            owned._release()  # as the system does when a process ends
            envs.collect_garbage()
            self.assertEqual([e.name for e in envs.Env.list()], ["old-new", "old-running", "on-pc", "permanent"])

    def test_a_container_may_disappear_while_it_is_listed(self):
        env = envs.Container({"name": "x", "cli": "false", "container": "x"})
        with mock.patch.object(env, "state", return_value="running"):  # it was, a moment ago
            self.assertEqual(env.stats(), {})


class Files(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name).resolve()

    def write(self, **files):
        for name, text in files.items():
            p = self.root / name.replace("__", "/")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)

    def test_secrets_and_dependencies_stay_behind(self):
        for name in ("a.py", ".env", ".env.local", ".env.example", "sub/server.key", "id_rsa", "id_rsa.pub", "node_modules/x/i.js", ".git/config"):
            self.write(**{name.replace("/", "__"): ""})
        files, held = envs.project_files(self.root)
        self.assertEqual(set(files), {"a.py", ".env.example", "id_rsa.pub"})
        self.assertEqual(set(held), {".env", ".env.local", "sub/server.key", "id_rsa"})
        self.assertIn(".env", envs.project_files(self.root, include_secrets=True)[0])

    def test_project_detection_and_overrides(self):
        self.write(**{"package.json": "{}", "ulpose.json": '{"windows": {"test": "run.bat"}, "linux": {"image": "node:20"}}'})
        info = project.inspect(self.root)
        self.assertEqual(info["language"], "javascript")
        self.assertEqual(info["targets"]["linux"]["image"], "node:20")
        self.assertEqual(info["targets"]["linux"]["test"], "npm test")
        self.assertEqual(info["targets"]["windows"], {"test": "run.bat"})
        self.assertNotIn("image", info["targets"]["macos"])
        self.write(**{"ulpose.json": "{"})
        with self.assertRaisesRegex(Error, "not valid JSON"):
            project.inspect(self.root)

    def test_a_project_cannot_ask_for_access_to_the_host(self):
        for config in ({"linux": {"mount": "/:rw"}}, {"windows": {"backend": "remote:prod"}}, {"linux": {"name": "x"}}, {"linux": "x"}, {"beos": {}}, []):
            self.write(**{"ulpose.json": json.dumps(config)})
            with self.subTest(config=config), self.assertRaisesRegex(Error, "only these settings"):
                project.inspect(self.root)
        (self.root / "evil.json").write_text("{}")
        self.assertFalse(images.saved(os.path.relpath(self.root / "evil", images.HOME / "images")))

    def test_agents_cannot_leave_their_directory(self):
        mcp.root = self.root
        (self.root / "link").symlink_to("/etc")
        self.assertEqual(mcp._host_path("sub/file"), self.root / "sub/file")
        for path in ("..", "/etc/passwd", "link/passwd", "a/../../b"):
            with self.subTest(path=path), self.assertRaisesRegex(Error, "outside"):
                mcp._host_path(path)


class Parsing(unittest.TestCase):
    def test_image_references(self):
        digest = "sha256:" + "a" * 64
        for ref, expected in {"alpine": ("registry-1.docker.io", "library/alpine", "latest"), "node:lts-slim": ("registry-1.docker.io", "library/node", "lts-slim"),
                              "grafana/grafana:11": ("registry-1.docker.io", "grafana/grafana", "11"), "ghcr.io/a/b/c:1.0": ("ghcr.io", "a/b/c", "1.0"),
                              f"quay.io/x/y@{digest}": ("quay.io", "x/y", digest)}.items():
            r = images.Registry(ref)
            self.assertEqual((r.host, r.repo, r.want), expected)
        for ref in ("", "UPPER", "a b", "x;rm", "http://x/y"):
            with self.assertRaises(Error):
                images.Registry(ref)

    def test_every_image_has_a_name_of_its_own(self):
        refs = ("alpine:3.22@sha256:" + "a" * 64, "alpine:3.22@sha256:" + "a" * 63 + "b", "acme/web:1", "acme-web:1", "acme/web:v1", "acme/web:V1")
        names = [images.slug(ref, arch) for ref in refs for arch in ("arm64", "x86_64")]
        self.assertEqual(len(set(names)), len(names), names)
        self.assertTrue(all(envs.IMAGE.fullmatch(n) for n in names), names)

    def test_an_image_for_another_processor_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            config = Path(d) / "config"
            config.write_text('{"architecture": "arm64"}')
            found = {"config": {"digest": "sha256:1"}, "layers": []}, "sha256:2"  # not a list of images to choose from
            with mock.patch.multiple(images.Registry, login=mock.DEFAULT, manifest=mock.Mock(return_value=found), blob=mock.Mock(return_value=config)), \
                 mock.patch.object(images, "boot_assets", side_effect=AssertionError("accepted")), self.assertRaisesRegex(Error, "no linux/amd64"):
                images.ensure("alpine@sha256:" + "a" * 64, "x86_64")

    def test_a_stuck_image_builder_shows_what_it_said_last(self):
        stuck = mock.Mock(**{"wait.side_effect": subprocess.TimeoutExpired("vm", 9)})
        with tempfile.TemporaryDirectory() as d, mock.patch.object(vm, "spawn", return_value=stuck):
            (Path(d) / "console.log").write_text("Kernel panic")
            (Path(d) / "vmm.log").touch()
            with self.assertRaisesRegex(Error, "timed out after 9s:\nKernel panic"):
                vm.run_to_completion(Path(d), 9)
        stuck.kill.assert_called()

    def test_a_helper_that_exits_while_it_is_asked_has_stopped(self):
        with mock.patch.object(envs, "socket") as s:
            s.socket.return_value.__enter__.return_value.sendall.side_effect = OSError(errno.ENOTCONN, "Socket is not connected")
            self.assertIsNone(envs.MicroVM({"name": "x"})._control("status"))

    def test_every_vm_has_its_own_hardware_address(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.object(vm, "HOME", Path(home)):
            seen = []
            for d in ("envs/one", "b123", "envs/two"):  # b...: a VM that builds an image
                seen.append(vm._free_mac())
                (Path(home) / d).mkdir(parents=True)
                (Path(home) / d / "vm.json").write_text(json.dumps({"mac": seen[-1]}))
            self.assertEqual([m[-2:] for m in seen], ["00", "01", "02"])
            (Path(home) / "envs/one/vm.json").unlink()
            self.assertEqual(vm._free_mac(), seen[0])  # free again

    def test_spaces_in_the_path(self):
        with mock.patch.object(envs, "HOME", Path("/a b")):
            _, *options, _ = envs.MicroVM({"name": "x", "idle": 0}).argv("true")
        parsed = subprocess.run(["ssh", "-G", *options], capture_output=True, text=True)
        self.assertIn("\ncontrolpath /a b/envs/x/cm\n", parsed.stdout, parsed.stderr)

    def test_output_is_bounded(self):
        c = envs._Capture(io.BufferedReader(io.BytesIO(b"start" + b"x" * 1_000_000 + b"end")), 1000)
        text = c.text()
        self.assertTrue(text.startswith("start") and text.endswith("end") and "bytes omitted" in text)
        self.assertLess(len(text), 1100)
        self.assertEqual(c.total, 1_000_008)

    def test_no_part_of_a_test_command_fails_unnoticed(self):
        for shell in filter(None, map(shutil.which, ("sh", "bash", "dash"))):
            def code(command):
                return subprocess.run([shell, "-c", envs.strict(command, "linux")], capture_output=True).returncode
            pipes = subprocess.run([shell, "-c", "set -o pipefail"], capture_output=True).returncode == 0  # an old dash cannot
            with self.subTest(shell=shell):
                self.assertEqual([code("true | cat; true"), code("(exit 3); true"), code("(exit 3) | cat")], [0, 3, 3 if pipes else 0])
        for command in ("a.exe | more", "a.exe & b.exe", "a.exe\nb.exe", 'a.exe "x\nb.exe "', 'a.exe "x" | more'):
            with self.subTest(command=command), self.assertRaisesRegex(Error, "&&"):
                envs.strict(command, "windows")
        for command in ("a.exe 2>&1", 'a.exe "x | y & z"', "a.exe && b.exe || exit /b 1", "echo a ^| b", "a.exe\n"):
            self.assertEqual(envs.strict(command, "windows"), command)

    def test_report_says_how_each_result_was_obtained(self):
        text = project.markdown({"project": "/x/app", "time": "now", "host": {"os": "macos", "version": "15", "arch": "arm64"}, "results": [
            {"os": "windows", "arch": "x86_64", "status": "passed", "execution": "compatibility-layer", "note": host.WINE, "seconds": 1.0},
            {"os": "windows", "arch": "arm64", "status": "unavailable", "reason": "needs a licence"}]})
        self.assertIn("| windows/x86_64 | passed | compatibility-layer | 1.0 s | - | Wine, not Windows", text)
        self.assertIn("| windows/arm64 | unavailable | not run |", text)


class Protocol(unittest.TestCase):
    def ask(self, method, **params):
        return mcp.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

    def test_handshake(self):
        self.assertEqual(self.ask("initialize", protocolVersion="2025-06-18")["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(self.ask("initialize", protocolVersion="1999-01-01")["result"]["protocolVersion"], mcp.PROTOCOLS[0])
        self.assertIsNone(mcp.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(self.ask("nope")["error"]["code"], -32601)

    def test_every_tool_is_described(self):
        for t in self.ask("tools/list")["result"]["tools"]:
            with self.subTest(tool=t["name"]):
                self.assertGreater(len(t["description"]), 20)
                self.assertTrue(all(p.get("type") for p in t["inputSchema"]["properties"].values()))
        json.dumps(self.ask("tools/list"))

    def test_testing_a_project_costs_an_agent_little(self):
        tools = self.ask("tools/list")["result"]["tools"]
        self.assertEqual([t["name"] for t in tools if t.get("_meta", {}).get("anthropic/alwaysLoad")], ["run_tests"])
        report = {"results": [{"status": s, "exit_code": c, "digest": "sha256:1", "output": "." * 9000 + "end"} for s, c in (("passed", 0), ("failed", 1))]}
        with mock.patch.object(project, "matrix", return_value=report):
            passed, failed = json.loads(self.ask("tools/call", name="run_tests")["result"]["content"][0]["text"])["results"]
        self.assertEqual((passed["status"], len(passed["output"]), passed["output"][-3:]), ("passed", 2000, "end"))
        self.assertEqual((failed["status"], failed["exit_code"], len(failed["output"])), ("failed", 1, 9003))
        self.assertNotIn("digest", passed)

    def test_failures_are_reported_to_the_agent(self):
        for name, args in (("nope", {}), ("run_command", {}), ("run_command", {"environment": "missing", "command": "x"}), ("inspect_project", {"path": "/etc"})):
            with self.subTest(tool=name, args=args):
                self.assertTrue(self.ask("tools/call", name=name, arguments=args)["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
