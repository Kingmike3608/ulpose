# Architecture

ULPOSE gives each test its own small, disposable environment, and always says how that environment was made. This page explains the design, what was tried, and what does not work. Measurements are in [BENCHMARKS.md](BENCHMARKS.md).

Everything here was built and tested on one machine: a MacBook Air with an M3, 8 GB of memory and macOS 15.5.

## What can run where

"Works" means the integration tests ran it. Nothing else is claimed to work.

| Host | Target | How | Status |
|---|---|---|---|
| Mac, Apple silicon | Linux arm64 | microVM | Works |
| | Linux x86_64 | microVM, programs translated by Rosetta | Works |
| | Windows x86_64 | Wine in the Linux x86_64 microVM | Works for 64-bit programs. Not real Windows |
| | macOS arm64 | sandboxed processes on the Mac itself | Works. Not a clean installation |
| | macOS x86_64 | the same, translated by Rosetta | Works |
| | Windows, real | virtual machine | Not built: needs a licence, 64 GB of disk and 4 GB of memory |
| | macOS, clean | virtual machine | Not built: needs about 40 GB of disk |
| Linux | Linux, same CPU type | Podman or Docker | Works, tested as root on arm64 Debian 13 |
| | Linux, other CPU type | emulation with QEMU | Not built |
| | Windows x86_64 | Wine in a container, on an x86_64 host | Written, never run |
| | Windows, real | virtual machine on KVM | Not built |
| | macOS | none | Apple's licence allows macOS VMs only on Apple hardware |
| Windows | any | Docker Desktop | Written, never run. Expect it to need work |
| Mac, Intel | Linux, Windows | none | Not built |
| Any | a real machine | SSH | Works for Linux. Written for macOS and Windows machines, never run |

`ulpose doctor` prints the part of this table that applies to your machine, with what is missing.

## Components

```mermaid
flowchart TB
    cli["Command line<br/>cli.py"] --> project
    agents["AI agents<br/>mcp.py, over stdio"] --> project
    cli --> env
    agents --> env
    project["Project runner<br/>project.py<br/>detects tests, builds reports"] --> env
    env["Lifecycle, commands, files, graphics<br/>envs.py"] --> select["Selection engine<br/>host.py"]
    env --> images["Images and caches<br/>images.py"]
    env --> microvm["MicroVM"] & native["Native<br/>macOS sandbox"] & container["Container<br/>Podman, Docker"] & remote["Remote<br/>SSH"]
    microvm --> helper["ulpose-vmm<br/>Swift, one process per VM"]
    helper --> vz["Virtualization.framework"]
    vz --> guest["Linux kernel and guest scripts<br/>guest/"]
    guest -. "x86_64 only" .-> rosetta["Rosetta"] -.-> wine["Wine, for Windows"]
```

- **Selection engine.** `host.routes()` lists every way to run a target on this machine, lightest first, each with what is missing or what the result does not prove. `host.select()` takes the first that is ready.
- **Backends.** A backend starts, stops and runs a shell script. Commands, timeouts, file copies, graphics and reports are written once on top of that, in the `Env` class. To add one, subclass `Env`, add it to `BACKENDS`, and add its route to `host.routes()`.
- **No dependencies.** The package uses only Python's standard library, plus one Swift file that Apple's compiler builds on first use.

## How a microVM starts

1. The root disk is an APFS clone of the image, so creating it takes no time and no space.
2. `ulpose-vmm` boots an Alpine kernel directly, without firmware or a boot loader. A small initial RAM disk mounts the root disk and a read-only tools disk.
3. The guest runs no init system. One shell script starts an SSH server that can be reached only through a virtual socket. On the Mac that is a Unix socket in a private folder, so no network is involved and nothing listens on a port.
4. Every command gets its own control group in the guest, which measures it and lets a timeout end everything it started.
5. Hardware addresses are used again and again. macOS has 253 network addresses for virtual machines and reserves one for about an hour for each hardware address it sees, so a new one every time would run out after 253 environments in an hour.

Images come from any OCI registry, such as Docker Hub. A throwaway VM unpacks the layers onto a disk, because a Mac cannot write ext4 and needs no root rights this way. When an environment stops or is saved as an image, the space of deleted files goes back to the Mac. That halved the Windows image, from 2 GB to 1 GB.

## Images from a Dockerfile

