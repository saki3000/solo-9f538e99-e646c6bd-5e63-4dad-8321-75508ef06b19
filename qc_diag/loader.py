"""In-process plugin loader with dlopen handles and immutable load snapshots.

Two facts drive this module:

1.  A batch binds its callback when it is *dispatched*.  Later replacing the
    file at the plugin path must not change that binding, so "the version a
    batch used" has to be captured at load time, not looked up from the path
    when the batch completes.

2.  batched dlopen() of the *same path* is deduplicated by glibc: after an
    atomic rename-over-the-path, a fresh dlopen() returns the already-loaded
    old image as long as some handle keeps it alive.  The harness therefore
    loads each generation from its own private snapshot file so the new build
    is genuinely new.  The snapshot is the same bytes as the replaced file,
    which is what makes the reported build ID trustworthy after unload.

A private snapshot file also survives dlclose(): it keeps the build ID (and
the live plugin path) readable after the plugin is unloaded, so a batch
claimed after unload can still be attributed.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
from dataclasses import dataclass
from typing import Optional

from . import elf

RTLD_NOW = 2
RTLD_LOCAL = 0

_libc = ctypes.CDLL("libc.so.6", use_errno=True)
_libc.dlopen.restype = ctypes.c_void_p
_libc.dlopen.argtypes = [ctypes.c_char_p, ctypes.c_int]
_libc.dlsym.restype = ctypes.c_void_p
_libc.dlsym.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
_libc.dlclose.restype = ctypes.c_int
_libc.dlclose.argtypes = [ctypes.c_void_p]


class _DlInfo(ctypes.Structure):
    _fields_ = [
        ("dli_fname", ctypes.c_char_p),
        ("dli_fbase", ctypes.c_void_p),
        ("dli_sname", ctypes.c_char_p),
        ("dli_saddr", ctypes.c_void_p),
    ]


_libc.dladdr.restype = ctypes.c_int
_libc.dladdr.argtypes = [ctypes.c_void_p, ctypes.POINTER(_DlInfo)]


class DlError(OSError):
    pass


def _check(ok, action: str) -> None:
    if not ok:
        err = ctypes.get_errno()
        raise DlError(err, f"{action}: {os.strerror(err) if err else 'loader error'}")


class PluginMismatch(RuntimeError):
    """dlopen() returned an image other than the snapshot we asked for."""


@dataclass(frozen=True)
class LoadSnapshot:
    """Everything about a plugin file captured at dispatch time."""

    generation: int
    live_path: str  # the hot-reload path operators replace
    snapshot_path: str  # private copy that backs this generation
    build_id: str
    file_sha256: str
    size: int

    def to_dict(self) -> dict:
        return {
            "generation": self.generation,
            "live_path": self.live_path,
            "build_id": self.build_id,
            "sha256": self.file_sha256,
            "size": self.size,
        }


class PluginGeneration:
    """One dlopen()ed image plus its immutable snapshot."""

    def __init__(self, generation: int, live_path: str, snapshot_path: str):
        self.generation = generation
        self.live_path = live_path
        self.snapshot_path = snapshot_path
        self._handle: Optional[int] = None
        self._callback_addr: Optional[int] = None
        self._callback_level: Optional[int] = None
        self._reported_build_id: Optional[str] = None
        self._mapped_path: Optional[str] = None

        with open(snapshot_path, "rb") as fh:
            payload = fh.read()
        build_id = elf.parse_build_id(payload)
        if build_id is None:
            raise elf.ElfError(
                f"{live_path} has no GNU build ID; cannot attribute batches"
            )
        self.snapshot = LoadSnapshot(
            generation=generation,
            live_path=live_path,
            snapshot_path=snapshot_path,
            build_id=build_id,
            file_sha256=hashlib.sha256(payload).hexdigest(),
            size=len(payload),
        )

    def load(self, callback_symbol: str = "qc_callback", level_symbol: str = "qc_callback_level") -> int:
        ctypes.set_errno(0)
        handle = _libc.dlopen(self.snapshot_path.encode(), RTLD_NOW | RTLD_LOCAL)
        _check(handle, f"dlopen {self.snapshot_path}")
        ctypes.set_errno(0)
        addr = _libc.dlsym(handle, callback_symbol.encode())
        if not addr:
            _libc.dlclose(handle)
            raise DlError(0, f"{self.snapshot_path}: missing {callback_symbol!r}")

        mapped = self._mapped_name(int(addr))
        if mapped and os.path.abspath(mapped) != os.path.abspath(self.snapshot_path):
            _libc.dlclose(handle)
            raise PluginMismatch(
                f"dlopen({self.snapshot_path}) resolved to {mapped}; "
                "the loader reused an existing image"
            )

        level = None
        level_addr = _libc.dlsym(handle, level_symbol.encode())
        if level_addr:
            try:
                level = int(ctypes.CFUNCTYPE(ctypes.c_int)(level_addr)())
            except Exception:
                level = None

        self._handle = int(handle)
        self._callback_addr = int(addr)
        self._callback_level = level
        self._mapped_path = mapped
        self._reported_build_id = self._read_reported_build_id(self._handle)
        return self._callback_addr

    def _read_reported_build_id(self, handle: int) -> Optional[str]:
        """Ask the loaded build what it thinks it is (best effort).

        This is only a cross-check against the snapshot: the report must equal
        the build ID parsed from the ELF file that was actually loaded.
        """
        addr = _libc.dlsym(handle, "qc_plugin_build_id".encode())
        if not addr:
            return None
        try:
            return ctypes.CFUNCTYPE(ctypes.c_char_p)(addr)().decode()
        except Exception:
            return None

    @staticmethod
    def _mapped_name(addr: int) -> Optional[str]:
        info = _DlInfo()
        if not _libc.dladdr(addr, ctypes.byref(info)):
            return None
        return info.dli_fname.decode() if info.dli_fname else None

    def unload(self) -> None:
        if self._handle is None:
            return
        handle, self._handle = self._handle, None
        ctypes.set_errno(0)
        rc = _libc.dlclose(handle)
        if rc != 0:
            raise DlError(ctypes.get_errno(), "dlclose failed")

    @property
    def loaded(self) -> bool:
        return self._handle is not None

    @property
    def callback_addr(self) -> Optional[int]:
        """Address of the callback as resolved when this build was loaded."""
        return self._callback_addr

    @property
    def callback_level(self) -> Optional[int]:
        return self._callback_level

    @property
    def mapped_path(self) -> Optional[str]:
        return self._mapped_path

    def to_dict(self) -> dict:
        return {
            **self.snapshot.to_dict(),
            "loaded": self.loaded,
            "callback_addr": (
                hex(self._callback_addr) if self._callback_addr is not None else None
            ),
            "callback_level": self._callback_level,
            "reported_build_id": self._reported_build_id,
            "mapped_path": self._mapped_path,
        }


class PluginStore:
    """Owns private snapshot files and the currently loaded generation."""

    def __init__(self, workdir: str):
        self.workdir = workdir
        os.makedirs(workdir, exist_ok=True)
        self._counter = 0
        self.current: Optional[PluginGeneration] = None
        self.generations: list[PluginGeneration] = []

    def snapshot_bytes(self, payload: bytes, live_path: str) -> PluginGeneration:
        """Write *payload* to a private snapshot file and load it.

        Nothing is committed on failure: if the bytes are not a loadable plugin
        the snapshot file is removed, the generation counter is rolled back and
        the exception is re-raised.  Callers therefore only ever observe
        snapshots for generations that actually loaded.
        """
        self._counter += 1
        gen = self._counter
        dst = os.path.join(self.workdir, f"gen-{gen:04d}.so")
        try:
            with open(dst, "wb") as out:
                out.write(payload)
            snap = PluginGeneration(gen, os.path.abspath(live_path), dst)
            snap.load()
        except BaseException:
            if self._counter == gen:
                self._counter -= 1
            try:
                os.unlink(dst)
            except OSError:
                pass
            raise
        return snap

    def snapshot_live(self, live_path: str) -> PluginGeneration:
        """Copy the current file at *live_path* into a private snapshot and load it.

        The copy is loaded immediately so the image is bound at dispatch time.
        """
        with open(live_path, "rb") as src:
            payload = src.read()
        return self.snapshot_bytes(payload, live_path)

    def discard(self, snap: PluginGeneration) -> None:
        """Drop a snapshot that was loaded but never committed to a replay.

        Used when installing a new live file fails after the new generation
        already loaded: the handle is closed, the private file is deleted and
        the generation counter is rolled back so the aborted attempt leaves no
        trace on disk or in the generation sequence.
        """
        if snap.loaded:
            snap.unload()
        try:
            os.unlink(snap.snapshot.snapshot_path)
        except OSError:
            pass
        if self._counter == snap.generation:
            self._counter -= 1

    def install(self, snap: PluginGeneration) -> None:
        """Make *snap* the current plugin (loading it if necessary)."""
        if not snap.loaded:
            snap.load()
        self.generations.append(snap)
        self.current = snap

    def uninstall(self) -> None:
        if self.current is not None:
            self.current.unload()
            self.current = None
