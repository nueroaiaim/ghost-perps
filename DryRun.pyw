# Double-click target: run Dry Run with no console window.
import os, sys
sys.argv = [sys.argv[0], "app"]
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dryrun_app import main
main()
