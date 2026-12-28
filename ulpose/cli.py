"""Command line interface."""
import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys

from . import Error, envs, host, images, project
from .envs import Env


def _table(rows, *columns):
    cells = [[c.upper() for c in columns], *[["" if r.get(c) is None else str(r[c]) for c in columns] for r in rows]]
    widths = [max(len(row[i]) for row in cells) for i in range(len(columns))]
    for row in cells:
        print("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip())


def _command(env_os, words):
    """`-- 'a && b'` is a shell line; `-- prog arg` is a program with its arguments."""
    if len(words) == 1:
        return words[0]
    return subprocess.list2cmdline(words) if env_os == "windows" else shlex.join(words)


def doctor(a):
    h = host.detect()
    found = [{"target": f"{t}/{arch}", "usable": "yes" if r["ready"] else "no", "how": r["execution"], "backend": r["backend"],
              "details": r["note"] if r["ready"] else f"needs {r['missing']}"}
             for t in host.TARGETS for arch in ("arm64", "x86_64") for r in host.routes(h, t, arch, envs.remotes())]
    if a.json:
        print(json.dumps({"host": h, "routes": found}, indent=1))
        return
    print(f"{h['os']} {h['version']} on {h.get('cpu') or h['arch']}, {h['cpus']} CPUs, {h['memory_gb']} GB memory, {h['free_disk_gb']} GB free disk\n")
    _table(found, "target", "usable", "how", "backend", "details")


def create(a):
    env = Env.create(os=a.os, arch=a.arch, image=a.image, profile=a.profile, net=not a.no_net, name=a.name, mount=a.mount, idle=a.idle,
                     backend=a.backend, real=a.real, disk_gb=a.disk, nested=a.nested)
    env.start()
    print(env.name)
    print(f"{env.meta['os']}/{env.meta['arch']}, {env.meta['execution']}{': ' + env.meta['note'] if env.meta['note'] else ''}", file=sys.stderr)


def list_(a):
    rows = [{**e, "target": f"{e['os']}/{e['arch']}", "how": e["execution"]} for e in Env.overview()]
    print(json.dumps(rows, indent=1)) if a.json else _table(rows, "name", "state", "target", "how", "image", "memory_mb", "peak_memory_mb", "disk_mb")


def exec_(a):
    if not a.command:
        raise Error("give a command after --")
    env = Env.get(a.name)
    variables = {}
    for item in a.env:
        k, given, v = item.partition("=")
        if not given and k not in os.environ:
            raise Error(f"{k} is not set in your environment")
        variables[k] = v if given else os.environ[k]
    return env.call(_command(env.meta["os"], a.command), a.cwd, variables)


def shell(a):
    env = Env.get(a.name)
    return env.call("cmd" if env.meta["os"] == "windows" else "if command -v bash >/dev/null; then exec bash; else exec sh; fi", tty=sys.stdin.isatty())


def screenshot(a):
    data = Env.get(a.name).screenshot()
    with open(a.file, "wb") as f:
        f.write(data)


def images_(a):
    if a.remove:
        for name in a.remove:
            if name not in images.available():
                raise Error(f"no image named {name}")
            images.path(name).unlink(missing_ok=True)
            images.path(name).with_suffix(".json").unlink()
        return
    _table([{**images.info(n), "source": images.info(n).get("ref") or images.info(n).get("container")} for n in images.available()], "name", "arch", "source", "created")


def _options(a):
    return {k: v for k, v in {"arch": a.arch, "image": a.image, "setup": a.setup, "profile": a.profile, "backend": a.backend, "real": a.real or None,
                              "net": False if a.no_net else None, "test": _command(None, a.command) if a.command else None}.items() if v is not None}


def test(a):
    r = project.test(a.dir, a.os, timeout=a.timeout, **_options(a))
    if a.json:
        print(json.dumps(r, indent=1))
    else:
        print(r.get("output", "").rstrip())
        print(f"\n{r['os']}/{r['arch']}: {r['status'].upper()}" + (f" (exit code {r['exit_code']})" if r.get("exit_code") else "")
              + (f" in {r['seconds']} s" if "seconds" in r else "") + f" [{r.get('execution', 'not run')}]")
        for line in (r.get("reason"), r.get("note"), r.get("skipped_as_secrets") and f"not copied, may contain secrets: {', '.join(r['skipped_as_secrets'])}"):
            if line:
                print(line)
    return 0 if r["status"] == "passed" else 1


def matrix(a):
    options = _options(a)
    options.pop("arch", None)
    r = project.matrix(a.dir, a.os.split(","), timeout=a.timeout, **options)
    text = json.dumps(r, indent=1) if a.json else project.markdown(r)
    if a.report:
        with open(a.report, "w") as f:
            f.write(text)
    print(text)
    return 0 if all(x["status"] == "passed" for x in r["results"]) else 1


def remote(a):
    if a.action == "add":
        if not (a.name and a.target and a.os and a.arch):
            raise Error("usage: ulpose remote add NAME USER@HOST --os OS --arch ARCH")
        envs.set_remote(a.name, a.target, a.os, a.arch)
    elif a.action == "remove":
        envs.set_remote(a.name or "")
    _table(envs.remotes(), "name", "target", "os", "arch")


def prune(a):
    """Frees disk space without touching environments or images the user made."""
    envs.collect_garbage()
    for name in images.available():
        if name.startswith("cache-"):
            images.path(name).unlink(missing_ok=True)
            images.path(name).with_suffix(".json").unlink()
    shutil.rmtree(envs.HOME / "cache", ignore_errors=True)
    in_use = "".join(p.read_text() for p in envs.HOME.glob("envs/*/vm.json"))
    current = images.boot_assets() if any((envs.HOME / "boot").glob("*")) else None
    for d in (envs.HOME / "boot").glob("*"):
        if d != current and str(d) not in in_use:
            shutil.rmtree(d)


def bench(a):
    from . import bench as b
    return b.main(a)


def mcp(a):
    from . import mcp as m
    m.serve(a.root)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    argv, command = (argv[:argv.index("--")], argv[argv.index("--") + 1:]) if "--" in argv else (argv, [])
    p = argparse.ArgumentParser(prog="ulpose", description="Light, disposable environments for testing software on other operating systems.")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def add(name, fn, text, *positional):
        s = sub.add_parser(name, help=text, description=text)
        s.set_defaults(fn=fn)
        for arg in positional:
            s.add_argument(arg)
        return s

    def options(s, os_default="linux"):
        s.add_argument("--os", default=os_default)
        s.add_argument("--arch", choices=("arm64", "x86_64"))
        s.add_argument("--image", help="any OCI image, such as node:lts-slim, or a saved snapshot")
        s.add_argument("--profile", choices=tuple(envs.PROFILES), default="standard", help="memory and CPU limits")
        s.add_argument("--no-net", action="store_true", help="no network access at all")
        s.add_argument("--backend", help="force one of the backends that `ulpose doctor` lists")
        s.add_argument("--real", action="store_true", help="refuse compatibility layers such as Wine")

    add("doctor", doctor, "show what this machine can run, and how").add_argument("--json", action="store_true")
    s = add("create", create, "create and start an environment")
    options(s)
    s.add_argument("--name")
    s.add_argument("--mount", metavar="DIR[:rw]", help="share a host directory at /work, read-only by default")
    s.add_argument("--idle", type=int, default=900, metavar="SECONDS", help="shut down when unused for this long; 0 never does (default 900)")
    s.add_argument("--disk", type=int, metavar="GB", help=f"disk size limit of a virtual machine, at least {images.DISK_GB}")
    s.add_argument("--nested", action="store_true", help="offer /dev/kvm inside a virtual machine (M3 or later)")
    add("list", list_, "list environments and what they cost").add_argument("--json", action="store_true")
    add("start", lambda a: Env.get(a.name).start(), "start or resume an environment", "name")
    add("stop", lambda a: Env.get(a.name).stop(), "shut down, keeping files", "name")
    add("suspend", lambda a: Env.get(a.name).suspend(), "save memory and processes to disk", "name")
    add("destroy", lambda a: Env.get(a.name).destroy(), "delete an environment and its files", "name")
    s = add("exec", exec_, "run a command: ulpose exec NAME [-e VAR] -- COMMAND", "name")
    s.add_argument("-e", "--env", action="append", default=[], metavar="VAR[=VALUE]", help="pass a variable; without a value, yours is used")
    s.add_argument("--cwd")
    add("shell", shell, "open an interactive shell", "name")
    s = add("push", lambda a: print(json.dumps(Env.get(a.name).push(a.src, a.dst, a.include_secrets))), "copy a project or file in", "name", "src")
    s.add_argument("dst", nargs="?")
    s.add_argument("--include-secrets", action="store_true", help="also copy files such as .env and private keys")
    add("pull", lambda a: print(json.dumps(Env.get(a.name).pull(a.src, a.dst))), "copy a file or directory out", "name", "src", "dst")
    s = add("forward", lambda a: print(Env.get(a.name).forward(a.port, a.local)), "reach a TCP port of the environment from this machine", "name")
    s.add_argument("port", type=int)
    s.add_argument("local", type=int, nargs="?")
    add("logs", lambda a: print(Env.get(a.name).logs()), "boot console and kernel messages", "name")
    add("snapshot", lambda a: Env.get(a.name).snapshot(a.image), "save the files as a reusable image", "name", "image")
    add("images", images_, "list or remove local images").add_argument("--remove", nargs="+", metavar="IMAGE")
    add("screenshot", screenshot, "save a PNG of the virtual display", "name", "file")
    add("input", lambda a: print(Env.get(a.name).input(*command), end=""), "send input: ulpose input NAME -- mousemove 200 150 click 1", "name")
    s = add("test", test, "test a project in a fresh environment: ulpose test --os linux [DIR] [-- COMMAND]")
    options(s)
    m = add("matrix", matrix, "test a project on several targets: ulpose matrix --os linux,linux/x86_64,macos")
    options(m, "linux,windows,macos")
    m.add_argument("--report", metavar="FILE", help="also write the report to a file")
    for x in (s, m):
        x.add_argument("dir", nargs="?", default=".")
        x.add_argument("--setup", help="command that installs dependencies; its result is cached for Linux")
        x.add_argument("--timeout", type=int, default=1800)
        x.add_argument("--json", action="store_true")
    s = add("remote", remote, "use a real machine over SSH as a target")
    s.add_argument("action", choices=("add", "remove", "list"))
    s.add_argument("name", nargs="?")
    s.add_argument("target", nargs="?")
    s.add_argument("--os", choices=host.TARGETS)
    s.add_argument("--arch", choices=("arm64", "x86_64"))
    add("prune", prune, "delete caches and unused boot files")
    s = add("bench", bench, "measure startup, memory, disk and speed on this machine")
    s.add_argument("--runs", type=int, default=5)
    s.add_argument("--json", action="store_true")
    add("mcp", mcp, "serve AI agents over the Model Context Protocol (stdio)").add_argument("--root", default=".", help="the only host directory agents may copy from or to")

    a = p.parse_args(argv)
    a.command = command
    try:
        return a.fn(a) or 0
    except Error as e:
        print(f"ulpose: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
