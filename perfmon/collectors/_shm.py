"""Shared Win32 shared-memory ctypes helpers with VirtualQuery bounds checking."""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from typing import Any, Optional

FILE_MAP_READ = 0x0004
FILE_MAP_ALL_ACCESS = 0x000F001F


class MEMORY_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wintypes.DWORD),
        ("PartitionId", wintypes.WORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", wintypes.DWORD),
        ("Protect", wintypes.DWORD),
        ("Type", wintypes.DWORD),
    ]


def create_shm_kernel32() -> Optional[Any]:
    """Return a configured kernel32 WinDLL instance for Win32 file-mapping APIs."""
    if os.name != "nt":
        return None
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k32.OpenFileMappingW.restype = wintypes.HANDLE
    k32.MapViewOfFile.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_size_t,
    ]
    k32.MapViewOfFile.restype = ctypes.c_void_p
    k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
    k32.UnmapViewOfFile.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.VirtualQuery.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(MEMORY_BASIC_INFORMATION),
        ctypes.c_size_t,
    ]
    k32.VirtualQuery.restype = ctypes.c_size_t
    return k32


def get_mapped_region_size(k32: Any, ptr: int) -> int:
    """Query the committed byte size of a mapped view pointer (0 if unavailable)."""
    if not k32 or not ptr:
        return 0
    try:
        mbi = MEMORY_BASIC_INFORMATION()
        queried = k32.VirtualQuery(ctypes.c_void_p(ptr), ctypes.byref(mbi), ctypes.sizeof(mbi))
        if queried == 0:
            return 0
        return int(mbi.RegionSize)
    except Exception:
        return 0