With `"image": "./Dockerfile"`, [Buildah](https://buildah.io) builds the image inside a temporary environment, from the same files that a test gets. The result is saved like any other image. When a project file has changed, Buildah runs again and repeats only the steps that are affected.

- **Linux hosts do the same, instead of calling `podman build` or `docker build`.** Those work on the host itself, where a Dockerfile reaches more than a container does. In tests, Podman let it read another image of the user, an archive in the host's file system and a service on the host's `127.0.0.1`. Docker let it read the service.
- **In a container, Buildah needs more rights than a test.** It mounts file systems in a user namespace of its own, which AppArmor and Docker's filter for system calls forbid. So the builder runs without AppArmor and SELinux, and under Docker with a filter that also permits these calls. It gets no additional capabilities. Ubuntu lets only programs with an AppArmor profile do this, but its profile for `/usr/bin/buildah` also applies in the container. This was tested on Debian and Ubuntu, but not with SELinux.
- **A build step cannot run 32-bit programs** on a Mac, nor with Docker on an x86_64 host.
- **The layers are kept for each project folder,** unless they exceed 4 GB. A hostile version of a project can therefore influence later builds of the same project, but not those of others. `ulpose prune` deletes them.

## Memory

Memory that a guest has touched never returns to macOS while the VM runs. Apple's balloon device does not change that. So the aim is that a guest touches as little as possible, and that idle environments shut down.

- **Cached files are trimmed to 256 MB after each command.** Linux keeps every file it has read, in fresh memory for as long as there is some. Six commands that each copied and searched a Go installation took 2038 MB of the Mac without trimming and 1048 MB with it, at the same speed.
- **Memory is not zeroed when it is allocated** (`init_on_alloc=0`), which saves 18 MB in an idle guest.
- **Commands share a budget 64 MB below the total.** In a 256 MB guest, a program that ate all memory left the kernel reloading its own code for seconds, and nothing could reach the guest to stop the program. With the budget it is killed within 0.3 s.
- **Idle environments shut down, they are not suspended.** A resumed VM occupies its full memory limit, a fresh start does not, and it takes only 0.6 seconds. Suspending is there for when processes must survive.
- **About half of an idle guest is the Linux kernel itself.** Much less than what is listed in the benchmarks would need a different kernel build.

| Profile | Memory limit | CPUs |
|---|---:|---:|
| `minimal` | 256 MB | 1 |
| `standard` | 2 GB | 2 |
| `full` | 4 GB, at most half of the Mac's | 4 |

Tried and rejected, because each made ordinary work too slow or unreliable. Times and sizes are single runs.

| Idea | Result |
|---|---|
| Hold back 1.5 of 2 GB with the balloon until a program needs it | A Go build ended at 500 MB instead of 590 MB. But a program that filled 900 MB took 13.6 s instead of 2.0 s, since the kernel empties the balloon only once memory has run out |
| Limit the file cache while a command runs (`memory.high`) | Copying 9,000 files took 8.0 s instead of 4.2 s |
| Kill programs earlier when memory gets short (`min_ttl_ms`) | Also killed harmless programs |

## Windows

Windows programs run under Wine 10 in the x86_64 Linux VM, and Rosetta translates both. That needs no Windows licence, but it tests Wine, not Windows. Every result says so, and `--real` refuses it.

- **Rosetta aborts on an instruction that Wine uses** to reload two segment registers after a signal. That killed every program that catches an access violation or pauses a thread, such as anything written in Go. The setup script replaces those four bytes with a no-op of the same length in the local copy. 64-bit code does not use these registers.
- **32-bit programs cannot run,** because Rosetta does not translate 32-bit code.
- **Wine starts without its USB, input device and Bluetooth drivers,** and starts the event log and plug-and-play services only when a program asks. In a fresh environment that took 405 MB instead of 491 MB.
- Commands go through a batch file, since Wine passes quotes to `cmd` in a way that `cmd` misreads. Characters outside code page 437 are refused in commands. They work in files.
- Exit codes keep all 32 bits, so a crash shows as `3221225477` (`0xC0000005`), as on Windows.

Go, Python and hand-written test programs ran correctly. Drivers, installers that need services, .NET and Visual Studio were not tried.

## macOS

Processes run on your own Mac in Apple's sandbox. They can write only inside the environment, and cannot read your home folder, other drives or temporary files, apart from command line tools in your `PATH`. This is quick, but it is your macOS version with your tools installed, so it cannot show what is missing on a clean Mac.

## Technologies considered

| Technology | Decision |
|---|---|
| Virtualization.framework | Used. Part of macOS, boots Linux directly, and offers virtual sockets, Rosetta and suspend |
| Hypervisor.framework | Not used. It would mean writing a virtual machine monitor, to save part of a small overhead |
| Rosetta 2 | Used for x86_64. [Apple calls macOS 27 the final release to support it](https://developer.apple.com/news/?id=w5ngl9k2) for most Mac apps, and does not mention Linux VMs there. x86_64 Linux and Windows targets may stop working after that |
| Rosetta's translation cache | Not used. It made a Go build faster (7.9 s instead of 18.6 s), but it translates whole programs before their first start: 11.2 s and 1.9 GB for Node, instead of 0.7 s and 265 MB |
| Wine | Used inside the VM. On the Mac itself it would share your files, and Homebrew's [Wine cask is disabled](https://formulae.brew.sh/cask/wine-stable) |
| Docker, Podman, containerd | Used on Linux hosts through Podman or Docker. On a Mac they need a Linux VM anyway |
| Namespaces, cgroups | Control groups are used for every command. Namespaces come with the containers |
| Snapshots, copy-on-write | Used everywhere, as APFS clones |
| Firecracker | Not used. It [needs Linux with KVM](https://github.com/firecracker-microvm/firecracker), so it cannot run on macOS. It would be the natural stronger option for Linux hosts |
| QEMU, KVM | Not built. The way to other CPU types and to Windows VMs on Linux hosts. On an M3 or later, `--nested` offers KVM inside an environment |
| WSL2, Hyper-V | Not built. They need a Windows machine to develop and test on |
| Darling | Not used. It runs [many console programs but has only basic support for graphical ones](https://en.wikipedia.org/wiki/Darling_(software)), so passing there would say little about macOS |
| Apple's `container` tool | The same idea, one VM per container. It is made for macOS 26, and this Mac has 15.5 |

The kernel is pinned to Alpine 3.22's 6.12 series. With Linux 7.3, the Rosetta in macOS 15.5 refuses to start any program.

## Security

Treat every environment as hostile. What that is worth depends on the backend.

| | microVM | macOS sandbox | Container | SSH remote |
|---|---|---|---|---|
| Separate kernel | yes | no | no | separate machine |
| Reads your files | only a folder you mount | system files and tools in `PATH` | only a folder you mount | none of this Mac's |
| Memory, CPU and process limits | yes | no | yes | no |
| Network switch | yes | yes | yes | no |

- **Run code you distrust in a microVM.** The macOS sandbox and containers share your kernel. A remote gives commands your full account on that machine.
- **Network.** It is on by default, because installing packages needs it. An environment can then reach the internet, your local network, and services on your Mac that listen on all interfaces. It cannot reach services bound to `127.0.0.1`, or other environments. `--no-net` removes the network device.
- **Files going in.** `push` follows `.gitignore` and holds back likely secrets such as `.env` and private keys, and names what it held back. A mounted folder is shared as it is.
- **Files coming out.** The archive comes from the guest, so only what was asked for is accepted: no other paths, no links that lead elsewhere, no devices, and at most 4 GB.
- **`--mount DIR:rw` trusts the guest with that folder,** including Git hooks and build scripts that you may run later. Mounts are read-only unless you add `:rw`.
- **Project settings.** `ulpose.json` belongs to the project, so it cannot mount folders or choose a remote machine. A `Dockerfile` runs only [inside an environment](#images-from-a-dockerfile).
- **Secrets.** Your environment variables are not passed on unless you name them. Their values never appear in process lists or in the audit log. Commands do, so keep secrets out of those.
- **Agents.** The MCP server copies files only from and to the folder given with `--root`.
- **Audit log.** `~/.ulpose/audit.jsonl` records each command, copy, start and removal.
- **Images** are checked against the digest that the registry gives. Whether to trust their publisher is up to you. Reports include the digest.

## Licences

- ULPOSE contains no third-party code. On first use it downloads Alpine Linux, the images you ask for, and Debian's Wine packages, each under its own licence. The change to Wine is made on your machine.
- Windows is not included, and Wine needs no Windows licence. A real Windows VM would need one.
- Apple's licence for macOS allows [up to two extra copies in virtual machines](https://www.apple.com/legal/sla/docs/macOSTahoe.pdf) on a Mac you own or control, for purposes that include development and testing. A macOS VM backend would have to respect that limit.

## Where the plan stands

| Phase | State |
|---|---|
| 1. Foundation | Done: detection, selection, lifecycle, command line, benchmarks |
| 2. Linux | Done: images, copy-on-write disks, caching, snapshots, both CPU types |
| 3. Windows | Compatibility layer done. A real Windows VM is not built |
| 4. macOS | Sandbox done. A clean macOS VM is not built |
| 5. AI agents | Done over MCP, checked with the official Python client. There is no REST API, because MCP and the command line cover the same uses |
| 6. Graphics | Screenshots, mouse, keyboard and window titles work on Linux and Wine. No recording, and not on macOS |
| 7. Optimisation | Memory and startup done. Next steps would be a smaller kernel and a Firecracker backend for Linux hosts |
