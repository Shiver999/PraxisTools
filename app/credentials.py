"""Persist API keys in the OS credential store, never in plaintext files.

DPAPI is retained only to migrate keys saved by the earlier Windows-only build.
"""

import ctypes
import os
from pathlib import Path

import keyring

SERVICE = "PraxisToolbox.Quercus"
ACCOUNT = "api_token"
SECURE_BACKENDS = {
    "keyring.backends.Windows", "keyring.backends.macOS",
    "keyring.backends.SecretService", "keyring.backends.kwallet",
    "keyring.backends.libsecret",
}


class CredentialError(OSError):
    """Secure credential storage is unavailable or failed."""


def _secure_backend():
    """Do not accept null, plaintext, or unverified third-party fallback stores."""
    try:
        backend = keyring.get_keyring()
        candidates = backend.backends if type(backend).__module__ == "keyring.backends.chainer" else [backend]
        for candidate in candidates:
            if type(candidate).__module__ in SECURE_BACKENDS and candidate.priority > 0:
                return candidate
    except Exception:
        pass
    raise CredentialError(
        "No supported secure keyring is available. Unlock/configure your OS credential store "
        "(on Linux, Secret Service or KWallet). No plaintext fallback is used."
    )


def _crypt(data, decrypt=False):
    if os.name != "nt":
        raise CredentialError("A legacy Windows key can only be migrated on its original Windows account. Enter the key again on this machine.")
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    function = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob),
                         ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    function.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = Blob()
    try:
        # CRYPTPROTECT_UI_FORBIDDEN; omitting LOCAL_MACHINE keeps this user-scoped.
        if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
            raise CredentialError("Windows could not protect or unlock the saved API key.")
        return ctypes.string_at(output.data, output.size)
    finally:
        ctypes.memset(buffer, 0, ctypes.sizeof(buffer))
        if output.data:
            ctypes.memset(output.data, 0, output.size)
            kernel32.LocalFree(output.data)


def load_api_key(path):
    """Load from the keyring, migrating a legacy DPAPI file if necessary."""
    path = Path(path)
    try:
        backend = _secure_backend()
        token = backend.get_password(SERVICE, ACCOUNT)
        if token is not None:
            return token
        if not path.exists():
            return ""
        token = _crypt(path.read_bytes(), decrypt=True).decode("utf-8")
        backend.set_password(SERVICE, ACCOUNT, token)
        if backend.get_password(SERVICE, ACCOUNT) != token:
            raise CredentialError("The migrated API key could not be verified; the old encrypted file was kept.")
        path.unlink()  # Remove the old copy only after successful, verified migration.
        return token
    except CredentialError:
        raise
    except Exception:
        raise CredentialError(
            "The saved API key could not be unlocked or migrated. Unlock your OS keyring or enter the key again."
        ) from None


def save_api_key(path, token):
    """Save to the OS keyring. Empty input removes current and legacy copies."""
    path = Path(path)
    token = token.strip()
    try:
        if not token:
            try:
                backend = _secure_backend()
                if backend.get_password(SERVICE, ACCOUNT) is not None:
                    backend.delete_password(SERVICE, ACCOUNT)
            finally:
                path.unlink(missing_ok=True)
        else:
            backend = _secure_backend()
            backend.set_password(SERVICE, ACCOUNT, token)
            if backend.get_password(SERVICE, ACCOUNT) != token:
                raise CredentialError("The saved API key could not be verified; any old encrypted file was kept.")
            path.unlink(missing_ok=True)
    except CredentialError:
        raise
    except Exception:
        raise CredentialError(
            "The API key could not be saved or removed. Unlock your OS keyring and try again."
        ) from None
