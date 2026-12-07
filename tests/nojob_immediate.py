# spawn a grandchild and die with NO observation window at all
import os, subprocess, sys
c = subprocess.Popen([sys.executable, sys.argv[1]])
print(f"CHILD={c.pid}", flush=True)
os._exit(0)
