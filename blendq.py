#!/usr/bin/env python3
"""blendq: a machine-wide queue for headless Blender runs.

Many agents or scripts on one machine can each call `blendq script.py` and the
GPU and memory are shared: at most N Blender processes run at once, a job only
starts while enough memory (and optionally VRAM) is free, hung renders are
killed, and Blender's chatter is filtered down to what matters.

Pure standard library, Python 3.9+, macOS, Linux and Windows.
"""
import argparse
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

__version__ = "0.1.0"

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
if IS_WIN:
    import ctypes
    import msvcrt
else:
    import fcntl

PRIORITIES = {"high": 0, "normal": 1, "low": 2}
AGE_SECONDS = 600       # a waiting job climbs one priority level per 10 minutes, so low jobs never starve
LOCK_OFFSET = 1 << 30   # Windows locks byte ranges: lock one byte far past the metadata so readers never block
TIMEOUT_EXIT = 124      # same code as coreutils `timeout`
TAIL = 60               # filtered lines printed at the end

NOISE = re.compile(
    r"^(Fra:|Saved: |Time: |Blender |Read |Info: |Reloading|\s*$|Color management|Warning: .*(unsupported|color)|"
    r"\d\d:\d\d\.\d+ |.*INFO:|Append |Created |Rendering|Compiling|Loading|Updating|Synchroniz|Sample |Remaining|Denois)")
SAVED = re.compile(r"""^(?:\d\d:\d\d\.\d+\s+\S+\s+\|\s*)?(?:Saved:|Info: Saved(?: as)?)\s+['"]?([^'"]+?)['"]?\s*$""")


def env_num(name, default, kind=int):
    v = os.environ.get(name, "").strip()
    return kind(v) if v else default


# ---------------------------------------------------------------- places

def cache_dir():
    """Per-user cache folder where slot and queue files live (BLENDQ_DIR overrides)."""
    d = os.environ.get("BLENDQ_DIR")
    if not d:
        if IS_WIN:
            d = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local"), "blendq", "Cache")
        elif IS_MAC:
            d = os.path.expanduser("~/Library/Caches/blendq")
        else:
            d = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "blendq")
    os.makedirs(d, exist_ok=True)
    return d


def _version_key(path):
    return [int(n) for n in re.findall(r"\d+", path)]


def find_blender():
    """BLENDQ_BLENDER, then `blender` on PATH, then the usual install places for this OS."""
    env = os.environ.get("BLENDQ_BLENDER")
    if env:
        return env
    on_path = shutil.which("blender")
    if on_path:
        return on_path
    if IS_WIN:
        roots = [os.environ.get(k) for k in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)")]
        found = []
        for r in filter(None, roots):
            found += glob.glob(os.path.join(r, "Blender Foundation", "Blender*", "blender.exe"))
            found += glob.glob(os.path.join(r, "Steam", "steamapps", "common", "Blender", "blender.exe"))
        found.sort(key=_version_key, reverse=True)
        candidates = found
    elif IS_MAC:
        candidates = ["/Applications/Blender.app/Contents/MacOS/Blender",
                      os.path.expanduser("~/Applications/Blender.app/Contents/MacOS/Blender")]
    else:
        candidates = ["/usr/bin/blender", "/usr/local/bin/blender", "/snap/bin/blender",
                      "/var/lib/flatpak/exports/bin/org.blender.Blender",
                      os.path.expanduser("~/.local/share/flatpak/exports/bin/org.blender.Blender")]
        candidates += sorted(glob.glob("/opt/blender*/blender"), key=_version_key, reverse=True)
    return next((c for c in candidates if os.path.isfile(c)), None)


# ---------------------------------------------------------------- memory and VRAM

def parse_memory_pressure(text):
    m = re.search(r"free percentage:\s*(\d+)%", text)
    return int(m.group(1)) if m else None


def parse_swapusage(text):
    """Percent of swap free from `sysctl -n vm.swapusage`; 100 when there is no swap."""
    mb = {}
    for key in ("total", "used"):
        m = re.search(key + r"\s*=\s*([\d.]+)([MG])", text)
        if not m:
            return 100
        mb[key] = float(m.group(1)) * (1024 if m.group(2) == "G" else 1)
    return 100 if mb["total"] == 0 else 100 * (mb["total"] - mb["used"]) / mb["total"]


