"""Local credential references. Secret values never belong in settings exports."""
from __future__ import annotations
import ctypes
import os
import re
from typing import Any
from ..errors import AppError


def _environment(name: str) -> str:
    value = os.environ.get(name, "")
    if value or os.name != "nt":
        return value
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            return str(winreg.QueryValueEx(key, name)[0] or "")
    except OSError:
        return ""


def _credential_types():
    from ctypes import wintypes
    class Credential(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
                    ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
                    ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
                    ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)), ("Persist", wintypes.DWORD),
                    ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]
    return Credential


def save_secret(value: str, target: str) -> str:
    if os.name != "nt":
        raise AppError("VALIDATION_ERROR", stage="secret", message="此系统请设置 DEEPSEEK_API_KEY 环境变量。")
    if not value.strip() or not re.fullmatch(r"NovelAgent/[A-Za-z0-9._:-]+", target):
        raise AppError("VALIDATION_ERROR", stage="secret", message="凭据内容或引用不合法。")
    credential = _credential_types()
    blob = value.strip().encode("utf-8")
    buffer = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    item = credential(Type=1, TargetName=target, CredentialBlobSize=len(blob),
                      CredentialBlob=buffer, Persist=2, UserName="NovelAgent")
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    api.CredWriteW.argtypes = [ctypes.POINTER(credential), ctypes.c_uint32]
    api.CredWriteW.restype = ctypes.c_int
    if not api.CredWriteW(ctypes.byref(item), 0):
        raise AppError("VALIDATION_ERROR", stage="secret", message="Windows 凭据保存失败，请使用本机环境变量。")
    return "credential:" + target


def read_secret(reference: str) -> str:
    if reference.startswith("env:"):
        name = reference[4:]
        return _environment(name) if re.fullmatch(r"[A-Z][A-Z0-9_]*", name) else ""
    if reference.startswith("credential:") and os.name == "nt":
        target = reference[len("credential:"):]
        if not re.fullmatch(r"NovelAgent/[A-Za-z0-9._:-]+", target):
            return ""
        credential = _credential_types()
        pointer = ctypes.POINTER(credential)()
        api = ctypes.WinDLL("advapi32", use_last_error=True)
        api.CredReadW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                  ctypes.POINTER(ctypes.POINTER(credential))]
        api.CredReadW.restype = ctypes.c_int
        api.CredFree.argtypes = [ctypes.c_void_p]
        if not api.CredReadW(target, 1, 0, ctypes.byref(pointer)):
            return ""
        try:
            item = pointer.contents
            return ctypes.string_at(item.CredentialBlob, item.CredentialBlobSize).decode("utf-8")
        finally:
            api.CredFree(pointer)
    return ""


def resolve_secret(config: dict[str, Any]) -> str:
    reference = str(config.get("secret_ref") or "")
    if reference:
        return read_secret(reference)
    legacy = str(config.get("api_key") or "")
    if legacy and legacy != "已设置":
        return legacy  # legacy read compatibility; all new saves use credentials
    if str(config.get("thinking_protocol") or "") == "deepseek":
        return read_secret("env:DEEPSEEK_API_KEY")
    return ""


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: ("已设置" if item else "") if key.lower() in
                {"api_key", "authorization", "access_token", "secret"} else redact(item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value
