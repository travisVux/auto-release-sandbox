# SPDX-License-Identifier: Apache-2.0
"""Minimal repo_path helper for sandbox CI."""

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]


def repo_path(*parts: str) -> Path:
    """Return a path relative to the repository root."""
    return _REPO_ROOT.joinpath(*parts)
