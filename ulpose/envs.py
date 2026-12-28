"""Environment lifecycle. A backend only starts, stops and runs a shell script; everything else is built on that."""
import ctypes
import errno
import fnmatch
import hashlib
import io
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path, PurePosixPath

from . import Error, host, images, vm
from .vm import HOME, lock

q = shlex.quote
HOME.mkdir(mode=0o700, parents=True, exist_ok=True)  # control sockets and keys live here

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,24}")  # short: socket paths may not exceed 104 bytes on macOS
IMAGE = re.compile(r"[a-z0-9][a-z0-9.-]{0,79}")
PROFILES = {  # memory cap in MB, CPUs
    "minimal": (256, 1),
    "standard": (2048, 2),
    "full": (4096, 4),
}
DEFAULT_IMAGE = {"linux": "debian:trixie-slim", "windows": "wine"}
GUI_PACKAGES = "xvfb xdotool scrot"
TEMPLATES = {  # images made by running a setup script on top of another image
    # Wine reloads %ds and %es (8e d8 8e c0) whenever it leaves a signal handler. 64-bit code ignores both, but Rosetta
    # aborts on the load, which would kill every program that catches an access violation or pauses a thread, as garbage
    # collectors do. A no-op of the same length replaces it. Rosetta cannot run 32-bit code at all. So 32-bit programs get
    # Wine's 32-bit build, whose processes run in QEMU, and the files that run them inside 64-bit processes go.
    # QEMU before 11.2 gives every crash the number -1 (bugs.launchpad.net/bugs/1913913), which Wine takes for an illegal
    # instruction. The second patch gets the number from the error code: 14, a page fault, if bit 2 is set, otherwise 13.
    # It also takes every arithmetic error for a division by zero, the only one that QEMU raises.
    # shortcut: illegal instructions show as access violations, drop the patch when Alpine has QEMU 11.2
    "wine": {"base": "debian:trixie-slim", "arch": "x86_64", "setup": rf"""
set -e
export DEBIAN_FRONTEND=noninteractive WINELOADER=/usr/lib/wine/wine64; wine32=
if [ -e /run/rosetta ]; then dpkg --add-architecture i386; wine32=wine32:i386; fi
apt-get update -qq; apt-get install -y -qq --no-install-recommends wine wine64 $wine32 xauth fonts-liberation ca-certificates binutils {GUI_PACKAGES} >/dev/null
cd /usr/lib/x86_64-linux-gnu/wine
if [ -e /run/rosetta ]; then
  rm -rf i386-windows
  LC_ALL=C sed -i 's/\x8e\xd8\x8e\xc0/\x0f\x1f\x40\x00/g' x86_64-unix/ntdll.so
  perl -0777 -pi -e 's/\x8b([\x40-\x47])\x44\x83\xf8\x13\x77.(\x8b.{{6}}\x01.\xff.)\x8d\x76\x00/\x8b$1\x48\xc1\xe8\x02\x83\xe0\x01\x04\x0d$2/s;
    s/\x8b[\x40-\x47]\x44(?=\x83\xf8\x10)/\x6a\x00\x58/' ../../i386-linux-gnu/wine/i386-unix/ntdll.so
fi
find /usr/lib/*/wine -path '*-windows/*' -name '*.*' ! -name '*.tlb' ! -name '*.msstyles' -exec strip --strip-debug {{}} + 2>/dev/null || true
apt-get purge -y -qq --autoremove binutils >/dev/null; rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*.deb
wineboot -i; wineserver -w
# Drivers for hardware that no environment has, and services that programs can still start: together 80 MB.
rm -f x86_64-*/wine{{bus,usb,bth}}.* /root/.wine/drive_c/windows/system32/drivers/wine{{bus,usb,bth}}.sys
for s in PlugPlay Eventlog; do $WINELOADER reg add 'HKLM\System\CurrentControlSet\Services\'$s /v Start /t REG_DWORD /d 3 /f; done
$WINELOADER reg add 'HKCU\Software\Wine\WineDbg' /v ShowCrashDialog /t REG_DWORD /d 0 /f  # a crash must not wait for a click
$WINELOADER reg add 'HKCU\Software\Wine\Drivers' /v Graphics /d x11,null /f  # without a display, windows are invisible instead of an error
$WINELOADER cmd /c ver 2>&1 | tee /tmp/ver; wineserver -k || true
grep -q Windows /tmp/ver; ! grep 'rosetta error' /tmp/ver"""},
    # Builds the image that a project's Dockerfile describes. In a container it creates a user namespace, with these IDs.
    "buildah": {"base": "alpine:3.22", "arch": None, "setup": "apk add -q --no-cache buildah netavark && echo root:1:65535 | tee /etc/subuid > /etc/subgid"},
}
# Writes the files of the image r, which Buildah has just built, after a check that its user can run commands in it.
EXPORT = """mkdir -p /one && printf 'FROM r\\nRUN ["/bin/sh", "-c", "true"]\\n' > /one/Dockerfile
%s --pull=never -q -o %s /one"""
WINE_ENV = {"WINEDEBUG": "-all", "WINELOADER": "/usr/lib/wine/wine64", "WINEPREFIX": "/root/.wine", "XDG_RUNTIME_DIR": "/run", "LC_ALL": "C.UTF-8"}
WINE_EXPORT = "export " + " ".join(f"{k}={v}" for k, v in WINE_ENV.items())
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".tox", ".mypy_cache", ".pytest_cache", "target", ".build"}
SECRETS = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ecdsa*", "id_ed25519*", ".npmrc", ".pypirc", ".netrc", "*credentials*.json")
NOT_SECRET = ("*.example", "*.sample", "*.template", "*.pub")
PULL_LIMIT = 4 << 30  # a hostile guest could otherwise stream until the host disk is full


def audit(op, env, **detail):
    with open(HOME / "audit.jsonl", "a", opener=lambda p, f: os.open(p, f, 0o600)) as f:
        f.write(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "pid": os.getpid(), "op": op, "env": env, **detail}) + "\n")


def remotes():
    path = HOME / "remotes.json"
    return json.loads(path.read_text()) if path.exists() else []


def set_remote(name, target=None, target_os=None, arch=None):
    """Adds or replaces a remote machine; without a target, forgets it."""
    if not NAME.fullmatch(name) or (target or "").startswith("-"):
        raise Error("remote names use a-z, 0-9 and dashes, and the target must be user@host")
    rest = [r for r in remotes() if r["name"] != name]
    new = [{"name": name, "target": target, "os": target_os, "arch": arch}] if target else []
    (HOME / "remotes.json").write_text(json.dumps(rest + new, indent=1))


