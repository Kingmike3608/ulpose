"""MCP server over stdio, so Claude Code, Codex and other agents can drive environments directly."""
import base64
import inspect
import json
import sys
import threading
import typing
from pathlib import Path
from typing import Literal

from . import Error, __version__, envs, host, images, project
from .envs import Env

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
INSTRUCTIONS = """Runs code on other operating systems in light, disposable environments. To test a project, call run_tests right away: it picks
the best way for each target and says if there is none. For anything else use create_environment, push_files and run_command.
Every result has an `execution` field saying how it was obtained. Report it to the user: `compatibility-layer` means Wine, not real Windows,
and `native` means a sandbox on this Mac, not a clean installation. Never present those as tests on the real or a clean OS."""
# What an agent can act on. It reads each result again on every later step, so the rest would only cost tokens.
REPORTED = ("os", "arch", "status", "reason", "exit_code", "signal", "timed_out", "out_of_memory", "seconds", "peak_mb", "execution", "note", "image",
            "skipped_as_secrets", "command", "output")
OS = Literal["linux", "windows", "macos"]
Arch = Literal["arm64", "x86_64"]
TOOLS = {}
root = Path.cwd()  # host files outside this directory are off limits; see serve()


def tool(fn):
    TOOLS[fn.__name__] = fn
    return fn


def _host_path(path):
    p = (root / path).resolve()
    if not p.is_relative_to(root):
        raise Error(f"{path} is outside {root}, the only host directory this server may use")
    return p


@tool
def host_info():
    """Describe this machine and every way it can run each OS and architecture, including what is missing for the others."""
    h = host.detect()
    return {"host": h, "targets": {f"{t}/{a}": host.routes(h, t, a, envs.remotes()) for t in host.TARGETS for a in ("arm64", "x86_64")},
            "local_images": images.available()}


@tool
def inspect_project(path: str = "."):
    """Identify a project's language and what would be run to test it on each OS. ulpose.json in the project overrides the guesses."""
    return project.inspect(_host_path(path))


@tool
def run_tests(path: str = ".", targets: list[str] = ["linux"], command: str = None, setup: str = None, image: str = None, timeout: int = 1800):
    """Test a project on one or more targets such as linux, linux/x86_64, windows or macos, each in a fresh environment, and report the results.
    Dependencies installed by `setup` are cached. Windows needs `command`. `image` is any OCI image such as node:lts-slim, or ./Dockerfile.
    `command` stops and fails at the first part that fails, even in a pipe. The report keeps the end of long output, so leave out `| tail`."""
    results = project.matrix(_host_path(path), targets, test=command, setup=setup, image=image, timeout=timeout)["results"]
    for r in results:
        if r["status"] == "passed":
            r["output"] = r["output"][-2000:]
    return {"results": [{k: r[k] for k in REPORTED if r.get(k)} for r in results]}


@tool
def create_environment(os: OS = "linux", arch: Arch = None, image: str = None, name: str = None,
                       profile: Literal["minimal", "standard", "full"] = "standard", network: bool = True, mount: str = None,
                       real_os_only: bool = False, idle_seconds: int = 900):
    """Create an environment. The best backend is chosen automatically. `image` is any OCI image or a saved snapshot.
    `mount` shares a project directory at /work, read-only unless it ends in :rw; without it, copy files with push_files.
    `real_os_only` refuses compatibility layers. The environment shuts down after `idle_seconds` and starts again on next use."""
    if mount:
        path, _, mode = mount.partition(":")
        mount = f"{_host_path(path)}:{mode or 'ro'}"
    env = Env.create(os=os, arch=arch, image=image, name=name, profile=profile, net=network, mount=mount, real=real_os_only, idle=idle_seconds)
    return {k: env.meta[k] for k in ("name", "os", "arch", "image", "execution", "note", "workdir")}


@tool
def list_environments():
    """List environments with their state and what they cost this machine in memory and disk."""
    shown = ("name", "os", "arch", "image", "execution", "state", "memory_mb", "peak_memory_mb", "cpu_seconds", "disk_mb")
    return [{k: e[k] for k in shown if k in e} for e in Env.overview()]


@tool
def run_command(environment: str, command: str, cwd: str = None, env: dict[str, str] = None, timeout: int = 120, background: bool = False):
    """Run a shell command (cmd.exe syntax for Windows) in the project directory. Also the way to install packages.
    A timeout kills everything the command started. Use `background` for servers; it returns the path of a log file inside the environment."""
    e = Env.get(environment)
    return e.spawn(command, cwd, env) if background else e.run(command, cwd, env, timeout)


@tool
def push_files(environment: str, source: str = ".", destination: str = None):
    """Copy a project or file in. Follows .gitignore, holds back likely secrets, and removes files deleted since the last push."""
    return Env.get(environment).push(_host_path(source), destination)


