"""WSL2 isolated Xvfb virtual desktop sandbox backend."""

from __future__ import annotations

from .manager import WslSandboxBackend, generate_setup_script

__all__ = [
    "WslSandboxBackend",
    "generate_setup_script",
]