class Env:
    """One environment. Use Env.create() or Env.get(); as a context manager a temporary one destroys itself."""
    tar = "tar"
    scratch = "/tmp"
    claim = None

    def __init__(self, meta):
        self.meta, self.name, self.dir = meta, meta["name"], HOME / "envs" / meta["name"]

    # ---- finding and creating -------------------------------------------------------------------------------

    @staticmethod
    def create(os="linux", arch=None, image=None, profile="standard", net=True, name=None, mount=None, temp=False,
               idle=900, backend=None, real=False, disk_gb=None, nested=False, build=None):
        """`build` prepares the environment for making the image of this name, see built()."""
        collect_garbage()
        h = host.detect()
        arch = arch or host.default_arch(h, os)
        route = host.select(h, os, arch, remotes(), backend, real)
        if profile not in PROFILES:
            raise Error(f"unknown profile {profile!r}; choose from {', '.join(PROFILES)}")
        name = name or f"{os}-{secrets.token_hex(3)}"
        if not NAME.fullmatch(name):
            raise Error("environment names use a-z, 0-9 and dashes, at most 25 characters")
        env = BACKENDS[route["backend"].split(":")[0]]({
            "name": name, "os": os, "arch": arch, "image": image or DEFAULT_IMAGE.get(os), "profile": profile, "net": net,
            "temp": temp, "idle": idle, "backend": route["backend"], "execution": route["execution"], "note": route["note"],
            "workdir": "/work", "created": time.time(), **({"build": build} if build else {})})
        try:
            env.dir.mkdir(parents=True)
        except FileExistsError:
            raise Error(f"environment {name} already exists") from None
        try:
            if temp:
                with suppress(ImportError, OSError):  # Windows and some network drives have no such locks
                    env._claim()
                    env.meta["claimed"] = True  # see collect_garbage
            env._create(h, mount=mount, disk_gb=disk_gb, nested=nested)
            env._save()
        except BaseException:
            shutil.rmtree(env.dir, ignore_errors=True)
            env._release()
            raise
        audit("create", name, **{k: env.meta[k] for k in ("os", "arch", "image", "backend", "net")}, mount=mount)
        return env

    @staticmethod
    def get(name):
        path = HOME / "envs" / name / "env.json"
        if not NAME.fullmatch(name) or not path.exists():
            raise Error(f"no environment named {name!r}; `ulpose list` shows the existing ones")
        meta = json.loads(path.read_text())
        return BACKENDS[meta["backend"].split(":")[0]](meta)

    @staticmethod
    def list():
        """All environments. Others may be creating and destroying some at this moment, so one can vanish at any point."""
        found = []
        for p in sorted((HOME / "envs").glob("*/env.json")):
            try:
                found.append(Env.get(p.parent.name))
            except (Error, FileNotFoundError):
                pass
        return found

    @staticmethod
    def overview():
        """What each environment is, its state ("missing" if its remote or container is gone) and what it costs."""
        rows = []
        for env in Env.list():
            try:
                rows.append({**env.meta, "state": env.state(), **env.stats()})
            except FileNotFoundError:
                pass
        return rows

    def _save(self):
        tmp = self.dir / "env.json.tmp"
        tmp.write_text(json.dumps(self.meta, indent=1))
        tmp.replace(self.dir / "env.json")  # atomic, because other processes list environments at any time

    def _claim(self, alone=False):
        """Locks the folder until this process ends, however that happens. Locking it alone fails while another owner lives."""
        import fcntl  # POSIX only, see vm.lock

        self.claim = os.open(self.dir, os.O_RDONLY)
        try:
            fcntl.flock(self.claim, (fcntl.LOCK_EX if alone else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except OSError:
            self._release()
            raise

    def _release(self):
        if self.claim is not None:
            os.close(self.claim)
            self.claim = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.meta["temp"]:
            self.destroy()

    # ---- provided by each backend ---------------------------------------------------------------------------

    def _create(self, h, mount, disk_gb, nested):
        raise NotImplementedError

    def argv(self, script, tty=False):
        """Host command line that runs a shell script inside the environment."""
        raise NotImplementedError

    def state(self):
        return "running"

    def start(self):
        pass

    def stop(self):
        pass

    def suspend(self):
        raise Error(f"{self.meta['backend']} environments cannot be suspended; use stop")

    def snapshot(self, image):
        raise Error(f"{self.meta['backend']} environments cannot be saved as images")

    def forward(self, port, local=None):
        raise Error(f"port forwarding is not available for {self.meta['backend']} environments")

    def stats(self):
        return {}

    def logs(self):
        return ""

    def _destroy(self):
        pass

    def _kill(self, run_id):
        """Kills what a run started inside the environment, after a timeout."""

    def _measure(self, run_id):
        return {}

    def _prologue(self, run_id):
        return ""

    def _command_argv(self, script, tty=False):
        """Like argv, for a script with a command of the caller. Everything else runs as root, that as the user the image asks for."""
        return self.argv(script, tty)

    def _as_user(self):
        """What to write before a program so that it runs as that user, where _command_argv does not see to it."""
        return ""

    def _adopt(self, info):
        """Takes over what a saved image says about its commands. Only one made from a Dockerfile names a user and a directory."""
        self.meta["image_env"] = info["env"]
        if "user" in info:
            self.meta.update(user=info["user"], workdir=info["workdir"])

    def _exports(self):
        return [f"export {k}={q(v)}" for k, _, v in (e.partition("=") for e in self.meta.get("image_env", ()))]

    # ---- running commands -----------------------------------------------------------------------------------

    def _script(self, command, cwd, env, run_id, log=None):
        """The shell script that runs one command. It outlives the command, so a crash is reported as 128 + signal.
        With a log file, the command stays behind in the background and its process ID is printed."""
        lines = []
        if self.meta["os"] == "windows":
            # One Wine session serves all commands: starting it takes a second, and it would hold on to the output of
            # the command that started it. It has to begin after the display, or its windows never appear there.
            lines.append(f"""{WINE_EXPORT}
[ -e /run/wine ] || {{ {self._prologue('wine')}
wineserver -p; $WINELOADER cmd /c rem; touch /run/wine; }} >/dev/null 2>&1 </dev/null""")
            # A batch file, because Wine escapes quotes inside arguments in a way that cmd does not understand.
            # It also saves the full exit code: Linux keeps only the low 8 bits, which would turn a failure like 0x100 into 0.
            batch, saved = f"{self.scratch}/{run_id}.bat", f"{self.scratch}/{run_id}.rc"
            tail = ["set U_RC=%ERRORLEVEL%", f">Z:{saved} echo %U_RC%".replace("/", "\\"), "exit /b %U_RC%", ""]
            try:
                text = "\r\n".join(["@echo off", *command.splitlines(), *tail]).encode("cp437")  # how cmd reads batch files
            except UnicodeEncodeError as e:
                raise Error(f"cmd cannot represent {e.object[e.start]!r} in a command; put such text in a file instead") from None
            octal = "".join(chr(b) if 32 <= b < 127 and chr(b) not in "\\%'" else f"\\{b:03o}" for b in text)
            lines.append(f"printf '{octal}' > {batch}")
            # Every x86_64 process costs 25 ms under Rosetta, hence no "wine" script, no second shell and native tools where they exist.
            command = f"""$WINELOADER cmd /c {q('Z:' + batch.replace('/', chr(92)))}; r=$?; PATH=/.ulpose/bb:$PATH rm -f {batch}
c=0; [ ! -e {saved} ] || read -r c < {saved}; [ $r = 0 ] && [ "${{c#0}}" = "$c" ] && r=1; exit $r"""
        run = f"({command})" if self.meta["os"] == "windows" and not log else f"{self._as_user()}$S -c {q(command)}"
        lines += [self._prologue(run_id), *(f"export {k}={q(v)}" for k, v in (env or {}).items()),
                  f"cd {q(cwd or self.meta['workdir'])} || exit 1",
                  "S=sh; command -v bash >/dev/null 2>&1 && S=bash",
                  f"nohup {run} > {q(log)} 2>&1 < /dev/null & echo $!" if log else f"{run}; exit $?"]
        return "\n".join(x for x in lines if x)

    def _launch(self, command, cwd, env, run_id, tty=False, log=None):
        """argv for one command. Long scripts, and any with caller-supplied variables, travel over stdin instead:
        SSH servers cap the command length, and process arguments are visible to other users of the host."""
        if env and any(not re.fullmatch(r"[A-Za-z_]\w*", k) for k in env):
            raise Error("invalid environment variable name")
        script = self._script(command, cwd, env, run_id, log)
        if not env and len(script) < 8000:
            return self._command_argv(script, tty)
        path = f"{self.scratch}/.ulpose-{run_id}"
        up = subprocess.run(self._command_argv(f"umask 077; cat > {q(path)}"), input=f'rm -f "$0"\n{script}\n'.encode(), capture_output=True)
        if up.returncode:
            raise Error(f"cannot reach {self.name}: {up.stderr.decode(errors='replace').strip()}")
        return self._command_argv(f"exec sh {q(path)}", tty)

    def call(self, command, cwd=None, env=None, tty=False):
        """Runs a command attached to this terminal and returns its exit code."""
        self.start()
        audit("exec", self.name, command=command)
        return subprocess.call(self._launch(command, cwd, env, secrets.token_hex(4), tty))

    def run(self, command, cwd=None, env=None, timeout=600, limit=64_000):
        """Runs a command to completion and reports what happened, including how it was executed."""
        self.start()
        audit("exec", self.name, command=command, variables=sorted(env or ()))
        run_id = secrets.token_hex(4)
        argv = self._launch(command, cwd, env, run_id)
        began = time.monotonic()
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        out = _Capture(p.stdout, limit)
        timed_out = False
        try:
            p.wait(timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            if p.poll() is None:  # timed out, or the caller was interrupted
                self._kill(run_id)
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass  # already gone; macOS answers EPERM for a group whose processes have all exited
                p.wait()
        seconds = time.monotonic() - began
        code = p.returncode
        if code and not timed_out and (self.meta["backend"] == "container" or code == 255 and self.meta["backend"] == "microvm"):
            if self.state() != "running":
                raise Error(f"{self.name} stopped while the command was running\n{self.logs()[-2000:]}")
            if self.meta["backend"] == "microvm":
                # ssh also answers 255 when the shell around the command was killed, and then its children are still running.
                self._kill(run_id)
        if code < 0:
            code = 128 - code  # killed locally (native backend): report it the way a shell would
        try:
            sig = signal.Signals(code - 128).name if code > 128 and not timed_out else None
        except ValueError:
            sig = None
        return {"env": self.name, "os": self.meta["os"], "arch": self.meta["arch"], "execution": self.meta["execution"], "note": self.meta["note"],
                "exit_code": None if timed_out else code, "signal": sig, "timed_out": timed_out, "seconds": round(seconds, 3),
                **self._measure(run_id), "output": out.text(), "output_bytes": out.total}

    def spawn(self, command, cwd=None, env=None):
        """Starts a long-running command in the background; returns its process ID and log path inside the environment."""
        self.start()
        run_id = secrets.token_hex(4)
        audit("spawn", self.name, command=command, variables=sorted(env or ()))
        log = f"{self.scratch}/{run_id}.log"
        r = subprocess.run(self._launch(command, cwd, env, run_id, log=log), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        if r.returncode or not r.stdout.strip().isdigit():
            raise Error(f"could not start the command in {self.name}: {(r.stderr or r.stdout).strip()}")
        return {"pid": int(r.stdout), "log": log}

    # ---- files ----------------------------------------------------------------------------------------------

    def push(self, src, dst=None, include_secrets=False, keep=False):
        """Copies a file or project in, replacing what an earlier push of the same project left behind. With `keep`, existing files stay as they are."""
        src = Path(src).resolve()
        if not src.exists():
            raise Error(f"{src} does not exist")
        self.start()
        dst = dst or self.meta["workdir"]
        files, skipped = (project_files(src, include_secrets) if src.is_dir() else ([src.name], []))
        if keep:  # asks which files exist, because not every tar can skip them
            ask = f'cd {q(dst)} && while IFS= read -r f; do [ ! -e "$f" ] && [ ! -L "$f" ] || printf "%s\\n" "$f"; done'
            there = subprocess.run(self.argv(ask), input="".join(f"{f}\n" for f in files).encode(), capture_output=True).stdout
            files = sorted(set(files) - set(there.decode(errors="replace").split("\n")))
        base = src if src.is_dir() else src.parent
        # The manifest lets the next push delete files that have since been removed from the project.
        manifest = "".join(f"{f}\n" for f in files).encode()
        script = f"""mkdir -p {q(dst)} && cd {q(dst)} || exit 1
rm -f .ulpose-old; [ -f .ulpose-files ] && mv .ulpose-files .ulpose-old
{self.tar} -xf - || exit 1
if [ -f .ulpose-old ]; then sort .ulpose-old .ulpose-files .ulpose-files | uniq -u | while IFS= read -r f; do rm -f -- "$f"; done; rm -f .ulpose-old; fi"""
        p = subprocess.Popen(self.argv(script), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        errors, size = _Capture(p.stderr, 4000), 0
        try:
            with tarfile.open(fileobj=p.stdin, mode="w|") as t:
                for f in files:
                    info = t.gettarinfo(base / f, f)
                    if info is None or not (info.isreg() or info.issym() or info.isdir() or info.islnk()):
                        continue  # sockets and devices
                    info.uid = info.gid = 0
                    info.uname = info.gname = "root"
                    if info.islnk():
                        info.type, info.linkname, info.size = tarfile.REGTYPE, "", (base / f).stat().st_size
                    if info.isreg():
                        size += info.size
                        with open(base / f, "rb") as fh:
                            t.addfile(info, fh)
                    else:
                        t.addfile(info)
                if src.is_dir():
                    info = tarfile.TarInfo(".ulpose-files")
                    info.size = len(manifest)
                    t.addfile(info, io.BytesIO(manifest))
            p.stdin.close()
        except BrokenPipeError:
            pass
        if p.wait():
            raise Error(f"copying to {self.name} failed: {errors.text().strip()}")
        audit("push", self.name, src=str(src), dst=dst, files=len(files), skipped=skipped)
        return {"files": len(files), "bytes": size, "to": dst, "skipped_as_secrets": skipped}

    def pull(self, src, dst):
        """Copies a file or directory out. The archive comes from the guest, so it is treated as hostile."""
        self.start()
        src = PurePosixPath(self.meta["workdir"]) / src
        if src.name in ("", ".."):
            raise Error("name the file or directory to copy")
        dst = Path(dst).resolve()
        dst.mkdir(parents=True, exist_ok=True)
        root = os.path.realpath(dst / src.name)
        p = subprocess.Popen(self.argv(f"cd {q(str(src.parent))} && {self.tar} -cf - {q('./' + src.name)}"),
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        errors, total, count = _Capture(p.stderr, 4000), 0, 0

        def guard(member, path):
            nonlocal total, count
            total, count = total + member.size, count + 1
            if total > PULL_LIMIT:
                raise Error(f"refusing to copy more than {PULL_LIMIT >> 30} GB out of {self.name}")
            member = tarfile.data_filter(member, path)  # rejects absolute paths, .. and device files
            ends = [member.name]
            if member.issym():
                ends.append(os.path.join(os.path.dirname(member.name), member.linkname))
            elif member.islnk():
                ends.append(member.linkname)
            # Only what was asked for: other files in dst, such as .git/hooks/pre-commit, may later run on the host.
            if any(os.path.commonpath([root, os.path.realpath(dst / end)]) != root for end in ends):
                raise Error(f"refusing {member.name!r} from {self.name}: it is or leads outside {src.name}")
            return member

        try:
            with tarfile.open(fileobj=p.stdout, mode="r|") as t:
                t.extractall(dst, filter=guard)
            p.stdout.read(1 << 16)  # padding after the last file
            failed = p.wait(10) > 1 or not count  # tar exits with 1 when a file merely changed while it was read
        except tarfile.FilterError as e:
            raise Error(f"unsafe file in the archive from {self.name}: {e}") from None
        except (tarfile.ReadError, subprocess.TimeoutExpired):
            failed = True
        except OSError as e:
            raise Error(f"cannot write {src.name} into {dst}: {e.strerror}") from None
        finally:
            p.kill()
            p.wait()
            p.stdout.close()
        if failed:
            raise Error(f"cannot copy {src} from {self.name}: {errors.text().strip()}")
        audit("pull", self.name, src=str(src), dst=str(dst), bytes=total)
        return {"bytes": total, "to": str(dst / src.name)}

    # ---- graphics -------------------------------------------------------------------------------------------

    def _posix(self, script, timeout=300):
        """Runs a setup script in the guest's own shell, even when the target OS is Windows under Wine."""
        self.start()
        try:
            return subprocess.run(self.argv(script), stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise Error(f"{self.name} does not respond") from None

    def display(self, size="1280x800"):
        """Starts a virtual display if there is none yet; programs started afterwards draw on it. Ends running Windows programs."""
        if self.meta["backend"] not in ("microvm", "container"):
            raise Error("virtual displays exist only for microVM and container environments")
        if not re.fullmatch(r"\d{3,4}x\d{3,4}", size):
            raise Error("display size must look like 1280x800")
        r = self._posix(f"""[ -S /tmp/.X11-unix/X0 ] && exit 0
{self._prologue('gui')}
if ! command -v Xvfb >/dev/null || ! command -v scrot >/dev/null || ! command -v xdotool >/dev/null; then
  if command -v apt-get >/dev/null; then export DEBIAN_FRONTEND=noninteractive; apt-get update -qq && apt-get install -y -qq --no-install-recommends {GUI_PACKAGES} fonts-liberation
  elif command -v apk >/dev/null; then apk add -q {GUI_PACKAGES} font-liberation
  else echo "install Xvfb, xdotool and scrot in this image first"; exit 1; fi || exit 1
fi >&2
nohup Xvfb :0 -screen 0 {size}x24 -nolisten tcp >/tmp/xvfb.log 2>&1 </dev/null &
i=0; while [ ! -S /tmp/.X11-unix/X0 ]; do i=$((i+1)); [ $i -gt 100 ] && cat /tmp/xvfb.log >&2 && exit 1; sleep 0.05; done
[ ! -e /run/wine ] || {{ {WINE_EXPORT}; wineserver -k; rm /run/wine; }}""")
        if r.returncode:
            raise Error(f"cannot start a display in {self.name}: {(r.stderr + r.stdout).decode(errors='replace')[-1500:]}")

    def screenshot(self):
        """PNG bytes of the virtual display."""
        self.display()
        r = self._posix("export DISPLAY=:0; f=$(mktemp -d)/s.png; scrot $f && cat $f; rm -f $f", 30)
        if not r.stdout.startswith(b"\x89PNG"):
            raise Error(f"screenshot failed: {r.stderr.decode(errors='replace')[-500:]}")
        audit("screenshot", self.name)
        return r.stdout

    def input(self, *actions):
        """Sends input through xdotool, e.g. input("mousemove", "100", "200", "click", "1") or input("type", "hello").
        Returns what xdotool prints, so it can also look: input("search", "--onlyvisible", "--name", ".", "getwindowname", "%@")."""
        self.display()
        r = self._posix("DISPLAY=:0 xdotool " + shlex.join(actions), 60)
        audit("input", self.name, action=actions[0] if actions else "")
        if r.returncode:
            raise Error(f"input failed: {r.stderr.decode(errors='replace')[-500:]}")
        return r.stdout.decode(errors="replace")

    # ---- the end --------------------------------------------------------------------------------------------

    def destroy(self):
        try:
            self._destroy()
            if self.dir.exists():
                shutil.rmtree(self.dir)
        finally:
            self._release()
        audit("destroy", self.name)


class _Capture:
    """Drains a pipe in the background, keeping only its beginning and end so guest output cannot exhaust host memory."""

    def __init__(self, stream, limit):
        self.head, self.tail, self.total = b"", b"", 0
        self.head_max, self.tail_max = limit // 4, limit - limit // 4
        self.thread = threading.Thread(target=self._drain, args=(stream,), daemon=True)
        self.thread.start()

    def _drain(self, stream):
        with stream:
            while chunk := stream.read1(65536):
                self.total += len(chunk)
                room = self.head_max - len(self.head)
                self.head += chunk[:max(room, 0)]
                self.tail = (self.tail + chunk[max(room, 0):])[-self.tail_max:]

    def text(self):
        self.thread.join(5)  # a background process may keep the pipe open; do not wait for it
        lost = self.total - len(self.head) - len(self.tail)
        gap = f"\n[... {lost} bytes omitted ...]\n".encode() if lost else b""
        return (self.head + gap + self.tail).decode(errors="replace")


def project_files(root, include_secrets=False):
    """(files to copy, files held back as likely secrets), relative to root. Follows .gitignore where there is one."""
    files = []
    if shutil.which("git"):
        listed = subprocess.run(["git", "-C", root, "ls-files", "-z", "-co", "--exclude-standard"], capture_output=True)
        files = sorted({f for f in listed.stdout.decode(errors="surrogateescape").split("\0") if f}) if listed.returncode == 0 else []
    if not files:  # not a repository, or a build output directory that the repository ignores
        for d, dirs, names in os.walk(root):
            links = [x for x in dirs if os.path.islink(os.path.join(d, x))]
            dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS and x not in links)
            files += [os.path.relpath(os.path.join(d, n), root) for n in sorted(names) + links]
    files = [f for f in files if os.path.lexists(root / f) and "\n" not in f and not f.startswith(".ulpose-")]
    held = [] if include_secrets else [f for f in files if _secret(os.path.basename(f))]
    return [f for f in files if f not in set(held)], held


def _secret(name):
    return any(fnmatch.fnmatch(name, p) for p in SECRETS) and not any(fnmatch.fnmatch(name, p) for p in NOT_SECRET)


def collect_garbage():
    """Removes temporary environments whose owner died before destroying them. Those on a real machine stay: it may be out of reach,
    and the process numbers kept there may belong to other programs since it was restarted."""
    for env in Env.list():
        if env.meta["temp"] and not getattr(env, "target", None):
            with suppress(Error, OSError, ImportError):  # its owner lives, someone else is removing it, or that is not possible right now
                if env.meta.get("claimed"):
                    env._claim(alone=True)
                elif time.time() - env.meta["created"] < 300 or env.state() not in ("stopped", "missing"):
                    continue  # an older version made it, or a system without such locks: its owner may live as long as it runs
                env.destroy()


def strict(command, target):
    """The command, made to fail if any part of it does. Shells report only the last part, so `pytest | tail` would count as a pass."""
    if target != "windows":
        # shortcut: an old dash still misses failures inside a pipe, handle that once an image turns up that has no bash either
        return f"set -e; (set -o pipefail) 2>/dev/null && set -o pipefail\n{command}"
    if re.search(r"[|&\n]", re.sub(r'"[^"\n]*"|\^.|&&|\|\||[<>]&\d', "", command.strip())):  # cmd has no such mode
        raise Error("cmd reports only the last part of a command, so a failure could go unnoticed: join the parts with &&, without | or &")
    return command


def prepared(label, base, arch, setup, project=None, profile="full"):
    """Name of an image with `setup` already applied to `base`: built once, then reused as a dependency cache."""
    if images.path(label).with_suffix(".json").exists():
        return label
    with lock(f"image-{label}"):
        if images.path(label).with_suffix(".json").exists():
            return label
        with Env.create(os="linux", arch=arch, image=base, profile=profile, temp=True) as env:
            if project:
                env.push(project)
            _checked(env.run(strict(setup, "linux"), timeout=1800), "setup")
            env.snapshot(label, setup=setup.strip())
    return label


def _checked(r, what):
    """The output of a setup command, or an error that shows the end of it."""
    if r["exit_code"] != 0:
        raise Error(f"{what} failed ({'timed out' if r['timed_out'] else 'exit ' + str(r['exit_code'])}):\n{r['output'][-4000:]}")
    return r["output"]


def built(root, dockerfile, arch):
    """Name of the image that a project's Dockerfile describes. Buildah makes it inside an environment, from the same files that a test gets.
    The newest image is kept, and the layers it consists of, so nothing runs again until a file changes, and then only the steps it affects."""
    files, held = project_files(root)
    name = str(PurePosixPath(dockerfile))
    if name not in files:
        raise Error(f"{dockerfile} is not one of the project's files: it is missing, ignored by Git, a likely secret or outside the project")
    # HOME is part of the name because a container engine keeps the images of all its users together.
    label = "cache-" + hashlib.sha256(json.dumps([str(HOME), str(root), name, arch, TEMPLATES["buildah"]]).encode()).hexdigest()[:16]
    key = _fingerprint(root, files)

    def ready():
        return images.saved(label) and images.info(label)["key"] == key

    if ready():
        return label
    with lock(f"image-{label}"):
        if ready():
            return label
        layers = f"{label}-layers"
        with Env.create(arch=arch, image=layers if images.saved(layers) else "buildah", profile="full", temp=True, build=label) as env:
            env.push(root, "/ctx")
            build = f"buildah build --format docker --network host --layers {env.buildah_options}"
            # An unchanged Dockerfile needs only images that are there already. If it has several stages, Buildah would still ask
            # the registry for newer ones each time, and Docker Hub limits how often an address may do that in an hour.
            r = env.run(strict(f"""rm .ulpose-files
f={q('./' + name)}; last=/var/lib/containers/Dockerfile
cmp -s "$f" $last && ! grep -q -- --platform "$f" && pull=--pull=never
{build} $pull -t r -f "$f" . 2>&1 | tee /log
cp "$f" $last""", "linux"), "/ctx", timeout=1800)
            if r["exit_code"] == 0:
                about = env.run("buildah inspect --type image --format '{{.FromImageID}} {{json .Docker.Config}}' r", limit=1 << 20)
                image_id, config = _checked(about, "inspecting the image").split(maxsplit=1)
                config = json.loads(config)
                workdir = config.get("WorkingDir")
                meta = {"ref": dockerfile, "arch": arch, "id": image_id, "key": key, "parent": None, "user": config.get("User") or "",
                        "workdir": "/work" if workdir in (None, "", "/", "/go") else workdir,  # Go refuses projects in /go, where its image starts
                        "env": [e for e in config.get("Env") or [] if re.match(r"[A-Za-z_][A-Za-z0-9_]*=", e)]}
                if images.saved(label) and images.info(label)["id"] == image_id:
                    images.describe(label, {**images.info(label), "key": key})  # what changed is not in the image
                    return label
                env._publish(build, label, meta)
                env._posix("""for i in $(buildah images -aq --no-trunc --filter dangling=true); do i=${i#*:}
grep -q "^--> $(echo $i | cut -c1-12)" /log || echo $i; done | xargs -r buildah rmi -f""")  # layers that this build no longer uses
            env._keep_layers(layers)  # after a failed step too, so that the next attempt starts from there
        if held and r["exit_code"]:
            r["output"] += f"\nnot copied, may contain secrets: {', '.join(held)}"
        _checked(r, f"building {dockerfile}")
    return label


def _fingerprint(root, files):
    """Checksum of these files and their names and permissions. Links count as such, because they may lead outside the project."""
    h = hashlib.sha256()
    for f in files:
        mode = (root / f).lstat().st_mode
        content = os.readlink(root / f) if stat.S_ISLNK(mode) else ""
        if stat.S_ISREG(mode):
            with open(root / f, "rb") as fh:
                content = hashlib.file_digest(fh, "sha256").hexdigest()
        h.update(json.dumps([f, mode, content]).encode())
    return h.hexdigest()


def resolve_image(ref, arch):
    """Turns a template name into its prepared image; leaves other references alone."""
    t = TEMPLATES.get(ref)
    if not t:
        return ref
    if t["arch"] and t["arch"] != arch:
        raise Error(f"image {ref} exists only for {t['arch']}")
    key = hashlib.sha256(json.dumps(t).encode()).hexdigest()[:8]
    return prepared(f"{ref}-{arch.replace('_', '-')}-{key}", t["base"], arch, t["setup"])


# ---- microVM on Apple's Virtualization framework ------------------------------------------------------------


class MicroVM(Env):
    tar = "/.ulpose/bin/tar"
    scratch = "/run"  # tmpfs, so scripts holding secrets never reach the disk image

    def _create(self, h, mount, disk_gb, nested):
        m = self.meta
        boot = images.boot_assets()
        arch = h["arch"] if "build" in m else m["arch"]  # what a build runs may need Rosetta, but not Buildah
        image = images.ensure(resolve_image(m["image"], arch), arch)
        info = images.info(image)
        m.update(image=image, ref=info.get("ref"), digest=info.get("digest"))
        self._adopt(info)
        disk = self.dir / "disk.img"
        images.clone(images.path(image), disk)
        disks = [(disk, False), (boot / "tools.img", True)]
        if "build" in m:
            disks.append((self.dir / "new.img", False))
            with open(self.dir / "new.img", "wb") as f:
                f.truncate(images.DISK_GB << 30)
        if disk_gb and disk_gb << 30 != disk.stat().st_size:
            if disk_gb << 30 < disk.stat().st_size:
                raise Error(f"the disk limit cannot be below {disk.stat().st_size >> 30} GB for image {image}")
            os.truncate(disk, disk_gb << 30)
            m["grow"] = True
        cap, cpus = PROFILES[m["profile"]]
        cap = min(cap, int(h["memory_gb"] * 1024) // 2)
        guest = {"U_HOST": self.name}
        shares = []
        if m["net"]:
            guest["U_NET"] = 1
        if m["arch"] == "x86_64":
            guest["U_ROSETTA"] = 1
        if mount:
            path, _, mode = mount.partition(":")
            if mode not in ("", "ro", "rw") or not Path(path).is_dir():
                raise Error("mount must be an existing directory, optionally followed by :rw")
            shares, guest["U_MOUNT"] = [("share", Path(path).resolve(), mode != "rw")], m["workdir"]
        vm.configure(self.dir, kernel=boot / "Image", initrd=boot / "initrd", disks=disks,
                     cpus=min(cpus, h["cpus"]), memory_mb=cap, guest_env=guest, shares=shares, net=m["net"],
                     rosetta=m["arch"] == "x86_64", nested=nested, idle=m["idle"] and max(1, m["idle"] - self._linger()), discard_on_idle=m["temp"])

    def _linger(self):
        """Seconds that the shared SSH connection stays open after a command. The VM is not idle until it closes."""
        return max(1, min(60, (self.meta["idle"] or 60) // 2))

    def _control(self, command):
        """One request to the helper process; None when it is not running."""
        try:
            with socket.socket(socket.AF_UNIX) as s:
                s.settimeout(60)
                s.connect(str(self.dir / "ctl.sock"))
                s.sendall(command.encode())
                reply = b""
                while chunk := s.recv(4096):
                    reply += chunk
            return json.loads(reply) if reply else {}
        except OSError as e:
            if e.errno in (errno.ENOENT, errno.ECONNREFUSED, errno.ECONNRESET, errno.EPIPE, errno.ENOTCONN):  # it can exit at any moment
                return None
            raise

    def state(self):
        if self._control("status") is not None:
            return "running"
        return "suspended" if (self.dir / "state.vzsave").exists() else "stopped"

    def argv(self, script, tty=False):
        return ["ssh", "-F", "/dev/null", "-i", str(HOME / "id_ed25519"), *(["-t"] if tty else []),
                # The private Unix socket already proves which guest this is, so host keys add nothing here.
                "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=FATAL",
                "-o", "ControlMaster=auto", "-o", f'ControlPath="{self.dir}/cm"', "-o", f"ControlPersist={self._linger()}",
                "-o", f"ProxyCommand=nc -U {q(str(self.dir / 'ssh.sock'))}", f"root@{self.name}", script]

    def start(self):
        if self.state() == "running":
            return
        with lock(f"env-{self.name}"):
            if self.state() == "running":
                return
            resuming = self.state() == "suspended"
            if not self._boot():
                if self.state() == "suspended":  # never start afresh unasked: that would lose the programs
                    raise Error(f"""{self.name} cannot be resumed now, but its programs are still saved.
This can happen while the Mac's screen is locked: unlock it and try again.
If it keeps failing, for example after a macOS update, `ulpose stop {self.name}` gives up the programs and keeps the files.
{self.logs()[-1000:]}""")
                raise Error(f"{self.name} did not {'resume' if resuming else 'start'}:\n{self.logs()[-3000:]}")
            if self.meta.pop("grow", None):
                self._posix("/.ulpose/bin/resize2fs /dev/vda")
                self._save()
        audit("start", self.name, resumed=resuming)

    def _boot(self):
        for s in ("ssh.sock", "ctl.sock", "cm", "pids"):
            (self.dir / s).unlink(missing_ok=True)
        p = vm.spawn(self.dir)
        while not (self.dir / "ctl.sock").exists():
            if p.poll() is not None:
                return False
            time.sleep(0.002)
        # The helper holds this connection until the guest answers. Setting the clock matters after a resume.
        r = subprocess.run(self.argv(f"/.ulpose/bb/date -s @{int(time.time())} >/dev/null; mkdir -p {q(self.meta['workdir'])}"),
                           stdin=subprocess.DEVNULL, capture_output=True)
        if r.returncode:
            with open(self.dir / "vmm.log", "ab") as log:
                log.write(r.stderr)
            p.kill()  # never leave an unreachable guest running: the next attempt opens the same disk
            p.wait()
        return r.returncode == 0

    def _wait_stopped(self, seconds):
        end = time.monotonic() + seconds
        while self._control("status") is not None:
            if time.monotonic() > end:
                return False
            time.sleep(0.01)
        return True

    def stop(self):
        """Clean shutdown: files stay, processes do not, and all memory goes back to the host."""
        if self._control("shutdown") is not None and not self._wait_stopped(8):
            self._control("kill")
        (self.dir / "state.vzsave").unlink(missing_ok=True)
        audit("stop", self.name)

    def suspend(self):
        """Saves memory and processes to disk. Resuming needs the full memory cap, unlike a fresh start."""
        if self.state() == "running":
            self._posix("/.ulpose/bb/sync")  # so that `stop` can give up the saved memory without losing files
        r = self._control("suspend")
        if r is None:
            raise Error(f"{self.name} is not running")
        if r.get("error"):
            raise Error(f"cannot suspend {self.name}: {r['error']}")
        self._wait_stopped(5)
        audit("suspend", self.name)

    def _destroy(self):
        self._control("kill")
        self._wait_stopped(5)

    def snapshot(self, image, setup=None):
        """Saves the disk as an image for new environments. Works while running: ext4 recovers from its journal."""
        if not IMAGE.fullmatch(image) or images.path(image).exists():
            raise Error(f"cannot save as {image!r}: the name is invalid or already taken")
        if self.state() == "running":
            self._posix("sync; /.ulpose/bb/fstrim /; sync")  # leaves out what was deleted
        images.save(image, self.dir / "disk.img", {"ref": self.meta.get("ref"), "digest": self.meta.get("digest"), "arch": self.meta["arch"],
                                                   "env": self.meta["image_env"], "parent": self.meta["image"], "setup": setup})
        audit("snapshot", self.name, image=image)

    @property
    def buildah_options(self):
        # Only where it has to be, because naming a platform makes Buildah ask the registry for a newer base image each time.
        return "--isolation oci" + (" --platform linux/amd64" if self.meta["arch"] == "x86_64" else "")

    def _publish(self, build, name, meta):
        """Saves the image that Buildah made as a root disk, like guest/mkimage does for one from a registry."""
        _checked(self.run(strict(f"""/.ulpose/bin/mke2fs -q -t ext4 -m 0 -J size=16 -E lazy_itable_init=1,lazy_journal_init=1,nodiscard /dev/vdc
mkdir -p /new && mount -o noatime,noinit_itable /dev/vdc /new
{EXPORT % (build, "type=local,dest=/new")}
mkdir -p /new/.ulpose /new/proc /new/sys /new/dev /new/run /new/tmp && chmod 1777 /new/tmp
umount /new""", "linux"), "/", timeout=1800), f"saving the image of {meta['ref']}")
        images.save(name, self.dir / "new.img", meta)

    def _keep_layers(self, name):
        self._posix("rm -rf /ctx /log; sync; /.ulpose/bb/fstrim /; sync")
        images.save(name, self.dir / "disk.img", images.info(self.meta["image"]))
        if images.path(name).stat().st_blocks * 512 > images.DISK_GB << 29:  # they would leave the next build less than half of the disk
            images.remove(name)

    def forward(self, port, local=None):
        self.start()
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", int(local or port)))
            except OSError as e:
                raise Error(f"local port {local or port} is not available: {e.strerror}") from None
        argv = self.argv("")[:-1]
        argv[1:1] = ["-N", "-S", "none", "-o", "ExitOnForwardFailure=yes", "-L", f"127.0.0.1:{int(local or port)}:127.0.0.1:{int(port)}"]
        subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        end = time.monotonic() + 5
        while time.monotonic() < end:
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", int(local or port))) == 0:
                    audit("forward", self.name, port=port, local=local or port)
                    return f"127.0.0.1:{local or port}"
            time.sleep(0.02)
        raise Error("the tunnel did not come up")

    def logs(self):
        text = "".join((self.dir / f).read_text(errors="replace") for f in ("vmm.log", "console.log") if (self.dir / f).exists())
        if self.state() == "running":
            text += self._posix("dmesg | tail -40").stdout.decode(errors="replace")
        return text

    def _prologue(self, run_id):
        lines = [f"C=/sys/fs/cgroup/u/{run_id}; /.ulpose/bb/mkdir -p $C && echo $$ > $C/cgroup.procs"]
        if self.meta["net"]:
            lines.append("while [ -e /run/net-pending ]; do /.ulpose/bb/sleep 0.02; done")
        lines.append("[ -S /tmp/.X11-unix/X0 ] && export DISPLAY=:0")
        if self._as_user():  # like Docker: its home folder, no variables about the login, and an output that it may open again
            user = q(self.meta["user"].split(":")[0])
            lines.append(f"""set -- $(/.ulpose/bb/awk -F: -v u={user} '$1 == u || $3 == u {{print $3, $4, $6; exit}}' /etc/passwd)
unset USER LOGNAME SHELL MAIL; export HOME=${{3:-/}}; /.ulpose/bb/chown ${{1:-{user}}} /proc/$$/fd/1 /proc/$$/fd/2""")
        return "\n".join(lines + self._exports())

    def _as_user(self):
        user, _, group = self.meta.get("user", "").partition(":")
        if user in ("", "root", "0"):
            return ""
        groups = f"--regid {q(group)} --clear-groups" if group else "--regid ${2:-0} $([ $1 ] && echo --init-groups || echo --clear-groups)"
        return f"/.ulpose/bin/setpriv --reuid ${{1:-{q(user)}}} {groups} "

    def _kill(self, run_id):
        try:
            self._posix(f"PATH=/.ulpose/bb; cd /sys/fs/cgroup/u/{run_id} && echo 1 > cgroup.kill && while grep -q 'populated 1' cgroup.events; do sleep 0.02; done", 10)
        except Error:  # an unreachable guest must not keep running; its files survive
            self._control("kill")
            self._wait_stopped(5)
            audit("power-off", self.name, reason="did not respond")

    def _measure(self, run_id):
        """Peak memory and CPU of everything the command started, from its cgroup, and whether the memory limit killed any of it.

        Then trims cached files to 256 MB. Memory that the guest has touched never returns to macOS, so it is worth using again:
        otherwise the cache grows into new memory with every command until it reaches the cap."""
        if self.state() != "running":
            return {}
        try:
            r = self._posix(f"""PATH=/.ulpose/bb; cd /sys/fs/cgroup/u/{run_id} && cat memory.peak && sed -n 's/^usage_usec //p' cpu.stat; sed -n 's/^oom_kill //p' memory.events
cat /run/{run_id}.rc 2>/dev/null; rm -f /run/{run_id}.rc; cd ..; rmdir {run_id} 2>/dev/null
n=$(awk '$1 == "file" {{n += $2}} $1 == "shmem" {{n -= $2}} END {{printf "%d", n - {256 << 20}}}' memory.stat); [ $n -lt 0 ] || (echo $n > memory.reclaim) >/dev/null 2>&1 &""", 10)
            peak, cpu, killed, *code = map(int, r.stdout.split())
            return {"peak_mb": round(peak / 2**20, 1), "cpu_seconds": round(cpu / 1e6, 3), **({"out_of_memory": True} if killed else {}),
                    **({"exit_code": code[0] & 0xFFFFFFFF} if code else {})}  # the full code of a Windows program
        except (Error, ValueError):
            return {}

    def stats(self):
        """What the environment costs this Mac: the VM process, its helper, and disk blocks not shared with the image."""
        out = {"disk_mb": round(_private_bytes(self.dir / "disk.img") / 2**20, 1)}
        if self.state() == "running":
            use = [u for u in map(_process_usage, self._pids()) if u]
            out.update(memory_mb=round(sum(u[0] for u in use) / 2**20, 1), peak_memory_mb=round(sum(u[1] for u in use) / 2**20, 1),
                       cpu_seconds=round(sum(u[2] for u in use), 2))
        return out

    def _pids(self):
        """The VM's process and its helper. Searching all processes for them is slow, so the answer is kept until the next boot."""
        known = self.dir / "pids"
        if known.exists():
            return [int(p) for p in known.read_text().split()]
        found = set(subprocess.run(["lsof", "-t", self.dir / "disk.img", self.dir / "ctl.sock"], capture_output=True, text=True).stdout.split())
        if len(found) == 2:  # fewer while the VM is still starting
            known.write_text(" ".join(found))
        return [int(p) for p in found]


def _process_usage(pid):
    """(physical footprint, lifetime peak, CPU seconds) of a process, or None: macOS proc_pid_rusage, version 4."""
    libc = ctypes.CDLL(None)
    buf, base = (ctypes.c_uint64 * 64)(), (ctypes.c_uint32 * 2)()
    if libc.proc_pid_rusage(pid, 4, buf):
        return None
    libc.mach_timebase_info(base)
    return buf[9], buf[30], (buf[2] + buf[3]) * base[0] / base[1] / 1e9


def _private_bytes(path):
    """Bytes used by this file alone, not counting blocks shared with other APFS clones (ATTR_CMNEXT_PRIVATESIZE)."""
    attrs = (ctypes.c_uint32 * 6)(5, 0, 0, 0, 0, 8)
    buf = (ctypes.c_uint32 * 4)()
    if ctypes.CDLL(None).getattrlist(os.fsencode(path), attrs, buf, 16, 0x20):
        return Path(path).stat().st_blocks * 512
    return buf[1] | buf[2] << 32


# ---- containers, for Linux hosts ----------------------------------------------------------------------------

# What Docker's default filter refuses, except for the calls that create namespaces and mount file systems, which Podman allows anyway.
FORBIDDEN_CALLS = """acct add_key bpf clock_settime clock_settime64 create_module delete_module fanotify_init finit_module get_kernel_syms
get_mempolicy init_module io_uring_enter io_uring_register io_uring_setup ioperm iopl kcmp kexec_file_load kexec_load keyctl lookup_dcookie mbind
migrate_pages move_pages nfsservctl open_by_handle_at perf_event_open personality pidfd_getfd process_madvise query_module quotactl quotactl_fd
reboot request_key set_mempolicy set_mempolicy_home_node settimeofday stime swapoff swapon _sysctl sysfs syslog uselib userfaultfd ustat vhangup
vm86 vm86old""".split()
FORBIDDEN_SOCKETS = (3, 4, 5, 6, 11, 12, 19, 20, 23, 25, 34, 37, 38, 40)  # families, such as 40, which leads to the hypervisor
# The mask is there because the kernel ignores the upper half of the family: without it, 40 + 2**32 would get through.
# shortcut: with Docker on x86_64 hosts, a build step cannot start 32-bit programs, add "archMap" when a project needs them
SECCOMP = {"defaultAction": "SCMP_ACT_ALLOW", "syscalls": [{"names": FORBIDDEN_CALLS, "action": "SCMP_ACT_ERRNO"}, *(
    {"names": ["socket"], "action": "SCMP_ACT_ERRNO", "args": [{"index": 0, "value": 0xffffffff, "valueTwo": n, "op": "SCMP_CMP_MASKED_EQ"}]}
    for n in FORBIDDEN_SOCKETS)]}


class Container(Env):
    buildah_options = "--isolation chroot"  # the only one that works without further rights

    def _create(self, h, mount, disk_gb, nested):
        if disk_gb or nested:
            raise Error("container environments have no disk limit and no nested virtualization")
        m = self.meta
        m["cli"] = h["container_cli"]
        ref = resolve_image("buildah" if "build" in m else m["image"], m["arch"])
        if images.saved(ref):
            self._adopt(images.info(ref))
            ref = images.info(ref)["container"]
        else:
            reg = images.Registry(ref)  # Podman wants fully qualified names
            ref = f"{'docker.io' if reg.host == 'registry-1.docker.io' else reg.host}/{reg.repo}" + ("@" if reg.want.startswith("sha256:") else ":") + reg.want
        m["container"] = f"ulpose-{self.name}"
        cap, cpus = PROFILES[m["profile"]]
        # As root and without the image's own start command, like in a microVM: both can keep every command from running.
        args = ["--name", m["container"], "--hostname", self.name, "--init", "--user", "0", "--entrypoint", "sh",
                "--memory", f"{cap}m", "--cpus", str(min(cpus, h["cpus"])),
                "--pids-limit", "4096", "--security-opt", "no-new-privileges",
                "--platform", "linux/" + {"arm64": "arm64", "x86_64": "amd64"}[m["arch"]]]
        if not m["net"]:
            args += ["--network", "none"]
        if "build" in m:
            volume = f"ulpose-{m['build']}"
            images.describe(f"{m['build']}-layers", {"container": ref, "volume": volume, "cli": m["cli"], "arch": m["arch"], "env": []})
            # Buildah mounts file systems, in a user namespace. AppArmor and SELinux forbid that in containers, and so does Docker's filter.
            args += ["--volume", f"{volume}:/var/lib/containers", "--security-opt", "apparmor=unconfined", "--security-opt", "label=disable"]
            if m["cli"] == "docker":
                (self.dir / "seccomp.json").write_text(json.dumps(SECCOMP))
                args += ["--security-opt", f"seccomp={self.dir / 'seccomp.json'}"]
        if mount:
            path, _, mode = mount.partition(":")
            args += ["--volume", f"{Path(path).resolve()}:{m['workdir']}:{'rw' if mode == 'rw' else 'ro'}"]
        self._save()  # if this process is killed now, others can still find the container
        self._cli("run", "--detach", *args, ref, "-c", self._first_process())

    def _first_process(self):
        """Script that ends once no command has used the container for a while, which stops the container. Every command leaves an empty
        file named after its process (see argv), and the file is removed when that process has ended. The container waits for `sleep`
        and not for the loop, because a shell gives up when it cannot start another process, and a program inside can cause that."""
        idle = self.meta["idle"]
        step = max(1, idle // 60)
        watch = f"""(n=0; while sleep {step}; do n=$((n + {step})); for f in /dev/shm/ulpose-*; do
[ -e "$f" ] || continue; n=0; [ -d "/proc/${{f##*-}}" ] || rm -f "$f"; done; [ $n -ge {idle} ] && kill $$; done) &
""" if idle > 0 else ""
        # These would claim that a display and Wine still run, although they ended with the container.
        return "rm -rf /tmp/.X11-unix /tmp/.X0-lock /run/wine\n" + watch + "exec sleep infinity"

    def _cli(self, *args):
        r = subprocess.run([self.meta["cli"], *args], capture_output=True, text=True)
        if r.returncode:
            raise Error(f"{self.meta['cli']} {args[0]} failed: {r.stderr.strip()[-2000:]}")
        return r.stdout.strip()

    def argv(self, script, tty=False):
        used = "{ true > /dev/shm/ulpose-$$; } 2>/dev/null\n" if self.meta["idle"] > 0 else ""
        return [self.meta["cli"], "exec", "-i", *(["-t"] if tty else []), self.meta["container"], "sh", "-c", used + script]

    def _command_argv(self, script, tty=False):
        argv = self.argv(script, tty)
        return [*argv[:2], *(["--user", self.meta["user"]] if self.meta.get("user") else []), *argv[2:]]

    def state(self):
        r = subprocess.run([self.meta["cli"], "inspect", "--format", "{{.State.Running}}", self.meta["container"]], capture_output=True, text=True)
        return "missing" if r.returncode else "running" if r.stdout.strip() == "true" else "stopped"

    def start(self):
        if self.state() != "running":
            self._cli("start", self.meta["container"])

    def stop(self):
        self._cli("stop", "--time", "2", self.meta["container"])
        audit("stop", self.name)

    def _destroy(self):
        subprocess.run([self.meta["cli"], "rm", "--force", "--volumes", self.meta["container"]], capture_output=True)

    def _prologue(self, run_id):
        return "\n".join([f"mkdir -p {q(self.meta['workdir'])}; export HOME=${{HOME:-/}}; [ -S /tmp/.X11-unix/X0 ] && export DISPLAY=:0", *self._exports()])

    def _kill(self, run_id):
        # A container's cgroup is read-only from inside, so the only complete kill is stopping it; files survive.
        self._cli("kill", self.meta["container"])

    def snapshot(self, image, setup=None):
        if images.path(image).with_suffix(".json").exists():
            raise Error(f"image {image} already exists")
        ref = f"localhost/ulpose/{image}"
        self._cli("commit", self.meta["container"], ref)
        images.describe(image, {"container": ref, "cli": self.meta["cli"], "arch": self.meta["arch"], "env": [], "parent": self.meta["image"], "setup": setup})
        audit("snapshot", self.name, image=image)

    def _publish(self, build, name, meta):
        """Hands Podman or Docker the image that Buildah made. Only its files, because an archive of an image could replace others of the user."""
        ref = f"localhost/ulpose/{name}"
        _checked(self.run(strict(EXPORT % (build, "type=tar,dest=/new.tar"), "linux"), "/", timeout=1800), f"saving the image of {meta['ref']}")
        with subprocess.Popen(self.argv("cat /new.tar"), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) as tar:
            r = subprocess.run([self.meta["cli"], "import", "--change", f"LABEL ulpose={name}", "-", ref], stdin=tar.stdout, capture_output=True, text=True)
        if r.returncode or tar.returncode:
            raise Error(f"{self.meta['cli']} import failed: {r.stderr.strip()[-2000:]}")
        images.describe(name, {**meta, "container": ref, "cli": self.meta["cli"]})
        # The image before this one has lost its name and goes, now or after a later build if an environment still uses it.
        subprocess.run([self.meta["cli"], "image", "prune", "--force", "--filter", f"label=ulpose={name}"], capture_output=True)

    def _keep_layers(self, name):
        self._posix(f"[ $(du -sm /var/lib/containers | cut -f1) -lt {images.DISK_GB << 9} ] || rm -rf /var/lib/containers/*")  # they are in a volume

    def forward(self, port, local=None):
        self._posix("true > /dev/shm/ulpose-1")  # process 1 never ends, so the container stays, as a microVM does while its tunnel is open
        ip = self._cli("inspect", "--format", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", self.meta["container"])
        if not ip:
            raise Error("this container has no reachable address; rootless Podman and --net none do not provide one")
        return f"{ip}:{port}"

    def logs(self):
        return subprocess.run([self.meta["cli"], "logs", self.meta["container"]], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True).stdout

    def stats(self):
        try:  # it can stop or be removed at any time
            pid = self._cli("inspect", "--format", "{{.State.Pid}}", self.meta["container"])
            group = Path(f"/proc/{pid}/cgroup").read_text().strip().split("::")[-1]
            base = next(d for d in (Path("/sys/fs/cgroup" + group), Path("/sys/fs/cgroup" + group).parent) if (d / "memory.current").exists())
            return {"memory_mb": round(int((base / "memory.current").read_text()) / 2**20, 1), "peak_memory_mb": round(int((base / "memory.peak").read_text()) / 2**20, 1)}
        except (Error, OSError, StopIteration):
            return {}


# ---- macOS on macOS, confined by the system sandbox ---------------------------------------------------------


class Native(Env):
    """Runs on this Mac itself: writes stay inside the environment, and personal files, other drives and temporary
    files are unreadable. Command line tools in the user's PATH stay readable, even those in the home folder."""

    def _create(self, h, mount, disk_gb, nested):
        if mount or nested or disk_gb:
            raise Error("native macOS environments copy files in; they have no mounts, no disk limit and no nested virtualization")
        real = self.dir.resolve()
        self.meta["workdir"] = str(real / "work")
        for d in ("work", "home", "tmp"):
            (real / d).mkdir()
        self.meta["path"] = os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
        private = [Path.home().resolve(), HOME.resolve(), *map(Path, ("/Users", "/Volumes", "/private/tmp", "/private/var/tmp", "/private/var/folders"))]
        tools = [p for p in (Path(x).resolve() for x in self.meta["path"].split(":") if x) if p not in private and any(p.is_relative_to(x) for x in private)]
        tools += [p.parent / "lib" for p in tools if p.name == "bin" and (p.parent / "lib").is_dir()]
        user_dir = Path(os.confstr(65537)).resolve().parent  # _CS_DARWIN_USER_TEMP_DIR, which Python does not name
        quote = json.dumps  # sandbox profiles use the same string escapes
        (self.dir / "profile.sb").write_text("\n".join([
            "(version 1)", "(deny default)", '(import "system.sb")',
            "(allow process-fork)", "(allow process-exec*)", "(allow signal (target same-sandbox))", "(allow process-info* (target same-sandbox))",
            "(allow sysctl-read)", "(allow file-ioctl)", "(allow pseudo-tty)", "(allow ipc-posix-sem ipc-posix-shm)",
            "(allow file-read*)", *(f"(deny file-read* (subpath {quote(str(p))}))" for p in private), "(allow file-read-metadata)",
            # Programs that ask macOS for the user's temporary folder get TMPDIR if they cannot see its parent. An environment inside it has to see it.
            *([] if real.is_relative_to(user_dir) else [f"(if (defined? 'file-test-existence) (deny file-test-existence (literal {quote(str(user_dir))})))"]),
            *(f"(allow file-read* (subpath {quote(str(p))}))" for p in tools),
            f'(allow file-read* file-write* (subpath {quote(str(real))}))', f'(deny file-write* (literal {quote(str(real / "profile.sb"))}) (literal {quote(str(real / "env.json"))}))',
            '(allow file-write* (literal "/dev/null") (literal "/dev/tty") (regex #"^/dev/ttys[0-9]+$"))',
            *(["(system-network)", "(allow network*)"] if self.meta["net"] else [])]) + "\n")

    def argv(self, script, tty=False):
        d = str(self.dir.resolve())
        return ["/usr/bin/sandbox-exec", "-f", f"{d}/profile.sb", *(["/usr/bin/arch", "-x86_64"] if self.meta["arch"] == "x86_64" else []),
                "/usr/bin/env", "-i", "-C", f"{d}/work", f"HOME={d}/home", f"TMPDIR={d}/tmp", f"PATH={self.meta['path']}", "LANG=en_US.UTF-8", f"TERM={os.environ.get('TERM', 'dumb')}",
                "/bin/sh", "-c", script]

    @property
    def scratch(self):
        return str(self.dir.resolve() / "tmp")

    def forward(self, port, local=None):
        return f"127.0.0.1:{port}"

    def stats(self):
        return {"disk_mb": round(sum(f.lstat().st_blocks * 512 for f in self.dir.rglob("*")) / 2**20, 1)}


# ---- a real machine reached over SSH ------------------------------------------------------------------------


class Remote(Env):
    """Uses the caller's own SSH configuration and keys; host keys are checked as usual."""

    def __init__(self, meta):
        super().__init__(meta)
        name = meta["backend"].split(":")[1]
        self.target = next((r["target"] for r in remotes() if r["name"] == name), None)

    def state(self):
        return "running" if self.target else "missing"

    def start(self):
        if not self.target:
            raise Error(f"the remote of {self.name} is no longer configured")

    def _create(self, h, mount, disk_gb, nested):
        if mount or nested or disk_gb:
            raise Error("remote environments copy files in; they have no mounts, no disk limit and no nested virtualization")
        base = f"ulpose-envs/{self.name}"
        r = self._posix(f"mkdir {base.replace('/', chr(92))}" if self.meta["os"] == "windows" else f"umask 077; mkdir -p {base}/work {base}/tmp && cd {base} && pwd", 30)
        if r.returncode:
            raise Error(f"cannot use {self.target}: {r.stderr.decode(errors='replace').strip()}")
        self.meta["workdir"] = base if self.meta["os"] == "windows" else r.stdout.decode().splitlines()[-1] + "/work"

    @property
    def scratch(self):
        return str(PurePosixPath(self.meta["workdir"]).parent / "tmp")

    def argv(self, script, tty=False):
        return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", *(["-t"] if tty else []), self.target, script]

    def _script(self, command, cwd, env, run_id, log=None):
        if self.meta["os"] != "windows":
            # sshd makes the first shell the leader of a process group. Its number is kept only while the command runs,
            # because afterwards it may belong to an unrelated process.
            pid = q(f"{self.scratch}/{run_id}.pid")
            return f"echo $$ > {pid}\n" + super()._script(f"trap {q('rm -f ' + pid)} EXIT\n{command}", cwd, env, run_id, log)
        if env or log:
            raise Error("Windows remotes do not support passing variables or background commands yet")
        return f'cd /d "{(cwd or self.meta["workdir"]).replace("/", chr(92))}" && {command}'

    def push(self, src, dst=None, include_secrets=False):
        if self.meta["os"] != "windows":
            return super().push(src, dst, include_secrets)
        src = Path(src).resolve()
        files, skipped = project_files(src, include_secrets)
        with tempfile.TemporaryFile() as t:
            with tarfile.open(fileobj=t, mode="w") as tar:
                for f in files:
                    tar.add(src / f, f, recursive=False)
            t.seek(0)
            r = subprocess.run(self.argv(self._script("tar -xf -", dst, None, "")), stdin=t, capture_output=True)
        if r.returncode:
            raise Error(f"copying to {self.name} failed: {r.stderr.decode(errors='replace').strip()}")
        audit("push", self.name, src=str(src), files=len(files), skipped=skipped)
        return {"files": len(files), "to": dst or self.meta["workdir"], "skipped_as_secrets": skipped}

    def _kill(self, run_id="*"):
        if self.meta["os"] != "windows":
            self._posix(f"cd {q(self.scratch)} && for f in {run_id}.pid; do [ -e $f ] && kill -9 -$(cat $f); rm -f $f; done", 30)

    def _destroy(self):
        if not self.target:
            return  # nothing here can reach the files any more
        self._kill()
        self._posix(f"rmdir /s /q ulpose-envs\\{self.name}" if self.meta["os"] == "windows" else f"rm -rf ulpose-envs/{self.name}", 60)


BACKENDS = {"microvm": MicroVM, "container": Container, "native": Native, "remote": Remote}