def parse_meminfo(text):
    vals = dict(re.findall(r"^(\w+):\s+(\d+)", text, re.M))
    total, avail = int(vals.get("MemTotal", 0)), vals.get("MemAvailable")
    if not total or avail is None:
        return None
    return int(100 * int(avail) / total)


def parse_nvidia_smi(text):
    """Smallest free VRAM in MB across GPUs, from `nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits`."""
    nums = [int(x) for x in re.findall(r"^\s*(\d+)\s*$", text, re.M)]
    return min(nums) if nums else None


def _run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout


def _windows_free_pct():
    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
    st = MEMORYSTATUSEX()
    st.dwLength = ctypes.sizeof(st)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)) or not st.ullTotalPhys:
        return None
    return int(100 * st.ullAvailPhys / st.ullTotalPhys)


def free_pct():
    """Percent of system memory really free. Unknown counts as 100 so a broken reader never blocks the queue."""
    try:
        if IS_WIN:
            pct = _windows_free_pct()
        elif IS_MAC:
            pct = parse_memory_pressure(_run(["memory_pressure"]))
            if pct is not None:  # a nearly full swap means the machine is already thrashing
                pct = min(pct, int(max(parse_swapusage(_run(["sysctl", "-n", "vm.swapusage"])), 0) + 25))
        else:
            with open("/proc/meminfo") as f:
                pct = parse_meminfo(f.read())
    except Exception:
        pct = None
    return 100 if pct is None else pct


def free_vram_mb():
    """Smallest free VRAM across NVIDIA GPUs, or None when nvidia-smi is not there."""
    smi = shutil.which("nvidia-smi")
    if not smi:
        return None
    try:
        return parse_nvidia_smi(_run([smi, "--query-gpu=memory.free", "--format=csv,noheader,nounits"]))
    except Exception:
        return None


# ---------------------------------------------------------------- locks

class LockFile:
    """A file with an OS lock on it plus JSON metadata others can read.
    The OS drops the lock when its holder dies, so a crashed job never blocks anyone."""

    def __init__(self, path):
        self.path = path
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
        self.locked = False

    def try_lock(self):
        try:
            if IS_WIN:
                os.lseek(self.fd, LOCK_OFFSET, 0)
                msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.locked = True
        except OSError:
            pass
        return self.locked

    def write(self, data):
        os.ftruncate(self.fd, 0)
        os.lseek(self.fd, 0, 0)
        os.write(self.fd, json.dumps(data).encode())

    def close(self):
        if self.locked:
            if IS_WIN:
                os.lseek(self.fd, LOCK_OFFSET, 0)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            self.locked = False
        os.close(self.fd)


