# ULPOSE

Light, disposable environments for testing software on another operating system, for developers and AI coding agents.

A Linux environment is created, started and running its first command in 0.6 seconds, and takes about 120 MB of memory when idle, or 80 MB in the smallest profile. A conventional virtual machine on the same Mac needs 2.1 seconds and 243 MB. Windows programs, through Wine, need 3 seconds and 440 MB. An AI agent that tests its work on Linux this way uses no more tokens than one that does not test, and [68% fewer than with the first version](#what-testing-costs-an-agent). [Measurements](docs/BENCHMARKS.md) · [Architecture](docs/ARCHITECTURE.md)

## What a passing test means

On an Apple silicon Mac:

| Target | How it runs | A pass means |
|---|---|---|
| Linux, arm64 | One small virtual machine per environment | It works on that Linux distribution |
| Linux, x86_64 | The same, with programs translated by Rosetta | The same, though timing and low-level CPU features differ |
| Windows, x86_64 | Wine inside a Linux virtual machine. 32-bit programs work too, but run slower | It works in Wine. **This is not real Windows** |
| macOS | Sandboxed processes on your own Mac | It works on your Mac. This is not a clean installation |

Virtual machines with real Windows or a clean macOS are not built. For those, connect a real machine over SSH.

Linux hosts run Linux targets in Podman or Docker containers. Windows hosts are not supported yet. Everything was tested on a single M3 Mac with macOS 15.5, so expect surprises elsewhere. `ulpose doctor` shows what your machine can run and what is missing.

## Install

You need Python 3.12 or later, and on a Mac Apple's command line tools (`xcode-select --install`).

```sh
git clone https://github.com/Kingmike3608/ulpose && cd ulpose
python3 -m pip install .
ulpose doctor
```

Homebrew's Python refuses `pip install`; use `pipx install .` there. You can also skip the installation and run `python3 -m ulpose` in the cloned folder.

The first use of each image takes a few seconds to a few minutes, because it is downloaded and prepared. Windows takes longest, about two and a half minutes. Everything is kept in `~/.ulpose`.

## Test a project

```sh
ulpose test --os linux                                # the project in this folder
ulpose test --os linux --arch x86_64 -- make check    # with your own command
ulpose test --os windows -- 'app.exe --self-test'
ulpose matrix --os linux,linux/x86_64,windows,macos --report report.md
```

JavaScript, Python, Rust and Go projects need no configuration on Linux and macOS. Installed dependencies are cached until the dependency files change. Windows always needs a command.

To adjust this, add an `ulpose.json` to the project:

```json
{
  "linux": {"image": "node:20", "setup": "npm ci", "test": "npm test"},
  "windows": {"test": "dist\\app.exe --self-test"},
  "macos": {"setup": "", "test": "./dist/app --self-test"}
}
```

Possible settings are `test`, `setup`, `image`, `arch`, `profile`, `net`, `disk_gb` and `real`. An empty `setup` skips the detected one. Only virtual machines have a disk limit, so `disk_gb` is refused for everything except Linux and Windows targets on a Mac.

Setup and test commands run with `set -eo pipefail`: the first part that fails stops the command and fails the test, so `pytest | tail` fails when pytest does. `cmd` on Windows has nothing like it, so parts of a Windows command must be joined with `&&`.

To test in the image that the project's own `Dockerfile` describes, set `"image": "./Dockerfile"` for `linux`, or use `--image ./Dockerfile`. Commands then run as the file's `USER`, in its `WORKDIR` (or `/work`) and with its `ENV`. The detected setup is skipped, and project files that the image lacks are added before the test. ULPOSE builds the image inside an environment, keeps it, and repeats only the steps that a change affects. If a step fails, the result is an error with that step's output, not a failed test.

The build gets the same files as a test: no `.git` folder, nothing that Git ignores and no likely secrets. The last stage counts and must contain a shell; its `ENTRYPOINT` and `CMD` are not used. Build arguments and build secrets are not supported. After `ulpose prune`, the next build downloads the current base image.

## Let an AI agent use it

An agent with a shell, such as Claude Code or Codex, only needs to know the command. Put this in the project's `CLAUDE.md` or `AGENTS.md`:

```text
To test on another operating system, run `ulpose test --os linux -- COMMAND` (or windows, macos) in the project folder. It copies the folder into a fresh environment, so it can follow your edits in the same command. `--image python:3.11-slim` picks a Linux image. The last lines say PASSED or FAILED and how it ran: compatibility-layer is Wine, not real Windows, and native is a sandbox on this Mac.
```

The MCP server costs more tokens, but does more: its 15 tools also create environments that stay, copy files, take screenshots, click, type and save snapshots. It works for agents without a shell, or with a sandboxed one. It can copy files only from and to the folder given with `--root`, while an agent's own shell has the limits you set for it.

```sh
claude mcp add ulpose -- ulpose mcp --root .          # Claude Code
codex mcp add ulpose -- ulpose mcp --root .           # Codex
```

Other agents can start `ulpose mcp --root PROJECT` as an MCP server over stdio.

### What testing costs an agent

Claude Opus 5.5 had to make a small Python project work on Linux as well:

| Setup | Tokens | Cost at API prices | Time | Tested on Linux |
|---|---:|---:|---:|---|
| Without ULPOSE | 109,000 to 114,000 | $0.21 to $0.22 | 34 to 37 s | no |
| `ulpose test` | 96,000 | $0.19 | 42 s | yes |
| MCP server | 152,000 | $0.27 | 43 s | yes |
| MCP server, first version | 304,000 | $0.35 | 73 s | yes |

Compared with the first version, `ulpose test` takes 68% fewer tokens, 47% less money and 42% less time. The MCP server takes 50% fewer tokens, 23% less money and 42% less time.

`ulpose test` needs about as many tokens as not testing at all: the middle run of three used 88,000 either way. These are averages of 3 or 4 runs on one small project, and larger ones were not measured. [Details](docs/BENCHMARKS.md#what-it-costs-an-agent)

## Work in an environment

```sh
ulpose create --name box --image node:lts-slim        # any OCI image; Debian by default
ulpose exec box -- 'node --version'
ulpose push box .                                     # copies this folder to /work
ulpose shell box
ulpose forward box 3000                               # reach its port 3000 from this Mac
ulpose screenshot box screen.png                      # starts a virtual display if needed
ulpose snapshot box my-image                          # reuse it: ulpose create --image my-image
ulpose list                                           # state, memory and disk use
ulpose destroy box
```

- `--profile minimal`, `standard` or `full` limits memory to 256 MB, 2 GB or 4 GB. An environment starts small, grows with what you run in it, and gives the memory back when it shuts down.
- Environments shut down after 15 minutes without use and start again by themselves. Files stay.
- `--no-net` removes the network. `--mount DIR` shares a folder, read-only.
- `ulpose prune` deletes caches. `ulpose COMMAND --help` explains the rest.

From Python:

```python
from ulpose.envs import Env

with Env.create(image="python:3-slim", temp=True) as env:
    env.push(".")
    result = env.run("python -m unittest")
    print(result["exit_code"], result["execution"], result["output"])
```

## Use a real machine

```sh
ulpose remote add pc me@pc.local --os windows --arch x86_64
ulpose test --os windows --real -- 'app.exe --self-test'
```

This uses your own SSH keys and settings. It works with Linux machines. Windows and macOS machines are written for but untested. Commands run with your account there, without any isolation.

## Safety

Virtual machines have their own kernel and see none of your files unless you mount them. The macOS sandbox and containers are weaker, so run code you do not trust on a Linux or Windows target on a Mac.

With the network on, which is the default, an environment can also reach your local network and services on your Mac that listen on all interfaces. The macOS sandbox even reaches those that only your Mac itself can use, such as a local database. [More about security](docs/ARCHITECTURE.md#security)

## Develop

```sh
python3 -m unittest tests.test_unit                   # fast, no environments
python3 -m unittest tests.test_integration            # real environments, a few minutes
ulpose bench
```

## Licence

[MIT](LICENSE). The systems and programs that ULPOSE downloads have their own licences.
