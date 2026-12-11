# blendq

A machine-wide queue for headless Blender runs.

When several AI agents, scripts or people on one machine all start `blender -b` at once, they fight over the GPU and memory: renders crawl, the machine swaps, and sometimes everything falls over. `blendq` sits in front of Blender. Every caller runs `blendq script.py` instead, and blendq makes sure that:

- at most N Blender processes run at once, machine-wide (default 4);
- a job starts only while enough memory is free (and, on NVIDIA, enough VRAM);
- urgent jobs can jump ahead of background ones, without starving them;
- a hung render is killed after a timeout, together with everything it started;
- the output is cut down to what matters: your script's prints, errors, tracebacks and the files written. Blender's own chatter is dropped, which keeps agent transcripts short.

It is one Python file, standard library only, and runs on macOS, Linux and Windows.

## Install

Needs Python 3.9 or newer and Blender.

```sh
pipx install git+https://github.com/Kriflow/blendq
# or
uv tool install git+https://github.com/Kriflow/blendq
```

Check it found Blender and can read memory:

```sh
blendq --status
```

## Usage

```sh
blendq render.py                         # run render.py in Blender, headless
blendq render.py -- --frames 1-10        # everything after -- goes to your script
blendq --status                          # running jobs, waiting jobs, free memory and VRAM
blendq --priority high fix.py            # go ahead of waiting normal and low jobs
blendq --priority low bake_all.py        # background work, runs when nothing else waits
blendq --slots 1 final.py                # only start while no other Blender job runs
blendq --timeout 3600 long_render.py     # allow an hour (default 900 s, 0 for no limit)
blendq --min-free 40 heavy.py            # wait until 40 percent of memory is free
blendq --min-vram-mb 6000 cycles.py      # NVIDIA: wait until 6 GB of VRAM is free
blendq --no-factory-startup addon_job.py # keep your prefs and add-ons
```

Blender is started as:

```
blender -b --factory-startup --python-exit-code 1 -P script.py -- your args
```

Your script reads its own arguments the usual way:

```python
import sys
args = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
```

Example output:

```
$ blendq render.py -- --frames 1-10
rendering frames 1-10
blendq: wrote /renders/shot_0001.png
blendq: wrote ... 8 more ...
blendq: wrote /renders/shot_0010.png
blendq: exit 0, waited 12s, ran 95s
```

While a job waits, one line per change of reason goes to stderr, for example `blendq: waiting (slots full, queue position 2)`.

```
$ blendq --status
running (2):
  slot 0  pid 41210   since 14:02:11  normal  render.py --frames 1-10
  slot 1  pid 41388   since 14:05:40  low     bake_all.py
waiting (1):
  #1      pid 41502   for   31s   high    fix.py
memory free 48% (jobs start at 25%)
```

### Exit codes

