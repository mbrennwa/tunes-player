"""Pytest hooks and shared test configuration."""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile

# Tests must never see the real library, settings, logs or caches: code under test
# may rewrite or prune them. Set this before anything resolves those directories.
_ISOLATED_ROOT = tempfile.mkdtemp(prefix="tunes-tests-")
atexit.register(shutil.rmtree, _ISOLATED_ROOT, ignore_errors=True)
for _kind in ("CONFIG", "DATA", "STATE", "CACHE"):
    os.environ[f"XDG_{_kind}_HOME"] = os.path.join(_ISOLATED_ROOT, _kind.lower())

import tunes_player.gi_bootstrap  # noqa: F401 — before any gi.repository import
