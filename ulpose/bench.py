"""Measures environments on this machine. The numbers in docs/BENCHMARKS.md come from here."""
import json
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

from . import Error, envs, host, images
from .envs import Env, prepared

PKG = Path(__file__).parent
# A conventional virtual machine under the same hypervisor: the distribution's own kernel, systemd and OpenSSH.
FULL_VM = """
set -e
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq; apt-get install -y -qq systemd-sysv dbus openssh-server linux-image-cloud-arm64 >/dev/null
mkdir -p /root/.ssh; cp /.ulpose/etc/authorized_keys /root/.ssh/; chmod -R go= /root/.ssh
printf '[Socket]\\nListenStream=vsock::22\\nAccept=yes\\n[Install]\\nWantedBy=sockets.target\\n' > /etc/systemd/system/vsock-ssh.socket
printf '[Service]\\nExecStart=-/usr/sbin/sshd -i\\nStandardInput=socket\\nRuntimeDirectory=sshd\\nRuntimeDirectoryPreserve=yes\\n' > /etc/systemd/system/vsock-ssh@.service
systemctl enable vsock-ssh.socket
printf 'vsock\\nvmw_vsock_virtio_transport\\n' >> /etc/initramfs-tools/modules; update-initramfs -u
mkdir /out; cp -L /vmlinuz /out/kernel; cp -L /initrd.img /out/initrd
"""


def _ms(fn):
    began = time.perf_counter()
    fn()
    return (time.perf_counter() - began) * 1000


def _full_vm():
    """(function that creates one, folder with its kernel)"""
    label = prepared("cache-bench-full-vm", "debian:trixie-slim", "arm64", FULL_VM)
    boot = envs.HOME / "cache" / "full-vm"
    if not (boot / "out").exists():
        with Env.create(image=label, temp=True) as env:
            env.pull("/out", boot)

    def make():
        env = Env.create(image=label, temp=True)
        path = env.dir / "vm.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "kernel": str(boot / "out/kernel"), "initrd": str(boot / "out/initrd"),
                                    "cmdline": "root=/dev/vda rw console=hvc0 quiet", "disks": [{"path": str(env.dir / "disk.img"), "readOnly": False}]}))
        env.stop = lambda: (env._posix("systemctl poweroff"), env._wait_stopped(60))
        return env

    return make


def lifecycle(make, runs, probe="true"):
    """Median times in milliseconds, and what an idle environment costs."""
    rows = []
    for i in range(runs):
        row, began = {}, time.perf_counter()
        with make() as env:
            run = (lambda: env.run(probe)) if env.meta["os"] == "windows" else (lambda: env._posix(probe))
            row["create"] = (time.perf_counter() - began) * 1000
            run()
            row["create to first command"] = (time.perf_counter() - began) * 1000
            row["command"] = statistics.median(_ms(run) for _ in range(10))
            if i == 0:
                time.sleep(3)
                before = env.stats()
                time.sleep(5)
                after = env.stats()
                row["idle memory MB"], row["disk MB"] = after.get("memory_mb"), after.get("disk_mb")
                if "cpu_seconds" in after:
                    row["idle CPU %"] = (after["cpu_seconds"] - before["cpu_seconds"]) / 5 * 100
            if env.meta["backend"] in ("microvm", "container"):
                row["stop"] = _ms(env.stop)
                row["start to first command"] = _ms(run)
            try:
                row["suspend"] = _ms(env.suspend)
                row["resume to first command"] = _ms(run)
            except Error:
                pass  # not every backend or guest kernel can
        rows.append(row)
    values = {k: [r[k] for r in rows if r.get(k) is not None] for k in dict.fromkeys(k for r in rows for k in r)}
    return {k: round(statistics.median(v), 1) for k, v in values.items() if v}


