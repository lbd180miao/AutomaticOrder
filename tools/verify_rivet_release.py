"""Exercise packaged runtime regressions with isolated workstation data."""
import sys
from run_packaging_tests import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
