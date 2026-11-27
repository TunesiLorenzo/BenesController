"""Process-wide ownership for PyVISA's shared default resource manager.

PyVISA returns one ResourceManager per VISA backend.  Closing that manager from
an individual instrument invalidates every other session opened through it, so
device classes close only their own instrument handles.  The application calls
``close_default_resource_managers`` once, after all instruments are released.
"""

from __future__ import annotations

import threading


_lock = threading.Lock()
_default_managers: dict[int, object] = {}


def remember_default_resource_manager(manager: object) -> object:
    """Keep a default PyVISA manager alive until application shutdown."""
    with _lock:
        _default_managers[id(manager)] = manager
    return manager


def close_default_resource_managers() -> list[str]:
    """Close each remembered manager once and return non-fatal error messages."""
    with _lock:
        managers = list(_default_managers.values())
        _default_managers.clear()
    errors = []
    for manager in managers:
        try:
            manager.close()
        except Exception as error:
            errors.append(str(error) or type(error).__name__)
    return errors