| Code | Meaning |
|------|---------|
| 0 | Blender and the script finished cleanly |
| 1 | the script raised an error (Blender's `--python-exit-code 1`) |
| 124 | killed by the timeout |
| 127 | Blender not found |
| 130 | interrupted with Ctrl-C (Blender is killed too) |
| other | Blender's own exit code |

## Settings

Flags win over environment variables.

| Flag | Env | Default | What it does |
|------|-----|---------|--------------|
| `--slots N` | `BLENDQ_SLOTS` | 4 | most Blender processes at once, machine-wide |
| `--min-free P` | `BLENDQ_MIN_FREE` | 25 | start only while P percent of memory is free, 0 turns it off |
| `--min-vram-mb M` | `BLENDQ_MIN_VRAM_MB` | 0 (off) | with `nvidia-smi` present, start only while M MB of VRAM is free on every GPU |
| `--timeout S` | `BLENDQ_TIMEOUT` | 900 | kill the job and its children after S seconds, 0 for none |
| `--priority P` | `BLENDQ_PRIORITY` | normal | `high`, `normal` or `low` |
| `--no-factory-startup` | | off | run without `--factory-startup` |
| | `BLENDQ_BLENDER` | found | path to the Blender executable |
| | `BLENDQ_DIR` | user cache | folder for slot and queue files |
| | `BLENDQ_POLL` | 1 | seconds between queue checks |

Every caller should use the same `--slots` value (set `BLENDQ_SLOTS` once in your shell profile). A caller with a smaller value is simply stricter for its own job.

## How it decides when to start a job

1. The job writes a ticket into the queue folder and holds an OS lock on it.
2. Waiting tickets are ordered by priority, then by arrival. Every 10 minutes of waiting moves a ticket up one level, so a `low` job that has waited 20 minutes ranks with a fresh `high` one. Nothing starves.
3. A job may start when its place in that order is smaller than the number of free slots, so with 2 free slots the first two waiting jobs may start.
4. It must also pass the resource checks: free memory at least `--min-free` percent, and with `--min-vram-mb` set and `nvidia-smi` present, free VRAM at least that much. If the front of the queue is waiting on memory, the jobs behind it wait too; that keeps priority order honest.
5. It takes a slot by locking one of the slot files, writes who it is into it (for `--status`), and runs Blender.

Slots and tickets are plain files with an OS lock on them (`fcntl.flock` on macOS and Linux, `msvcrt.locking` on Windows). The OS drops a lock when its process dies, however it dies, so a crashed or killed job never holds a slot. `--status` only shows files whose lock is really held, and tickets left by dead processes are deleted on the next check.

Free memory is read as:

- **macOS**: the "free percentage" from `memory_pressure`, capped at free swap plus 25 points, because a nearly full swap means the machine is already thrashing.
- **Linux**: `MemAvailable` over `MemTotal` from `/proc/meminfo`.
- **Windows**: `ullAvailPhys` over `ullTotalPhys` from `GlobalMemoryStatusEx`.

If memory cannot be read, the check passes, so a broken reader never blocks the queue.

## Platform notes

**Finding Blender.** In order: `BLENDQ_BLENDER`, then `blender` on `PATH`, then the usual install places:

- macOS: `/Applications/Blender.app/Contents/MacOS/Blender`, `~/Applications/Blender.app/...`
- Windows: `C:\Program Files\Blender Foundation\Blender *\blender.exe` (newest version first), Steam's Blender
- Linux: `/usr/bin/blender`, `/usr/local/bin/blender`, `/snap/bin/blender`, the Flatpak `org.blender.Blender` export (system and user), `/opt/blender*/blender`

**Queue folder.** `~/Library/Caches/blendq` on macOS, `$XDG_CACHE_HOME/blendq` (or `~/.cache/blendq`) on Linux, `%LOCALAPPDATA%\blendq\Cache` on Windows.

**Timeouts.** Blender runs in its own session on macOS and Linux, and in a new process group on Windows. On timeout, Ctrl-C or `kill` of blendq, the whole tree is killed: `killpg` with SIGKILL on macOS and Linux, `taskkill /F /T` on Windows. The timeout is checked against the wall clock every second.

**Apple Silicon.** The GPU shares system memory, so the memory check already covers GPU memory. `--min-vram-mb` does nothing there.

**NVIDIA.** With `nvidia-smi` on `PATH`, `--status` shows free VRAM and `--min-vram-mb` waits for it. The smallest free amount across GPUs counts. AMD and Intel GPUs have no VRAM check yet; use `--slots` and `--min-free`.

## The name

`blendq` is short for "Blender queue". It has nothing to do with Google BigQuery's `bq` command line tool. If you used a private script called `bq` for this before, see the FAQ.

## FAQ

**Why not just run one Blender at a time?**
For heavy GPU renders that is often right: two big renders at once are usually slower than one after the other. Use `--slots 1` for those. Many agent jobs are small (build a scene, save a .blend, render one still), and those run fine side by side, which is what the default of 4 is for.

**Does it work across users or containers?**
It works for every process that sees the same queue folder. For several users, point `BLENDQ_DIR` at a shared folder everyone can write to.

**A job is stuck "waiting" forever.**
Run `blendq --status`. If memory is the reason, lower `--min-free` or close something. If slots are full, the running jobs are listed with their pid.

**Can I keep calling it `bq`?**
Yes, add an alias: `alias bq=blendq` in your shell profile, or a link: `ln -s "$(command -v blendq)" ~/.local/bin/bq`.

**My script needs add-ons or user preferences.**
Use `--no-factory-startup`.

**Can I see Blender's full output?**
Run Blender directly for that. blendq keeps the last 60 filtered lines plus a list of files written, because that is what agents and logs need.

## Development

```sh
python -m unittest discover -s tests -v
```

The tests do not need Blender: `tests/fake_blender.py` stands in for it through `BLENDQ_BLENDER`. CI runs them on Ubuntu, macOS and Windows.

See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md). MIT licensed.
