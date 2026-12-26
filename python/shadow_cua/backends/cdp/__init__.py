"""Direct async Chrome DevTools Protocol (CDP) backend."""

from __future__ import annotations

from .manager import CdpBrowserBackend, discover_browser

__all__ = [
    "CdpBrowserBackend",
    "discover_browser",
]
