"""Low-level I/O: a real VISA transport and auto-detection of the scope."""

from __future__ import annotations

import os
import re
import sys
from typing import Protocol

# Matches the InfiniiVision 2000 X family, e.g. "MSO-X 2024A", "DSO-X 2012A".
IDN_PATTERN = re.compile(r"[DM]SO-X\s*20\d\dA", re.IGNORECASE)


class Transport(Protocol):
    def write(self, cmd: str) -> None: ...
    def query(self, cmd: str) -> str: ...
    def query_block(self, cmd: str) -> bytes: ...
    def close(self) -> None: ...


def _refresh_windows_path() -> None:
    """Append PATH entries from the registry that this process doesn't have yet.

    VISA vendors (Keysight, NI) add their DLL folders to the system PATH at install time.
    Processes started earlier (e.g. an editor that launches this server) keep the old PATH,
    and viOpenDefaultRM then fails with VI_ERROR_LIBRARY_NFOUND.
    """
    if sys.platform != "win32":
        return
    import winreg

    current = os.environ.get("PATH", "")
    have = {p.rstrip("\\/").lower() for p in current.split(os.pathsep) if p}
    extra = []
    keys = [
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        (winreg.HKEY_CURRENT_USER, "Environment"),
    ]
    for root, sub in keys:
        try:
            with winreg.OpenKey(root, sub) as k:
                value, _ = winreg.QueryValueEx(k, "Path")
        except OSError:
            continue
        for p in os.path.expandvars(value).split(os.pathsep):
            if p and p.rstrip("\\/").lower() not in have:
                have.add(p.rstrip("\\/").lower())
                extra.append(p)
    if extra:
        os.environ["PATH"] = os.pathsep.join([current, *extra]) if current else os.pathsep.join(extra)


def _resource_manager(visa_library: str | None):
    import pyvisa

    _refresh_windows_path()

    if visa_library:
        return pyvisa.ResourceManager(visa_library)
    try:
        return pyvisa.ResourceManager()  # system VISA (Keysight IO Libraries, NI-VISA)
    except (OSError, ValueError):
        return pyvisa.ResourceManager("@py")  # pure-Python fallback


class VisaTransport:
    def __init__(self, resource: str, visa_library: str | None = None, timeout_ms: int = 15000):
        self._rm = _resource_manager(visa_library)
        self._inst = self._rm.open_resource(resource)
        self._inst.timeout = timeout_ms
        self._inst.read_termination = "\n"
        self._inst.write_termination = "\n"
        self._inst.chunk_size = 1024 * 1024
        self.resource = resource

    def write(self, cmd: str) -> None:
        self._inst.write(cmd)

    def query(self, cmd: str) -> str:
        return self._inst.query(cmd).strip()

    def query_block(self, cmd: str) -> bytes:
        return self._inst.query_binary_values(cmd, datatype="B", container=bytes)

    def close(self) -> None:
        try:
            self._inst.close()
        finally:
            self._rm.close()


def list_resources(visa_library: str | None = None) -> list[dict[str, str]]:
    """List VISA resources and, where possible, their *IDN? strings."""
    rm = _resource_manager(visa_library)
    out = []
    try:
        for res in rm.list_resources():
            entry = {"resource": res, "idn": ""}
            try:
                inst = rm.open_resource(res)
                inst.timeout = 2000
                entry["idn"] = inst.query("*IDN?").strip()
                inst.close()
            except Exception as exc:  # noqa: BLE001 - probing unknown devices
                entry["idn"] = f"<no response: {type(exc).__name__}>"
            out.append(entry)
    finally:
        rm.close()
    return out


def find_scope(visa_library: str | None = None) -> str:
    """Return the VISA address of the first connected 2000 X-Series scope."""
    for entry in list_resources(visa_library):
        if IDN_PATTERN.search(entry["idn"]):
            return entry["resource"]
    raise RuntimeError(
        "No InfiniiVision 2000 X-Series scope found. Check the USB/LAN connection and "
        "VISA driver, or set MSOX_RESOURCE to the VISA address explicitly."
    )
