"""Select a compatible lane runtime from the active immutable adapter release."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import importlib
import importlib.machinery
import importlib.util
import logging
from pathlib import Path
import re
import sys
import threading
from types import ModuleType

from voice_slots import Slots

LOG = logging.getLogger(__name__)
SHA = re.compile(r"[0-9a-f]{7,40}")


@dataclass(frozen=True)
class LaneRelease:
    sha: str
    tiers: ModuleType


class LaneReleases:
    def __init__(self, local: LaneRelease, slots: Slots):
        self.local = self.current = local
        self.slots = slots
        self.rejected = None
        self.lock = threading.Lock()

    async def active(self) -> LaneRelease:
        return await asyncio.to_thread(self._select)

    def _select(self) -> LaneRelease:
        with self.lock:
            self.current = self._active()
            return self.current

    def _routed_root(self) -> Path | None:
        try:
            port = self.slots.read().active
            root = self.slots.release(port).resolve(strict=True)
            exports = self.slots.directory.resolve().parent / "releases"
        except (OSError, ValueError, TypeError, RuntimeError):
            return None
        if root.parent == exports and SHA.fullmatch(root.name):
            return root
        return None

    def _active(self) -> LaneRelease:
        root = self._routed_root()
        if root is None:
            return self.current
        if root.name == self.local.sha:
            return self.local
        if root.name == self.current.sha or root == self.rejected:
            return self.current
        try:
            if root.stat().st_mode & 0o222:
                raise ValueError("release is writable")
            candidate = LaneRelease(root.name, load_tiers(root))
        except Exception as exc:
            self.rejected = root
            LOG.warning("Lane release %s not adopted: %s", root.name, type(exc).__name__)
            return self.current
        return candidate if self._routed_root() == root else self.current


def load_tiers(root: Path) -> ModuleType:
    # Use a release-local package so relative imports never replace the audio process's sibling modules.
    package = f"_z0live_lanes_{root.name}_{abs(hash(root)):x}"
    if package + ".tiers" in sys.modules:
        return sys.modules[package + ".tiers"]
    adapter = root / "voice-adapter"
    if adapter.is_symlink() or (adapter / "tiers.py").is_symlink():
        raise ValueError("lane code must be part of the release export")
    spec = importlib.machinery.ModuleSpec(package, None, is_package=True)
    spec.submodule_search_locations = [str(adapter)]
    sys.modules[package] = importlib.util.module_from_spec(spec)
    try:
        module = importlib.import_module(package + ".tiers")
        if getattr(module, "LIVE_LANE_ABI", None) != 1:
            raise ValueError("incompatible lane API")
        return module
    except BaseException:
        for name in tuple(sys.modules):
            if name == package or name.startswith(package + "."):
                del sys.modules[name]
        raise
