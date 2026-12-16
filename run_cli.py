"""PyInstaller launcher for the command-line relay/SSH tool (MobaXSuite)."""

import sys

from MobaXSuite.cli import main

if __name__ == "__main__":
    sys.exit(main())
