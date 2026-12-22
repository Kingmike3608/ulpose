"""Detects what this machine can do and picks the lightest honest way to run each target OS."""
import os
import platform
import shutil
import subprocess
import sys

from . import Error

TARGETS = ("linux", "windows", "macos")
_ARCH = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x86_64", "amd64": "x86_64"}
_OS = {"darwin": "macos", "linux": "linux", "win32": "windows"}
WINE = "Wine, not Windows: a failure is a useful hint, but a pass does not prove the program works on real Windows"


def _ok(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _sysctl(key):
    r = subprocess.run(["sysctl", "-n", key], capture_output=True, text=True)
    return r.stdout.strip()


def detect():
    machine = platform.machine().lower()
    h = {"os": _OS.get(sys.platform, sys.platform), "arch": _ARCH.get(machine, machine), "version": platform.release(),
         "cpus": os.cpu_count(), "memory_gb": None, "free_disk_gb": round(shutil.disk_usage(os.path.expanduser("~")).free / 2**30, 1)}
    if hasattr(os, "sysconf"):
        h["memory_gb"] = round(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 2**30, 1)
    if h["os"] == "macos":
        h["version"] = platform.mac_ver()[0]
        h["cpu"] = _sysctl("machdep.cpu.brand_string")
        if _sysctl("hw.optional.arm64") == "1":
            h["arch"] = "arm64"  # platform.machine() says x86_64 when Python itself runs under Rosetta
        h["hypervisor"] = _sysctl("kern.hv_support") == "1"
        h["compiler"] = _ok("xcode-select", "-p")
        h["rosetta"] = os.path.exists("/Library/Apple/usr/libexec/oah/libRosettaRuntime")
        h["rosetta_linux"] = os.path.exists("/Library/Apple/usr/libexec/oah/RosettaLinux/rosetta")
    else:
        h["container_cli"] = next((c for c in ("podman", "docker") if shutil.which(c) and _ok(c, "info")), None)
        h["kvm"] = os.access("/dev/kvm", os.R_OK | os.W_OK)
    return h


def default_arch(h, target):
    return "x86_64" if target == "windows" else h["arch"]


def _linux(h, arch):
    """(backend, execution, missing, note) for running Linux locally."""
    if h["os"] == "macos":
        missing = ("an Apple silicon Mac; Intel Macs are not supported" if h["arch"] != "arm64"
                   else "hardware virtualization" if not h.get("hypervisor")
                   else "Apple's command line tools: run `xcode-select --install`" if not h.get("compiler")
                   else "Rosetta: run `softwareupdate --install-rosetta`" if arch == "x86_64" and not h.get("rosetta_linux") else "")
        return "microvm", "virtualized", missing, "x86_64 programs translated by Rosetta on an arm64 Linux kernel" if arch == "x86_64" else ""
    missing = "" if h.get("container_cli") else "Podman or Docker, installed and running"
    if not missing and arch != h["arch"]:
        missing = f"a machine with a {arch} CPU; cross-architecture containers are not built yet"
    note = "shares the host's Linux kernel" if h["os"] == "linux" else "untested: ULPOSE has not been run on a Windows host"
    return "container", "containerized", missing, note


def routes(h, target, arch, remotes=()):
    """Every known way to run target/arch on host h, lightest first. `missing` says why a route is not usable."""
    out = []

    def add(backend, execution, missing="", note=""):
        out.append({"backend": backend, "execution": execution, "ready": not missing, "missing": missing, "note": note})

    if target == "linux":
        add(*_linux(h, arch))
    elif target == "windows":
        if arch == "x86_64":
            backend, _, missing, _ = _linux(h, arch)
            add(backend, "compatibility-layer", missing, WINE + ("; 32-bit programs do not run" if h["os"] == "macos" else ""))
        add("windows-vm", "virtualized", "a Windows VM backend (not built): Windows 11 needs a licence, 64 GB of disk and 4 GB of RAM")
    elif target == "macos":
        if h["os"] == "macos":
            translated = arch != h["arch"]
            add("native", "native", "Rosetta: run `softwareupdate --install-rosetta`" if translated and not (h["arch"] == "arm64" and h.get("rosetta")) else "",
                "sandboxed processes on this Mac, not a clean macOS installation" + ("; translated by Rosetta" if translated else ""))
            add("macos-vm", "virtualized", "a macOS VM backend (not built): needs about 40 GB of disk; Apple allows two such VMs per Mac")
        else:
            add("macos-vm", "virtualized", "Apple hardware: Apple's licence allows macOS VMs only on Apple computers")
    for r in remotes:
        if r["os"] == target and r["arch"] == arch:
            add(f"remote:{r['name']}", "remote", note=f"real machine {r['target']}" + ("; untested: ULPOSE has not been tried with a Windows remote" if target == "windows" else ""))
    if not any(r["execution"] == "remote" for r in out):
        add("remote", "remote", f"a real {target} machine: run `ulpose remote add NAME user@host --os {target} --arch {arch}`")
    return out


def select(h, target, arch, remotes=(), backend=None, real=False):
    """First usable route. `real` refuses compatibility layers, for when only the actual OS will do."""
    if target not in TARGETS:
        raise Error(f"unknown OS {target!r}; choose from {', '.join(TARGETS)}")
    known = routes(h, target, arch, remotes)
    for r in known:
        if r["ready"] and backend in (None, r["backend"]) and not (real and r["execution"] == "compatibility-layer"):
            return r
    why = "\n".join(f"  {r['backend']}: " + (f"needs {r['missing']}" if r["missing"] else f"{r['execution']}, excluded by your options") for r in known)
    raise Error(f"no usable way to run {target}/{arch} on this machine:\n{why}")
