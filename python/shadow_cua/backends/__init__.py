"""Zero-interference execution backends (CDP headless browser and WSL2 sandbox)."""

from __future__ import annotations

from .cdp import CdpBrowserBackend, discover_browser
from .wsl_sandbox import WslSandboxBackend, generate_setup_script

__all__ = [
    "CdpBrowserBackend",
    "WslSandboxBackend",
    "discover_browser",
    "generate_setup_script",
]
