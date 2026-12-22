# ULPOSE

Light, disposable environments for testing software on another operating system, for developers and AI coding agents.

**Status: in development.** It runs on Apple silicon Macs, and so far has been tried only on one M3 with macOS 15.5.

| Target | How it runs |
|---|---|
| Linux, arm64 | One small virtual machine per environment |
| Linux, x86_64 | The same, with programs translated by Rosetta |
| Windows, x86_64 | Wine inside a Linux virtual machine. This is not real Windows |
| macOS | Sandboxed processes on your own Mac. This is not a clean macOS installation |

Virtual machines running real Windows or macOS are not built. Linux hosts (containers) and remote machines over SSH have code, but it is untested.

## Try it

You need Apple's command line tools (`xcode-select --install`) and Python 3.12 or later. There is nothing else to install.

```sh
python3 -m ulpose doctor                      # what this machine can run, and how
python3 -m ulpose create --os linux --name box
python3 -m ulpose exec box -- 'uname -a'
python3 -m ulpose destroy box
```

`python3 -m ulpose mcp --root PROJECT` offers the same features to AI agents over the Model Context Protocol.

Images, keys and environments are kept in `~/.ulpose`.
