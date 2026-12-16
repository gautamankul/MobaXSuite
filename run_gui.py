"""PyInstaller launcher for the Qt GUI (MobaXSuite-gui)."""

import sys

from MobaXSuite.qt_gui import main

if __name__ == "__main__":
    sys.exit(main())
