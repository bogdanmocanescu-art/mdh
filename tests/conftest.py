"""Every test runs against a throwaway data folder: never the real index, chats or signafAIde store."""
import os
import sys
import tempfile

_DATA = tempfile.mkdtemp(prefix="mdh-test-data-")
os.environ["MDH_DATA"] = _DATA
os.environ["SIGNAFAIDE_TEST"] = "1"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mdh import usage  # noqa: E402

usage.init()