def speed():
    """Run times in milliseconds of the same program on the bare host and in each kind of environment."""
    out = {}
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp).resolve()
        with Env.create(image="golang:1-alpine", temp=True) as env:
            env.push(PKG / "bench.go")
            r = env.run("mkdir out && " + " && ".join(f"GOOS={o} GOARCH={a} go build -o out/{o}-{a}.exe bench.go" for o, a in (
                ("darwin", "arm64"), ("linux", "arm64"), ("linux", "amd64"), ("windows", "amd64"), ("windows", "386"))))
            if r["exit_code"]:
                raise Error(r["output"])
            env.pull("out", tmp)
        out["this Mac, no environment"] = json.loads(subprocess.check_output([tmp / "out/darwin-arm64.exe"], cwd=tmp))
        for label, options, exe in (("macOS sandbox", {"os": "macos"}, "darwin-arm64"), ("Linux arm64", {"image": "alpine:3.22"}, "linux-arm64"),
                                    ("Linux x86_64 (Rosetta)", {"image": "debian:trixie-slim", "arch": "x86_64"}, "linux-amd64"),
                                    ("Windows x86_64 (Wine and Rosetta)", {"os": "windows"}, "windows-amd64"),
                                    ("Windows, 32-bit (Wine and QEMU)", {"os": "windows"}, "windows-386")):
            with Env.create(**options, profile="full", temp=True) as env:
                env.push(tmp / "out" / f"{exe}.exe")
                r = env.run(f"{'' if env.meta['os'] == 'windows' else './'}{exe}.exe")
                if r["exit_code"]:
                    raise Error(f"{label}: {r['output']}")
                out[label] = {**json.loads(r["output"].strip().splitlines()[-1]), "peak MB": r.get("peak_mb"), "peak MB on this Mac": env.stats().get("peak_memory_mb")}
    return out


def container_in_vm(runs):
    """The container backend, measured by running ULPOSE with Podman inside a Linux environment: on a Mac, containers need a VM anyway."""
    label = prepared("cache-bench-podman", "debian:trixie-slim", "arm64", "export DEBIAN_FRONTEND=noninteractive; apt-get update -qq && apt-get install -y -qq "
                     "--no-install-recommends podman catatonit python3 openssh-client netavark aardvark-dns iptables nftables passt ca-certificates >/dev/null")
    with Env.create(image=label, temp=True) as env:
        env.push(PKG, "/work/ulpose")
        r = env.run(f"python3 -m ulpose bench --json --runs {runs}")
        if r["exit_code"]:
            raise Error(f"container benchmark failed:\n{r['output'][-3000:]}")
        return {f"{k} (inside a Linux environment)": v for k, v in json.loads(r["output"][r["output"].index("{"):])["lifecycle"].items()}


def main(a):
    h = host.detect()
    report = {"host": h, "time": time.strftime("%Y-%m-%d"), "runs": a.runs, "lifecycle": {}}
    small = {"image": "alpine:3.22", "profile": "minimal", "temp": True}
    if h["os"] == "macos":
        kinds = {"Linux arm64, Alpine, minimal": lambda: Env.create(**small), "Linux arm64, Debian, standard": lambda: Env.create(temp=True),
                 "Linux x86_64 (Rosetta), Debian": lambda: Env.create(arch="x86_64", temp=True), "Windows x86_64 (Wine)": lambda: Env.create(os="windows", temp=True),
                 "macOS sandbox": lambda: Env.create(os="macos", temp=True), "Conventional Debian VM, for comparison": _full_vm()}
    else:
        kinds = {"Container, Alpine": lambda: Env.create(**small)}
    for label, make in kinds.items():
        make().destroy()  # so that no run pays for downloading or converting an image
        report["lifecycle"][label] = lifecycle(make, a.runs, "rem" if "Windows" in label else "true")
    if h["os"] == "macos":
        report["lifecycle"].update(container_in_vm(a.runs))
        report["speed"] = speed()
        report["images MB"] = {n: round(images.path(n).stat().st_blocks * 512 / 2**20) for n in images.available() if images.path(n).exists()}
    print(json.dumps(report, indent=1) if a.json else markdown(report))


def markdown(report):
    def table(rows, first):
        columns = list(dict.fromkeys(k for r in rows.values() for k in r))
        return [f"| {first} | " + " | ".join(columns) + " |", "|---|" + "---:|" * len(columns),
                *(f"| {name} | " + " | ".join("-" if r.get(c) is None else f"{round(r[c]) if r[c] >= 10 else r[c]:g}" for c in columns) + " |" for name, r in rows.items())]

    h = report["host"]
    lines = [f"{report['time']}, {h.get('cpu') or h['arch']}, {h['memory_gb']:g} GB, {h['os']} {h['version']}. Times are medians of {report['runs']} runs, in milliseconds.", "",
             *table(report["lifecycle"], "Environment")]
    if "speed" in report:
        lines += ["", *table(report["speed"], "Program speed (ms, lower is better)")]
    return "\n".join(lines)
