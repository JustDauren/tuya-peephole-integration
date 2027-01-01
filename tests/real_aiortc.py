"""Load the real aiortc next to the stub that conftest.py installs.

conftest.py replaces aiortc with a MagicMock for the whole suite. Tests
that need the real library call load_real_aiortc(): it lifts the stub,
imports the real modules once, and puts the stub back.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import sys
from types import SimpleNamespace

_MODULES = {
    "h264": "codecs.h264",
    "jitterbuffer": "jitterbuffer",
    "rtp": "rtp",
    "rtcrtpreceiver": "rtcrtpreceiver",
    "rtcrtpparameters": "rtcrtpparameters",
    "codecs": "codecs",
    "mediastreams": "mediastreams",
}
_loaded: SimpleNamespace | None = None
_tried = False


def _is_aiortc(name: str) -> bool:
    return name == "aiortc" or name.startswith("aiortc.")


def load_real_aiortc() -> SimpleNamespace | None:
    """Return the real aiortc modules, or None if aiortc is not installed.

    The result also carries `version` as a tuple and `list_api`: True when
    the jitter buffer returns a list of frames (aiortc 1.17 and later).
    """
    global _loaded, _tried
    if _tried:
        return _loaded
    _tried = True
    stubs = {k: v for k, v in sys.modules.items() if _is_aiortc(k)}
    for name in stubs:
        del sys.modules[name]
    try:
        modules = {
            attr: importlib.import_module(f"aiortc.{module}")
            for attr, module in _MODULES.items()
        }
        version = tuple(
            int(part)
            for part in importlib.metadata.version("aiortc").split(".")[:2]
        )
        _loaded = SimpleNamespace(
            **modules,
            aiortc=sys.modules["aiortc"],
            version=version,
            list_api=version >= (1, 17),
        )
    except ImportError:
        _loaded = None
    finally:
        for name in [k for k in sys.modules if _is_aiortc(k)]:
            del sys.modules[name]
        sys.modules.update(stubs)
    return _loaded
