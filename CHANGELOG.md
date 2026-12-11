# Changelog

## 0.1.0 (2026-12-11)

First public release.

- Machine-wide slots (`--slots`, `BLENDQ_SLOTS`, default 4) using OS file locks on macOS, Linux and Windows. A crashed job's lock is released by the OS, so a dead process never blocks the queue.
- Memory gate (`--min-free`, `BLENDQ_MIN_FREE`, default 25 percent free) read per OS.
- Optional VRAM gate for NVIDIA GPUs (`--min-vram-mb`, `BLENDQ_MIN_VRAM_MB`).
- Priorities (`--priority high|normal|low`) with aging, so low jobs still run.
- Per-job timeout (`--timeout`, `BLENDQ_TIMEOUT`, default 900 s) that kills Blender and every process it started. Exit code 124 on timeout.
- Filtered output: the script's own prints, errors, tracebacks and the files written.
- Script errors give a non-zero exit code (`--python-exit-code 1`).
- `--status` lists running jobs, the waiting queue, free memory and free VRAM.
- `--no-factory-startup` keeps user prefs and add-ons.
