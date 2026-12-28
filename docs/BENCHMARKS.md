# Benchmarks

Measured with `ulpose bench` on 2026-12-22, on a MacBook Air with an Apple M3, 8 GB of memory and macOS 15.5. All of it comes from this one machine, so run `ulpose bench` to see yours. It takes about five minutes.

Compared with a conventional Debian VM on the same hypervisor, an environment with the same Debian runs its first command 3.6 times sooner (0.59 s instead of 2.14 s) and uses 50 % less memory when idle (122 MB instead of 243 MB).

## Startup, memory and disk

Times are medians of 3 runs, in milliseconds.

| Environment | create | create to first command | command | idle memory MB | disk MB | idle CPU % | stop | start to first command | suspend | resume to first command |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Linux arm64, Alpine, minimal | 30 | 555 | 9.3 | 78 | 0.1 | 0.4 | 287 | 531 | 217 | 314 |
| Linux arm64, Debian, standard | 43 | 593 | 9.1 | 122 | 0.1 | 0.4 | 288 | 595 | 1681 | 1086 |
| Linux x86_64 (Rosetta), Debian | 28 | 668 | 43 | 126 | 0.1 | 0.6 | 290 | 690 | 1335 | 820 |
| Windows x86_64 (Wine) | 35 | 2930 | 519 | 440 | 1.6 | 1.2 | 326 | 2608 | 1737 | 1586 |
| macOS sandbox | 14 | 45 | 25 | - | 0 | - | - | - | - | - |
| Conventional Debian VM, for comparison | 27 | 2144 | 6.6 | 243 | 8.5 | 1.2 | 890 | 1734 | 1268 | 877 |
| Container, Alpine (inside a Linux environment) | 436 | 536 | 97 | 0.6 | - | - | 74 | 135 | - | - |

- **create to first command** starts with nothing but the downloaded image, and ends when the first command has finished.
- **command** is the time for one more command that does nothing.
- **idle memory** is what macOS counts for the virtual machine and its helper process a few seconds after the first commands. The macOS sandbox runs nothing while idle.
- **disk** is what the environment adds to its image.
- **suspend** keeps programs running where they were. After resuming, a virtual machine uses all of its memory limit. Both times depend on how busy the SSD is: five more runs of the Debian environment gave medians of 1.1 and 0.7 seconds.
- **Conventional Debian VM** has its own kernel, systemd and OpenSSH, as a normal installation would. It uses the same hypervisor, and starts from a copy-on-write disk as well.
- **Container** ran in Podman inside a Linux environment, because a Mac needs a VM for containers anyway. Its memory leaves out Podman and that VM, so do not compare it with the others. It was measured again on 2026-12-24, after idle containers had learned to shut down: 0.6 MB instead of 0.3 MB, while the times stayed the same.

## Speed of programs

The same Go program for every target. Times are medians of 5 runs, in milliseconds. Measured again on 2026-12-25, when 32-bit programs were added.

| Where | allocate | compute | disk | spawn | peak MB | peak MB on this Mac |
|---|---:|---:|---:|---:|---:|---:|
| this Mac, no environment | 117 | 246 | 232 | 99 | - | - |
| macOS sandbox | 115 | 246 | 160 | 99 | - | - |
| Linux arm64 | 141 | 247 | 193 | 19 | 279 | 603 |
| Linux x86_64 (Rosetta) | 194 | 248 | 193 | 774 | 285 | 649 |
| Windows x86_64 (Wine and Rosetta) | 213 | 254 | 232 | 4250 | 362 | 857 |
| Windows, 32-bit (Wine and QEMU) | 1072 | 819 | 272 | 8050 | 376 | 858 |

`allocate` creates 1.5 million small objects. `compute` multiplies matrices and hashes. `disk` writes 200 MB, waits until it is stored, and reads it back. `spawn` starts 50 processes one after the other.

Calculations of 64-bit programs run at nearly full speed everywhere. Creating many objects takes them 1.2 to 1.8 times as long as on the Mac itself. In 32-bit programs, calculations take 3 times and creating objects 5 times as long as in 64-bit ones. Starting processes is slow under Rosetta and very slow under Wine, so test suites that start many small programs take longest there.

## Size of images

In MB, stored once and shared by all environments that use them: Alpine 16 · Debian 113 · Debian for x86_64 92 · Python 166 · Node 292 · Go 314 · Windows, with Wine 1687.

## What it costs an agent

Claude Opus 5.5, in Claude Code 2.1.333, had to make a small Python project with 15 tests work on Linux as well. Averages of 3 runs, or 4 in the first row. After every run, all 15 tests passed on Linux and macOS.

| Setup | Tokens | Cost at API prices | Time | Round trips | Tested on Linux |
|---|---:|---:|---:|---:|---|
| Sandboxed shell, without ULPOSE | 109,000 | $0.22 | 34 s | 4.3 | never |
| Sandboxed shell, first version of the MCP server | 304,000 | $0.35 | 73 s | 12.3 | always |
| Sandboxed shell, MCP server | 152,000 | $0.27 | 43 s | 5.7 | always |
| Normal shell, without ULPOSE | 114,000 | $0.21 | 37 s | 5.3 | never |
| Normal shell, `ulpose test` | 96,000 | $0.19 | 42 s | 4.3 | always |

The last two rows cost the same in practice: the middle run used 88,000 tokens in both, and one run of each took longer. Some times include downloading a Linux image once, about 20 seconds.

Claude reads everything again on every round trip, so the number of round trips decides the cost. The first version of the MCP server needed so many because Claude had to look up its tools and was told to ask what the machine can do first. Now the one tool for testing is there from the start.

Having ULPOSE around costs something even when it is not used: about 650 tokens in every round trip for the MCP server, and 110 for the text in the README.

## Not measured

Firecracker, WSL2, Hyper-V and Apple's `container` tool need another machine or a newer macOS. There are no numbers for them here, because numbers from other people's machines would not be comparable.
