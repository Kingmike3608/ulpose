"""Works out how to test a project, and runs the same tests on several operating systems."""
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import Error, host
from .envs import Env, built, prepared, remotes, resolve_image, strict

_VENV = ".ulpose-venv/bin/python -m"
RECIPES = (  # language, files that identify it, files that decide its dependencies, image, setup, test
    ("javascript", ("package.json",), ("package.json", "package-lock.json"), "node:lts-slim",
     "if [ -f package-lock.json ]; then npm ci; else npm install; fi", "npm test"),
    ("python", ("pyproject.toml", "requirements.txt", "setup.py"), ("pyproject.toml", "requirements.txt", "setup.py", "setup.cfg"), "python:3-slim",
     f"python3 -m venv .ulpose-venv && {_VENV} pip install -q pytest && if [ -f requirements.txt ]; then {_VENV} pip install -q -r requirements.txt; fi"
     f" && if [ -f pyproject.toml ] || [ -f setup.py ]; then {_VENV} pip install -q -e .; fi", f"{_VENV} pytest"),
    ("rust", ("Cargo.toml",), ("Cargo.toml", "Cargo.lock"), "rust:1-slim", "cargo fetch", "cargo test"),
    ("go", ("go.mod",), ("go.mod", "go.sum"), "golang:1", "go mod download", "go test ./..."),
)
CONFIG = "ulpose.json"
# The file belongs to the project, which may be hostile: it must not choose host folders to mount or remote machines.
SETTINGS = {"test", "setup", "image", "arch", "profile", "net", "disk_gb", "real"}


def inspect(project, image=None):
    """What the project is, and what ulpose would run for each OS. Settings in ulpose.json win over detection, and `image` over both."""
    root = Path(project).resolve()
    if not root.is_dir():
        raise Error(f"{root} is not a directory")
    recipe = next((r for r in RECIPES if any((root / f).exists() for f in r[1])), None)
    try:
        saved = json.loads((root / CONFIG).read_text()) if (root / CONFIG).exists() else {}
    except ValueError as e:
        raise Error(f"{CONFIG} is not valid JSON: {e}") from None
    if not isinstance(saved, dict) or not all(t in host.TARGETS and isinstance(v, dict) and v.keys() <= SETTINGS for t, v in saved.items()):
        raise Error(f"{CONFIG} must map {', '.join(host.TARGETS)} to objects with only these settings: {', '.join(sorted(SETTINGS))}")
    found = {"image": recipe[3], "setup": recipe[4], "test": recipe[5]} if recipe else {}
    targets = {}
    for target in host.TARGETS:
        base = dict(found) if target != "windows" else {}  # a Linux image and its tools say nothing about Windows
        if target == "macos":
            base.pop("image", None)
        if target == "linux" and base and _is_path(image or saved.get(target, {}).get("image")):
            base = {"test": base["test"].replace(_VENV, "python3 -m")}  # a Dockerfile installs what the project needs
        targets[target] = {**base, **saved.get(target, {})}
    return {"project": str(root), "language": recipe[0] if recipe else None, "dependency_files": [f for f in recipe[2] if (root / f).exists()] if recipe else [],
            "config": CONFIG if saved else None, "targets": targets}


def _is_path(image):
    """Whether this names a Dockerfile in the project, such as ./Dockerfile, and not an image."""
    return isinstance(image, str) and image.startswith("./")


