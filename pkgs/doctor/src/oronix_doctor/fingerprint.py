"""Deterministic OX-XXXXXX report fingerprint generator."""

from __future__ import annotations

import hashlib
import json
from typing import Sequence

from . import SCHEMA_VERSION
from .schema import ProbeResult


def compute_fingerprint(
    results: Sequence[ProbeResult],
    *,
    profile: str = "all",
    arch: str = "",
    schema_version: int = SCHEMA_VERSION,
) -> str:
    """Return a deterministic OX-XXXXXX code derived from probe outcomes (independent of timing)."""
    canonical = {
        "schema_version": int(schema_version),
        "profile": str(profile),
        "arch": str(arch),
        "outcomes": [
            [r.id, r.status, r.remediation_id]
            for r in sorted(results, key=lambda item: item.id)
        ],
    }
    blob = json.dumps(canonical, separators=(",", ":"), sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(blob).hexdigest()[:6].upper()
    return f"OX-{digest}"
