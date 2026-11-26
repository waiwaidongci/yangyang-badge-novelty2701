"""Domain package; installs oracle-name fallbacks when imported directly."""

from __future__ import annotations

import sys
from pathlib import Path

try:
    import src._oracle_compat as _compat

    install = getattr(_compat, 'install', None)
except ImportError:
    backend = Path(__file__).resolve().parents[2]
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))
    import src._oracle_compat as _compat

    install = getattr(_compat, 'install', None)

if install is not None:
    try:
        install()
    except Exception:
        pass
