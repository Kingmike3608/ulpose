"""Host side of the microVM: compiles the Swift helper on first use, configures it and launches it."""
import hashlib
import json
import os
import shutil
import subprocess
from contextlib import contextmanager, suppress
from pathlib import Path

from . import Error

PKG = Path(__file__).parent
HOME = Path(os.environ.get("ULPOSE_HOME", "~/.ulpose")).expanduser()


@contextmanager
def lock(name):
    """Serialises expensive one-time work between concurrent CLI and agent processes."""
    import fcntl  # POSIX only; imported here so that `ulpose doctor` still loads on Windows

    path = HOME / "locks" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def helper():
    """Path of the compiled and signed ulpose-vmm; rebuilt whenever its source changes."""
    src = PKG / "vmm" / "main.swift"
    exe = HOME / "bin" / f"ulpose-vmm-{hashlib.sha256(src.read_bytes()).hexdigest()[:12]}"
    if exe.exists():
        return exe
    if not shutil.which("swiftc"):
        raise Error("the microVM helper needs Apple's compiler: run `xcode-select --install`")
    with lock("vmm"):
        if not exe.exists():
            exe.parent.mkdir(parents=True, exist_ok=True)
            tmp = exe.with_suffix(".tmp")
            for cmd in (["swiftc", "-O", src, "-o", tmp],
                        ["codesign", "-s", "-", "-f", "--entitlements", PKG / "vmm" / "entitlements.plist", tmp]):
                r = subprocess.run(cmd, capture_output=True, text=True)
                if r.returncode:
                    raise Error(f"building the microVM helper failed:\n{r.stderr}")
            tmp.rename(exe)
    return exe


def probe():
    return json.loads(subprocess.check_output([helper(), "--probe"]))


def _free_mac():
    """A hardware address that no other environment or image builder has. They are used again and again, because macOS has only 253 network
    addresses for virtual machines and reserves one for each hardware address it has seen, for an hour or longer."""
    prefix = HOME / "mac"
    if not prefix.exists():
        prefix.write_text(":".join(["06", *(f"{b:02x}" for b in os.urandom(4))]))  # 06: locally administered
    used = set()
    for p in (*HOME.glob("envs/*/vm.json"), *HOME.glob("b*/vm.json")):
        with suppress(FileNotFoundError):  # just destroyed
            used.add(json.loads(p.read_text())["mac"])
    for i in range(256):
        if (mac := f"{prefix.read_text()}:{i:02x}") not in used:
            return mac
    raise Error("too many environments: macOS has network addresses for 253")


def configure(d, *, kernel, initrd, disks, cpus, memory_mb, guest_env, shares=(), net=False, rosetta=False,
              nested=False, idle=0, discard_on_idle=False):
    """Writes vm.json. guest_env entries reach the guest's init through the kernel command line."""
    cmdline = " ".join(["console=hvc0", "quiet", "loglevel=3", "panic=1",
                        # Zeroing pages on allocation touches memory that would otherwise stay unused: 18 MB in an idle guest.
                        "init_on_alloc=0", *(f"{k}={v}" for k, v in guest_env.items())])
    with lock("mac"):
        (d / "vm.json").write_text(json.dumps({
            "kernel": str(kernel), "initrd": str(initrd), "cmdline": cmdline, "mac": _free_mac() if net else "", "machineID": probe()["machineID"],
            "cpus": cpus, "memoryMB": memory_mb, "idleSeconds": idle, "discardOnIdle": discard_on_idle, "net": net, "rosetta": rosetta, "nested": nested,
            "disks": [{"path": str(p), "readOnly": ro} for p, ro in disks],
            "shares": [{"tag": t, "path": str(p), "readOnly": ro} for t, p, ro in shares]}, indent=1))


def spawn(d):
    with open(d / "vmm.log", "ab") as log:
        return subprocess.Popen([helper(), str(d)], stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)


def run_to_completion(d, timeout):
    """Boots a throwaway builder VM and checks that its script reported success."""
    p = spawn(d)
    try:
        p.wait(timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        raise Error(f"builder VM timed out after {timeout}s; see {d}/console.log") from None
    console = (d / "console.log").read_text(errors="replace") if (d / "console.log").exists() else ""
    if "ULPOSE-OK" not in console:
        raise Error(f"builder VM failed:\n{console[-2000:]}{(d / 'vmm.log').read_text()[-500:]}")