def read_meta(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.loads(f.read() or "null")
    except (OSError, ValueError):
        return None


def is_held(path):
    """True while a live process holds the lock on path."""
    try:
        lf = LockFile(path)
    except OSError:
        return False
    free = lf.try_lock()
    lf.close()
    return not free


def slot_path(d, i):
    return os.path.join(d, "slot%d.lock" % i)


def running_jobs(d):
    jobs = []
    for p in glob.glob(os.path.join(d, "slot*.lock")):
        if is_held(p):
            meta = read_meta(p)
            if meta:
                jobs.append(meta)
    return sorted(jobs, key=lambda j: j["slot"])


def waiting_jobs(d):
    """Live queue tickets as (path, meta). Tickets whose owner died are deleted."""
    out = []
    for p in glob.glob(os.path.join(d, "wait-*.lock")):
        meta = read_meta(p)
        if is_held(p):
            if meta:
                out.append((p, meta))
        elif meta or time.time() - os.path.getmtime(p) > 60:  # an empty unlocked ticket may be mid-creation
            try:
                os.remove(p)
            except OSError:
                pass
    return out


def queue_key(meta, now):
    """Sort key: priority level minus one level per AGE_SECONDS waited, then arrival."""
    return (PRIORITIES.get(meta.get("priority"), 1) - (now - meta["queued"]) / AGE_SECONDS, meta["queued"])


def queue_order(tickets, now):
    return sorted(tickets, key=lambda t: queue_key(t[1], now))


# ---------------------------------------------------------------- running

def kill_tree(p):
    """Kill Blender and everything it started (it runs in its own process group or session)."""
    if IS_WIN:
        if p.poll() is None:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
    else:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def filter_output(lines):
    """Keep the script's own prints, errors and tracebacks; collect files written; drop Blender's chatter."""
    kept, written, tb = [], [], False
    for line in lines:
        s = line.rstrip("\r\n")
        m = SAVED.match(s)
        if m:
            written.append(m.group(1))
        elif "Traceback" in s or "Error" in s or tb:
            tb = tb or "Traceback" in s
            kept.append(s)
            if tb and not s.startswith(" ") and "Traceback" not in s:
                tb = False
        elif not NOISE.match(s):
            kept.append(s)
    return kept, written


def check_resources(opts):
    """None when a job may start, else the reason it has to wait."""
    if opts.min_free > 0:
        pct = free_pct()
        if pct < opts.min_free:
            return "memory %d%% free, need %d%%" % (pct, opts.min_free)
    if opts.min_vram_mb > 0:
        mb = free_vram_mb()
        if mb is not None and mb < opts.min_vram_mb:
            return "VRAM %d MB free, need %d MB" % (mb, opts.min_vram_mb)
    return None


def wait_for_slot(opts, d, script, script_args):
    """Queue up, then take a slot once this job is near enough the front and resources allow."""
    poll = env_num("BLENDQ_POLL", 1.0, float)
    ticket = LockFile(os.path.join(d, "wait-%d-%s.lock" % (os.getpid(), os.urandom(4).hex())))
    ticket.try_lock()
    ticket.write({"pid": os.getpid(), "priority": opts.priority, "script": script,
                  "args": script_args, "queued": time.time()})
    last = None
    try:
        while True:
            order = [p for p, _ in queue_order(waiting_jobs(d), time.time())]
            pos = order.index(ticket.path) if ticket.path in order else 0
            free = [i for i in range(opts.slots) if not is_held(slot_path(d, i))]
            reason = "slots full" if pos >= len(free) else check_resources(opts)
            if reason is None:
                for i in free:
                    lf = LockFile(slot_path(d, i))
                    if lf.try_lock():
                        return i, lf
                    lf.close()
                reason = "slots full"
            if reason != last:
                print("blendq: waiting (%s, queue position %d)" % (reason, pos + 1), file=sys.stderr, flush=True)
                last = reason
            time.sleep(poll)
    finally:
        ticket.close()
        try:
            os.remove(ticket.path)
        except OSError:
            pass


def run(opts, script, script_args):
    blender = find_blender()
    if not blender:
        print("blendq: Blender not found. Put it on PATH or set BLENDQ_BLENDER to its executable.", file=sys.stderr)
        return 127
    d = cache_dir()
    t0 = time.time()
    slot, lock = wait_for_slot(opts, d, script, script_args)
    waited = time.time() - t0
    cmd = [blender, "-b"] + ([] if opts.no_factory_startup else ["--factory-startup"])
    cmd += ["--python-exit-code", "1", "-P", script] + script_args
    kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WIN else {"start_new_session": True}
    t1 = time.time()
    timed_out = threading.Event()
    stop = threading.Event()
    p = None
    try:
        lock.write({"slot": slot, "pid": os.getpid(), "started": t1, "script": script,
                    "args": script_args, "priority": opts.priority})
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             encoding="utf-8", errors="replace", bufsize=1, **kw)

        def watch():  # wall clock checked often: a plain Timer can undercount when the machine sleeps
            while not stop.wait(1):
                if opts.timeout and time.time() - t1 > opts.timeout:
                    timed_out.set()
                    kill_tree(p)
                    return
        threading.Thread(target=watch, daemon=True).start()
        kept, written = filter_output(p.stdout)
        p.wait()
    finally:
        stop.set()
        if p is not None and p.poll() is None:
            kill_tree(p)
        lock.close()
    for s in kept[-TAIL:]:
        print(s)
    if written:
        shown = written if len(written) <= 5 else [written[0], "... %d more ..." % (len(written) - 2), written[-1]]
        for w in shown:
            print("blendq: wrote " + w)
    code = TIMEOUT_EXIT if timed_out.is_set() else (p.returncode or 0)
    if timed_out.is_set():
        print("blendq: killed after %ds timeout" % opts.timeout)
    print("blendq: exit %d, waited %.0fs, ran %.0fs" % (code, waited, time.time() - t1))
    return code


