"""python tools/testviewer  (or: cd tools && python -m testviewer)"""

import os
import sys

TOOLS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

from testviewer.server import main  # noqa: E402

sys.exit(main(sys.argv[1:]))
