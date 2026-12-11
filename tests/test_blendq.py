"""Tests for blendq. No Blender needed: tests/fake_blender.py stands in for it via BLENDQ_BLENDER."""
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
import blendq  # noqa: E402

BLENDQ = os.path.join(ROOT, "blendq.py")


def pid_alive(pid):
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/NH"], capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read(path):
    with open(path) as f:
        return f.read()


def wait_until(cond, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.join(self.tmp.name, "q")
        os.makedirs(self.dir)
        if os.name == "nt":
            launcher = os.path.join(self.tmp.name, "blender.cmd")
            body = '@"%s" "%s" %%*\r\n' % (sys.executable, os.path.join(HERE, "fake_blender.py"))
        else:
            launcher = os.path.join(self.tmp.name, "blender")
            body = '#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, os.path.join(HERE, "fake_blender.py"))
        with open(launcher, "w") as f:
            f.write(body)
        os.chmod(launcher, 0o755)
        self.env = dict(os.environ, BLENDQ_BLENDER=launcher, BLENDQ_DIR=self.dir, BLENDQ_MIN_FREE="0",
                        BLENDQ_POLL="0.2", PYTHONIOENCODING="utf-8")
        self.env.pop("BLENDQ_SLOTS", None)
        self.env.pop("BLENDQ_PRIORITY", None)

    def tearDown(self):
        self.tmp.cleanup()

    def script(self, name, body):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w") as f:
            f.write(textwrap.dedent(body))
        return path

    def start(self, *args):
        return subprocess.Popen([sys.executable, BLENDQ] + list(args), env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def call(self, *args, timeout=60):
        p = self.start(*args)
        out, err = p.communicate(timeout=timeout)
        return p.returncode, out, err


class OutputTest(Base):
    def test_filter_passthrough_and_exit_code(self):
        s = self.script("ok.py", """
            import sys
            print("hello from script")
            print("args", sys.argv[sys.argv.index("--") + 1:])
            print("Saved: '/renders/0001.png'")
        """)
        code, out, _ = self.call(s, "--", "--frames", "1-10")
        self.assertEqual(code, 0, out)
        self.assertIn("hello from script", out)
        self.assertIn("args ['--frames', '1-10']", out)
        self.assertIn("blendq: wrote /renders/0001.png", out)
        self.assertNotIn("Fra:", out)
        self.assertNotIn("Read prefs", out)
        self.assertIn("blendq: exit 0", out)

    def test_script_error_gives_nonzero_exit_and_traceback(self):
        s = self.script("bad.py", "raise ValueError('boom')\n")
        code, out, _ = self.call(s)
        self.assertNotEqual(code, 0)
        self.assertIn("Traceback", out)
        self.assertIn("ValueError: boom", out)

    def test_filter_unit(self):
        kept, written = blendq.filter_output([
            "Blender 4.2.0", "Fra:1 Mem:1M", "my line", "Traceback (most recent call last):",
            '  File "x.py", line 1', "KeyError: 'a'", "Info: Saved \"out.blend\"", "Saved: 'f.png'", "", "after",
            "00:00.426  render           | Saved: '/r/0001.png'", 'Info: Saved as "b.blend"'])
        self.assertEqual(kept, ["my line", "Traceback (most recent call last):", '  File "x.py", line 1',
                                "KeyError: 'a'", "after"])
        self.assertEqual(written, ["out.blend", "f.png", "/r/0001.png", "b.blend"])


class SlotTest(Base):
    def test_slots_honoured_with_concurrent_callers(self):
        s = self.script("work.py", """
            import sys, time
            out = sys.argv[sys.argv.index("--") + 1]
            t = time.time(); time.sleep(1.5)
            open(out, "w").write("%f %f" % (t, time.time()))
        """)
        outs = [os.path.join(self.tmp.name, "o%d" % i) for i in range(4)]
        procs = [self.start("--slots", "2", s, "--", o) for o in outs]
        for p in procs:
            p.communicate(timeout=60)
            self.assertEqual(p.returncode, 0)
        spans = [tuple(map(float, read(o).split())) for o in outs]
        overlap = max(sum(1 for a, b in spans if a <= t < b) for t, _ in spans)
        self.assertEqual(overlap, 2)

    def test_stale_files_of_dead_pids_never_block(self):
        lf = blendq.LockFile(blendq.slot_path(self.dir, 0))  # written, then closed without a holder
        lf.write({"slot": 0, "pid": 999999, "started": time.time(), "script": "old.py", "args": [], "priority": "normal"})
        lf.close()
        dead = os.path.join(self.dir, "wait-999999-dead.lock")
        with open(dead, "w") as f:
            f.write('{"pid": 999999, "priority": "high", "script": "old.py", "args": [], "queued": 0}')
        code, out, _ = self.call("--status")
        self.assertIn("running (0)", out)
        self.assertIn("waiting (0)", out)
        self.assertFalse(os.path.exists(dead))
        s = self.script("ok.py", "print('ran')\n")
        t = time.time()
        code, out, _ = self.call("--slots", "1", s)
        self.assertEqual(code, 0)
        self.assertLess(time.time() - t, 15)

    def test_killed_holder_frees_its_slot(self):
        holder = subprocess.Popen([sys.executable, "-c", textwrap.dedent("""
            import sys, time; sys.path.insert(0, %r); import blendq
            lf = blendq.LockFile(blendq.slot_path(%r, 0)); lf.try_lock()
            lf.write({"slot": 0, "pid": 1, "started": time.time(), "script": "held.py", "args": [], "priority": "low"})
            time.sleep(120)
        """ % (ROOT, self.dir))])
        try:
            self.assertTrue(wait_until(lambda: blendq.running_jobs(self.dir)))
            _, out, _ = self.call("--status")
            self.assertIn("held.py", out)
        finally:
            holder.kill()
            holder.wait()
        self.assertTrue(wait_until(lambda: not blendq.running_jobs(self.dir)))
        s = self.script("ok.py", "print('ran')\n")
        code, out, _ = self.call("--slots", "1", s, timeout=30)
        self.assertEqual(code, 0)
        self.assertIn("ran", out)


class PriorityTest(Base):
    def test_order_and_aging(self):
        now = 10000.0
        t = [("low", {"priority": "low", "queued": now - 5}),
             ("norm", {"priority": "normal", "queued": now - 3}),
             ("high", {"priority": "high", "queued": now - 1})]
        self.assertEqual([n for n, _ in blendq.queue_order(t, now)], ["high", "norm", "low"])
        old_low = ("old", {"priority": "low", "queued": now - 2.5 * blendq.AGE_SECONDS})
        self.assertEqual(blendq.queue_order(t + [old_low], now)[0][0], "old")

    def test_high_priority_goes_first(self):
        hold = self.script("hold.py", "import time; time.sleep(3)\n")
        rec = self.script("rec.py", """
            import sys, time
            name, out = sys.argv[sys.argv.index("--") + 1:]
            open(out, "a").write("%s %f\\n" % (name, time.time()))
        """)
        log = os.path.join(self.tmp.name, "order.log")
        procs = [self.start("--slots", "1", hold)]
        self.assertTrue(wait_until(lambda: blendq.running_jobs(self.dir)))
        for n, prio in enumerate(["low", "normal", "high"], 1):
            procs.append(self.start("--slots", "1", "--priority", prio, rec, "--", prio, log))
            self.assertTrue(wait_until(lambda: len(blendq.waiting_jobs(self.dir)) == n))
        for p in procs:
            p.communicate(timeout=60)
            self.assertEqual(p.returncode, 0)
        order = [line.split()[0] for line in sorted(read(log).splitlines(), key=lambda l: float(l.split()[1]))]
        self.assertEqual(order, ["high", "normal", "low"])


class TimeoutTest(Base):
    def test_timeout_kills_the_whole_tree(self):
        pidfile = os.path.join(self.tmp.name, "child.pid")
        s = self.script("hang.py", """
            import subprocess, sys, time
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
            open(sys.argv[sys.argv.index("--") + 1], "w").write(str(child.pid))
            time.sleep(120)
        """)
        t = time.time()
        code, out, _ = self.call("--timeout", "3", s, "--", pidfile)
        self.assertEqual(code, blendq.TIMEOUT_EXIT, out)
        self.assertLess(time.time() - t, 30)
        child = int(read(pidfile))
        self.assertTrue(wait_until(lambda: not pid_alive(child), 10), "child %d survived" % child)


class MemoryTest(unittest.TestCase):
    def test_macos_readers(self):
        self.assertEqual(blendq.parse_memory_pressure(
            "The system has 17179869184 (4194304 pages with a page size of 4096).\n"
            "System-wide memory free percentage: 63%\n"), 63)
        self.assertAlmostEqual(blendq.parse_swapusage(
            "total = 2048.00M  used = 512.00M  free = 1536.00M  (encrypted)"), 75.0)
        self.assertEqual(blendq.parse_swapusage("total = 0.00M  used = 0.00M  free = 0.00M"), 100)
        self.assertAlmostEqual(blendq.parse_swapusage("total = 4.00G  used = 1024.00M  free = 3.00G"), 75.0)

    def test_linux_reader(self):
        self.assertEqual(blendq.parse_meminfo(
            "MemTotal:       16000000 kB\nMemFree:         1000000 kB\nMemAvailable:    4000000 kB\n"), 25)
        self.assertIsNone(blendq.parse_meminfo("MemTotal: 100 kB\n"))

    def test_nvidia_reader(self):
        self.assertEqual(blendq.parse_nvidia_smi("7012\n3100\n"), 3100)
        self.assertIsNone(blendq.parse_nvidia_smi("NVIDIA-SMI has failed\n"))

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_windows_reader(self):
        pct = blendq._windows_free_pct()
        self.assertTrue(0 <= pct <= 100)

    def test_this_machine(self):
        self.assertTrue(0 <= blendq.free_pct() <= 100)


class FindTest(unittest.TestCase):
    def test_env_wins(self):
        old = os.environ.get("BLENDQ_BLENDER")
        os.environ["BLENDQ_BLENDER"] = "/some/blender"
        try:
            self.assertEqual(blendq.find_blender(), "/some/blender")
        finally:
            if old is None:
                del os.environ["BLENDQ_BLENDER"]
            else:
                os.environ["BLENDQ_BLENDER"] = old


if __name__ == "__main__":
    unittest.main()
