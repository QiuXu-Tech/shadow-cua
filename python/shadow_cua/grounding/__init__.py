"""Grounding subsystems: Set-of-Mark overlay, fast frame diffing, and Triple-Anchor grounder."""

from shadow_cua.grounding.diff import FrameDiff, compute_frame_hash, diff_frames
from shadow_cua.grounding.hybrid import TripleAnchorGrounder, crop_roi
from shadow_cua.grounding.som import SomResult, build_compact_manifest, render_som

__all__ = [
    "FrameDiff",
    "SomResult",
    "TripleAnchorGrounder",
    "build_compact_manifest",
    "compute_frame_hash",
    "crop_roi",
    "diff_frames",
    "render_som",
]