def status(opts):
    d = cache_dir()
    now = time.time()
    jobs = running_jobs(d)
    print("running (%d):" % len(jobs))
    for j in jobs:
        print("  slot %-2d pid %-7d since %s  %-6s  %s" % (
            j["slot"], j["pid"], time.strftime("%H:%M:%S", time.localtime(j["started"])),
            j.get("priority", "normal"), " ".join([j["script"]] + j.get("args", []))))
    waiting = queue_order(waiting_jobs(d), now)
    print("waiting (%d):" % len(waiting))
    for n, (_, w) in enumerate(waiting, 1):
        print("  #%-2d     pid %-7d for %4.0fs   %-6s  %s" % (
            n, w["pid"], now - w["queued"], w.get("priority", "normal"), " ".join([w["script"]] + w.get("args", []))))
    print("memory free %d%% (jobs start at %d%%)" % (free_pct(), opts.min_free))
    mb = free_vram_mb()
    if mb is not None:
        print("VRAM free %d MB (jobs start at %d MB)" % (mb, opts.min_vram_mb))
    return 0


def parse_args(argv):
    head, tail = (argv[:argv.index("--")], argv[argv.index("--"):]) if "--" in argv else (argv, [])
    ap = argparse.ArgumentParser(
        prog="blendq",
        usage="blendq [options] script.py [-- script args...]\n       blendq --status",
        description="Run a headless Blender script through a machine-wide queue that shares the GPU and memory.",
        epilog="Env: BLENDQ_SLOTS, BLENDQ_MIN_FREE, BLENDQ_MIN_VRAM_MB, BLENDQ_TIMEOUT, BLENDQ_PRIORITY, "
               "BLENDQ_BLENDER, BLENDQ_DIR. Flags win over env.")
    ap.add_argument("script", nargs="?", help="Python script for Blender to run (-P)")
    ap.add_argument("--status", action="store_true", help="list running and waiting jobs, then exit")
    ap.add_argument("--slots", type=int, default=env_num("BLENDQ_SLOTS", 4),
                    help="most Blender processes at once, machine-wide (default 4)")
    ap.add_argument("--min-free", type=int, default=env_num("BLENDQ_MIN_FREE", 25),
                    help="start only while this percent of memory is free (default 25, 0 turns it off)")
    ap.add_argument("--min-vram-mb", type=int, default=env_num("BLENDQ_MIN_VRAM_MB", 0),
                    help="with nvidia-smi present, start only while this much VRAM is free (default 0, off)")
    ap.add_argument("--timeout", type=int, default=env_num("BLENDQ_TIMEOUT", 900),
                    help="kill the job and its children after this many seconds (default 900, 0 for none)")
    ap.add_argument("--priority", choices=list(PRIORITIES), default=os.environ.get("BLENDQ_PRIORITY") or "normal",
                    help="queue order among waiting jobs (default normal)")
    ap.add_argument("--no-factory-startup", action="store_true",
                    help="keep your user prefs and add-ons (default runs with --factory-startup)")
    ap.add_argument("--version", action="version", version="blendq " + __version__)
    opts = ap.parse_args(head)
    if opts.priority not in PRIORITIES:
        ap.error("priority must be high, normal or low")
    if opts.slots < 1:
        ap.error("--slots must be at least 1")
    if not opts.status and not opts.script:
        ap.error("give a script to run, or --status")
    return opts, tail


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except AttributeError:
            pass
    if not IS_WIN:  # make `kill` on blendq take its Blender down too (the finally in run() does it)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    opts, tail = parse_args(sys.argv[1:] if argv is None else argv)
    if opts.status:
        return status(opts)
    try:
        return run(opts, opts.script, tail)
    except KeyboardInterrupt:
        print("blendq: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