def test(project, target="linux", timeout=1800, **options):
    """Tests a project in a fresh environment. Returns a report entry; only a command that ran can be 'passed' or 'failed'."""
    began = time.time()
    entry = {"os": target, "arch": options.get("arch"), "status": "error"}
    try:
        info = inspect(project, options.get("image"))
        plan = {**info["targets"].get(target, {}), **{k: v for k, v in options.items() if v is not None}}
        command, setup = plan.pop("test", None), plan.pop("setup", None)
        h = host.detect()
        arch = entry["arch"] = plan.pop("arch", None) or host.default_arch(h, target)
        try:
            route = host.select(h, target, arch, remotes(), plan.get("backend"), plan.get("real", False))
        except Error as e:
            return {**entry, "status": "unavailable", "reason": str(e)}
        entry.update(execution=route["execution"], backend=route["backend"], note=route["note"])
        if not command:
            raise Error(f"do not know how to test this project on {target}: pass a command after --, or add \"{target}\": {{\"test\": ...}} to {CONFIG}")
        run_test, run_setup = strict(command, target), strict(setup or "", target)
        root = Path(info["project"])
        image = plan.pop("image", None)
        local = target == "linux" and route["backend"] in ("microvm", "container")
        dockerfile = image if _is_path(image) else None
        if dockerfile:
            if not local:
                raise Error(f"{dockerfile} can only be used for Linux on this machine, not for {target} with {route['backend']}")
            image = built(root, dockerfile, arch)
        elif setup and local:
            image = image or "debian:trixie-slim"
            key = hashlib.sha256(json.dumps([image, arch, setup]).encode())
            for f in info["dependency_files"]:
                key.update((root / f).read_bytes())
            image = prepared(f"cache-{key.hexdigest()[:16]}", resolve_image(image, arch), arch, setup, project=root)
            setup = None
        entry["prepare_seconds"] = round(time.time() - began, 2)
        with Env.create(os=target, arch=arch, image=image, temp=True, **plan) as env:
            pushed = env.push(root, keep=bool(dockerfile))
            entry["image"], entry["digest"] = dockerfile or env.meta.get("ref") or env.meta["image"], env.meta.get("digest")
            if pushed["skipped_as_secrets"]:
                entry["skipped_as_secrets"] = pushed["skipped_as_secrets"]
            if setup:
                r = env.run(run_setup, timeout=timeout)
                if r["exit_code"] != 0:
                    return {**entry, "reason": f"setup failed with exit code {r['exit_code']}", "output": r["output"][-8000:]}
            r = env.run(run_test, timeout=timeout)
            entry.update({k: r[k] for k in ("exit_code", "signal", "timed_out", "out_of_memory", "seconds", "peak_mb", "cpu_seconds") if r.get(k) is not None},
                         command=command, status="passed" if r["exit_code"] == 0 else "failed", output=r["output"][-16000:])
            entry["host_memory_mb"] = env.stats().get("peak_memory_mb")
    except Error as e:
        entry["reason"] = str(e)
    entry["total_seconds"] = round(time.time() - began, 2)
    return entry


def matrix(project, targets, **options):
    """Runs the tests on each target; `targets` are names like linux or linux/x86_64."""
    pairs = [(t.split("/") + [None])[:2] for t in targets]
    for t, _ in pairs:
        if t not in host.TARGETS:
            raise Error(f"unknown OS {t!r}; choose from {', '.join(host.TARGETS)}")
    jobs = max(1, int((host.detect()["memory_gb"] or 8) // 12))  # one at a time on small machines
    with ThreadPoolExecutor(jobs) as pool:
        results = list(pool.map(lambda p: test(project, p[0], **{**options, "arch": p[1]}), pairs))
    return {"project": str(Path(project).resolve()), "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "host": host.detect(), "results": results}


def markdown(report):
    """The matrix as a readable report. How each result was obtained is part of the result."""
    lines = [f"# Compatibility report: {Path(report['project']).name}", "",
             f"{report['time']} on {report['host']['os']} {report['host']['version']} ({report['host']['arch']})", "",
             "| Target | Result | How it ran | Time | Peak memory | Limits of this result |", "|---|---|---|---|---|---|"]
    for r in report["results"]:
        lines.append(f"| {r['os']}/{r['arch']} | {r['status']} | {r.get('execution', 'not run')} | {str(r['seconds']) + ' s' if 'seconds' in r else '-'} | "
                     f"{str(r['peak_mb']) + ' MB' if 'peak_mb' in r else '-'} | {r.get('note') or '-'} |")
    for r in report["results"]:
        if r["status"] != "passed":
            lines += ["", f"## {r['os']}/{r['arch']}: {r['status']}", "", *([r["reason"], ""] if r.get("reason") else []),
                      *(["```", r["output"][-4000:].strip(), "```"] if r.get("output") else [])]
    return "\n".join(lines) + "\n"