@tool
def pull_files(environment: str, source: str, destination: str = "."):
    """Copy a file or directory out of an environment into a host directory."""
    return Env.get(environment).pull(source, _host_path(destination))


@tool
def forward_port(environment: str, port: int, local_port: int = None):
    """Make a TCP service in the environment reachable from this machine; returns the address."""
    return {"address": Env.get(environment).forward(port, local_port)}


@tool
def environment_logs(environment: str):
    """Boot console and recent kernel messages, for example to investigate a crash or an out-of-memory kill."""
    return {"logs": Env.get(environment).logs()[-20000:]}


@tool
def screenshot(environment: str):
    """See the environment's virtual display, starting one if needed. Run GUI programs with background=true after the first screenshot."""
    return Env.get(environment).screenshot()


@tool
def send_input(environment: str, actions: list[str]):
    """Mouse and keyboard input as xdotool arguments, e.g. ["mousemove","200","150","click","1"], ["type","hello"] or ["key","Return"].
    Also lists window titles: ["search","--onlyvisible","--name",".","getwindowname","%@"]."""
    return {"output": Env.get(environment).input(*actions)}


@tool
def snapshot_environment(environment: str, image: str):
    """Save an environment's files as a reusable image. Pass the name as `image` to create_environment to get an identical copy."""
    Env.get(environment).snapshot(image)
    return {"image": image}


@tool
def stop_environment(environment: str, keep_processes: bool = False):
    """Stop an environment and free its memory. Files are kept. `keep_processes` suspends it to disk instead of shutting it down."""
    e = Env.get(environment)
    e.suspend() if keep_processes else e.stop()
    return {"state": e.state()}


@tool
def destroy_environment(environment: str):
    """Permanently delete an environment and its files."""
    Env.get(environment).destroy()
    return {"destroyed": environment}


def _schema(fn):
    types = {str: {"type": "string"}, int: {"type": "integer"}, bool: {"type": "boolean"}, list[str]: {"type": "array", "items": {"type": "string"}},
             dict[str, str]: {"type": "object", "additionalProperties": {"type": "string"}}}
    params = inspect.signature(fn).parameters.values()
    return {"type": "object", "additionalProperties": False, "required": [p.name for p in params if p.default is p.empty],
            "properties": {p.name: types.get(p.annotation) or {"type": "string", "enum": list(typing.get_args(p.annotation))} for p in params}}


def _call(name, arguments):
    fn = TOOLS.get(name)
    if not fn:
        raise Error(f"unknown tool {name}")
    try:
        inspect.signature(fn).bind(**arguments)
    except TypeError as e:
        raise Error(str(e)) from None
    out = fn(**arguments)
    if isinstance(out, bytes):
        return {"content": [{"type": "image", "mimeType": "image/png", "data": base64.b64encode(out).decode()}]}
    return {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}]}


def handle(msg):
    """Response for one JSON-RPC message, or None for notifications."""
    method, params = msg.get("method"), msg.get("params") or {}
    if "id" not in msg:
        return None
    reply = {"jsonrpc": "2.0", "id": msg["id"]}
    if method == "initialize":
        wanted = params.get("protocolVersion")
        reply["result"] = {"protocolVersion": wanted if wanted in PROTOCOLS else PROTOCOLS[0], "capabilities": {"tools": {}},
                           "serverInfo": {"name": "ulpose", "version": __version__}, "instructions": INSTRUCTIONS}
    elif method == "ping":
        reply["result"] = {}
    elif method == "tools/list":
        # Claude Code looks up a tool before its first use, which costs a round trip. The one that most sessions need is there from the start.
        first = {"_meta": {"anthropic/alwaysLoad": True}}
        reply["result"] = {"tools": [{"name": n, "description": inspect.cleandoc(f.__doc__), "inputSchema": _schema(f), **(first if f is run_tests else {})}
                                     for n, f in TOOLS.items()]}
    elif method == "tools/call":
        try:
            reply["result"] = _call(params.get("name"), params.get("arguments") or {})
        except Exception as e:  # a failed tool must not take the server, and every other environment, down with it
            text = str(e) if isinstance(e, Error) else f"internal error: {type(e).__name__}: {e}"
            reply["result"] = {"content": [{"type": "text", "text": text}], "isError": True}
    else:
        reply["error"] = {"code": -32601, "message": f"unknown method {method}"}
    return reply


def serve(directory="."):
    global root
    root = Path(directory).resolve()
    out = threading.Lock()

    def work(msg):
        reply = handle(msg)
        if reply:
            with out:
                sys.stdout.write(json.dumps(reply) + "\n")
                sys.stdout.flush()

    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            msg = None
        if not isinstance(msg, dict):
            with out:
                print(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "invalid JSON-RPC message"}}), flush=True)
        elif msg.get("method") == "tools/call":  # may take minutes; keep answering other requests meanwhile
            threading.Thread(target=work, args=(msg,)).start()
        else:
            work(msg)
