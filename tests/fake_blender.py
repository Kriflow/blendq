"""Stands in for Blender in tests: prints Blender-like chatter, then runs the -P script the way Blender does."""
import runpy
import sys
import traceback

args = sys.argv[1:]
script = args[args.index("-P") + 1]
print("Blender 4.2.0 (hash 0000 built 2024-01-01)")
print("Read prefs: /nowhere/userpref.blend")
print("Fra:1 Mem:12.00M (Peak 12.00M) | Time:00:00.10 | Rendering 1 / 64 samples")
sys.argv = [sys.argv[0]] + args  # Blender's sys.argv holds everything; scripts read what follows "--"
try:
    runpy.run_path(script, run_name="__main__")
except SystemExit:
    raise
except BaseException:
    traceback.print_exc()
    sys.exit(1)  # what --python-exit-code 1 does
