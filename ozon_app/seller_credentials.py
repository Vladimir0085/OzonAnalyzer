from __future__ import annotations

import ctypes
import json
import os
import sys
import tempfile
from ctypes import wintypes
from pathlib import Path

from .config import storage_location_config_path
from .seller_prices import SellerCredentials


def credentials_path() -> Path:
    return storage_location_config_path().with_name("OZPriceAnalyzer.seller.dat")


def load_credentials() -> SellerCredentials | None:
    if sys.platform != "win32":
        return None
    path = credentials_path()
    try:
        data = path.read_bytes()
        credentials = json.loads(_dpapi(data, decrypt=True))
        if not isinstance(credentials, dict):
            return None
        client_id = credentials.get("client_id")
        api_key = credentials.get("api_key")
        if not isinstance(client_id, str) or not isinstance(api_key, str):
            return None
        return SellerCredentials(client_id, api_key)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        # A copied file may be unreadable under another Windows account, and
        # interrupted writes or disk errors can leave an invalid credential
        # blob. Treat it as disconnected so the UI can request fresh details.
        # Never log the payload or the underlying DPAPI error.
        return None


def save_credentials(credentials: SellerCredentials) -> None:
    if sys.platform != "win32":
        return  # The key stays in memory for this session.
    encrypted = _dpapi(json.dumps({
        "client_id": credentials.client_id, "api_key": credentials.api_key,
    }).encode())
    path = credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(encrypted)
            handle.close()
            os.replace(temporary, path)
        finally:
            handle.close()
            temporary.unlink(missing_ok=True)


def forget_credentials() -> None:
    if sys.platform == "win32":
        credentials_path().unlink(missing_ok=True)


class _Blob(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi(data: bytes, *, decrypt: bool = False) -> bytes:
    # No machine-wide flag: only the current Windows user can decrypt the file.
    source_buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source = _Blob(len(data), source_buffer)
    target = _Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    operation.argtypes = [
        ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob),
    ]
    operation.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    try:
        if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(target.data, target.length)
    finally:
        ctypes.memset(source_buffer, 0, len(data))
        if target.data:
            if decrypt:
                ctypes.memset(target.data, 0, target.length)
            kernel.LocalFree(ctypes.cast(target.data, ctypes.c_void_p))
