# Native macOS worker — verification notes (2026-12-17)

`dispatch-agent --backend native` lets a Mac run jobs directly (no Docker). The scheduler routes
`needs:["darwin"]` to hosts labelled `darwin`/`macos`; `where=auto` falls back to local execution when no
eligible macOS host is available, while `where=remote` queues.

## What was verified

- A **x86_64 macOS 26.7.4** VM (12 vCPU, 20 GiB RAM) with Python 3.13.9, Command Line Tools
  (`clang`/`git`/`make`), Rust 1.100.1 and static ffmpeg 6.1.1.
- A native macOS worker was registered; `needs:["darwin"]` jobs synced, leased and finished on it:
  `uname -s` → `Darwin`, `sw_vers -productVersion` → `26.7.4`, exit 0, including after VM reboot.
- Cache entries become symlinks into `cache_root`; finished workspaces are removed; timeout/cancel kills
  the job process group; artifacts upload through the same endpoint as Docker jobs.

## Findings / limits

- The native backend needs only **Python 3.9+**. Project toolchains are not installed by dispatch: install
  Rust, ffmpeg, Xcode, etc. on the Mac itself. `image`, `cpus` and `memory_mb` are accepted but **not enforced**
  by the native backend; there is no container isolation, so use only trusted jobs on a dedicated Mac.
- **x86_64 vs arm64 matters.** A macOS VM on an x86_64 virtualization host cannot become Apple Silicon.
  On Intel macOS, arm64-only prebuilt dependencies (for example ONNX Runtime packages) may have no wheel
  and fail with `no prebuilt binaries available for target x86_64-apple-darwin`; use Apple Silicon or build
  the native dependency from source.
- Full **Xcode** is separate from Command Line Tools. CLT provides `clang`, `git`, `make` and the macOS SDK
  frameworks, but `xcodebuild`/iOS requires an Apple-ID Xcode 26.x install on Intel (or current Xcode on
  Apple Silicon). Xcode 27.x no longer runs on Intel Macs.
- No GPU passthrough means no Metal acceleration; eframe/wgpu UI smoke tests are unreliable on a VM.
- The backend and scheduler support remain available for any future macOS worker.

## Config reminder

```json
{
  "schema": 2,
  "needs": ["darwin"],
  "host": "mac-runner",
  "where": "remote",
  "cmd": ["sh", "-c", "uname -s; sw_vers -productVersion"],
  "timeout_s": 120
}
```

Register with `dispatch host-add mac-runner --labels darwin,macos --ssh-host user@mac ...`, then start
`dispatch-agent --backend native --labels darwin,macos ...` on the Mac.
