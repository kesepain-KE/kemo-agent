"""Verify the protected DACL used for market credential directories on Windows."""

import re
from ctypes import POINTER, WinDLL, WinError, byref, c_void_p, cast, create_string_buffer, wstring_at
from ctypes.wintypes import DWORD, HANDLE, LPCWSTR
from pathlib import Path

_security = WinDLL("advapi32", use_last_error=True)
_kernel = WinDLL("kernel32", use_last_error=True)

_security.GetTokenInformation.argtypes = (HANDLE, DWORD, c_void_p, DWORD, POINTER(DWORD))
_security.ConvertSidToStringSidW.argtypes = (c_void_p, POINTER(c_void_p))
_security.GetNamedSecurityInfoW.argtypes = (
    LPCWSTR, DWORD, DWORD, POINTER(c_void_p), POINTER(c_void_p),
    POINTER(c_void_p), POINTER(c_void_p), POINTER(c_void_p),
)
_security.GetNamedSecurityInfoW.restype = DWORD
_security.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = (
    c_void_p, DWORD, DWORD, POINTER(c_void_p), POINTER(DWORD),
)
_kernel.LocalFree.argtypes = (c_void_p,)
_kernel.LocalFree.restype = c_void_p

_OWNER_SECURITY_INFORMATION = 0x1
_DACL_SECURITY_INFORMATION = 0x4
_OWNER_AND_DACL = _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION
_FILE_OBJECT = 1
_CURRENT_PROCESS_TOKEN = HANDLE(-4)
_TOKEN_USER = 1
_SDDL_REVISION = 1


def _user_sid():
    size = DWORD()
    _security.GetTokenInformation(_CURRENT_PROCESS_TOKEN, _TOKEN_USER, None, 0, byref(size))
    if not size.value:
        raise WinError()
    buf = create_string_buffer(size.value)
    if not _security.GetTokenInformation(_CURRENT_PROCESS_TOKEN, _TOKEN_USER, buf, size, byref(size)):
        raise WinError()
    sid = c_void_p()
    # TOKEN_USER starts with a pointer to the account SID.
    if not _security.ConvertSidToStringSidW(cast(buf, POINTER(c_void_p))[0], byref(sid)):
        raise WinError()
    try:
        return wstring_at(sid)
    finally:
        _kernel.LocalFree(sid)


def _descriptor(path: Path) -> str:
    sd, sddl = c_void_p(), c_void_p()
    result = _security.GetNamedSecurityInfoW(
        str(path), _FILE_OBJECT, _OWNER_AND_DACL, None, None, None, None, byref(sd),
    )
    if result:
        raise WinError(result)
    try:
        if not _security.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            sd, _SDDL_REVISION, _OWNER_AND_DACL, byref(sddl), None,
        ):
            raise WinError()
        return wstring_at(sddl)
    finally:
        _kernel.LocalFree(sddl)
        _kernel.LocalFree(sd)


def is_private(path: Path, *, directory: bool) -> bool:
    owner, _, dacl = _descriptor(path).partition("D:")
    trusted = ("SY", "BA", _user_sid())
    if owner.removeprefix("O:") not in trusted:
        return False
    # Require the protected, inheritable directory DACL and check file DACLs separately.
    flags, inheritance = ("P(?:AI)?", "OICI") if directory else ("P?(?:AI)?", "(?:ID)?")
    sids = "|".join((*trusted, "OW"))
    return re.fullmatch(rf"{flags}(?:\(A;{inheritance};FA;;;(?:{sids})\))+", dacl) is not None
