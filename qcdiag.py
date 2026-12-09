import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qc_diag.server import main

if __name__ == "__main__":
    raise SystemExit(main())
