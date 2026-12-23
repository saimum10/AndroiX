"""Shared test setup: make the Waydroid engine importable without python3-gbinder.

The engine imports `gbinder` at module level. Where it is not installed (CI, this sandbox) a
stub module stands in; nothing here talks to binder. Real binder/LXC/D-Bus-system behaviour
is NOT covered by these tests (see docs/PHASE3_REPORT.md).
"""
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))



def subprocess_env():
    """PYTHONPATH with an empty gbinder module, for tests that run waydroid.py itself."""
    try:
        import gbinder  # noqa: F401
        if not isinstance(gbinder, mock.MagicMock):
            return {}
    except ImportError:
        pass
    stub = Path(tempfile.gettempdir()) / "androix-test-stubs"
    stub.mkdir(exist_ok=True)
    (stub / "gbinder.py").write_text("")
    return {"PYTHONPATH": str(stub)}


try:
    import gbinder  # noqa: F401
except ImportError:
    sys.modules["gbinder"] = mock.MagicMock()
