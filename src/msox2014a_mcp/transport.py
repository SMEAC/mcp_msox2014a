"""Instrument I/O: a minimal transport protocol plus a PyVISA implementation.

The driver only needs five primitives (write, query, binary query, binary
write, device clear). Anything that implements :class:`Transport` can stand in
for the real instrument - the simulator does exactly that.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Protocol, runtime_checkable

log = logging.getLogger(__name__)

#: Keysight/Agilent USB vendor ID.
AGILENT_USB_VID = "0x0957"


@runtime_checkable
class Transport(Protocol):
    resource: str
    timeout_s: float

    def write(self, cmd: str) -> None: ...
    def query(self, cmd: str) -> str: ...
    def query_binary(self, cmd: str) -> bytes: ...
    def write_binary(self, cmd: str, data: bytes) -> None: ...
    def clear(self) -> None: ...
    def close(self) -> None: ...


# --------------------------------------------------------------------------
# PyVISA
# --------------------------------------------------------------------------

def _resource_manager(library: str | None = None):
    """Open a VISA ResourceManager.

    ``library`` (or env ``MSOX_VISA_LIBRARY``) may be ``"@ivi"`` (vendor VISA
    e.g. Keysight IO Libraries / NI-VISA), ``"@py"`` (pure-Python pyvisa-py,
    needs libusb for USB), or a path to a VISA DLL. If unset, vendor VISA is
    tried first and pyvisa-py is used as a fallback.
    """
    import pyvisa

    library = library if library is not None else os.environ.get("MSOX_VISA_LIBRARY", "")
    if library:
        return pyvisa.ResourceManager(library)
    try:
        return pyvisa.ResourceManager()
    except (OSError, ValueError, pyvisa.errors.VisaIOError) as exc:  # vendor VISA missing or broken
        log.info("Vendor VISA not available (%s); falling back to pyvisa-py", exc)
        return pyvisa.ResourceManager("@py")


def list_visa_resources(library: str | None = None, query: str = "?*::INSTR") -> list[str]:
    rm = _resource_manager(library)
    try:
        return list(rm.list_resources(query))
    finally:
        try:
            rm.close()
        except Exception:  # pragma: no cover
            pass


def is_agilent_usb(resource: str) -> bool:
    parts = resource.upper().split("::")
    return resource.upper().startswith("USB") and len(parts) > 1 and parts[1].lower() == AGILENT_USB_VID


class VisaTransport:
    """PyVISA-backed transport for USBTMC or LAN (VXI-11 / HiSLIP / socket)."""

    def __init__(self, resource: str, timeout_s: float = 10.0, library: str | None = None):
        import pyvisa

        self._pyvisa = pyvisa
        self.resource = resource
        self._rm = _resource_manager(library)
        self._inst = self._rm.open_resource(resource)
        self._inst.read_termination = "\n"
        self._inst.write_termination = "\n"
        self._inst.chunk_size = 1024 * 1024
        self.timeout_s = timeout_s
        self._lock = threading.RLock()

    # pyvisa timeout is in ms
    @property
    def timeout_s(self) -> float:
        return self._inst.timeout / 1000.0

    @timeout_s.setter
    def timeout_s(self, value: float) -> None:
        self._inst.timeout = int(value * 1000)

    def _wrap(self, fn, *args, **kwargs):
        try:
            with self._lock:
                return fn(*args, **kwargs)
        except self._pyvisa.errors.VisaIOError as exc:
            if exc.error_code == self._pyvisa.constants.StatusCode.error_timeout:
                raise TimeoutError(f"VISA timeout on {self.resource}: {args[0] if args else ''}") from exc
            raise

    def write(self, cmd: str) -> None:
        self._wrap(self._inst.write, cmd)

    def query(self, cmd: str) -> str:
        return self._wrap(self._inst.query, cmd).strip()

    def query_binary(self, cmd: str) -> bytes:
        return self._wrap(
            self._inst.query_binary_values, cmd, datatype="B", container=bytes
        )

    def write_binary(self, cmd: str, data: bytes) -> None:
        self._wrap(self._inst.write_binary_values, cmd, list(data), datatype="B")

    def clear(self) -> None:
        try:
            with self._lock:
                self._inst.clear()
        except Exception as exc:  # pragma: no cover - best effort
            log.warning("Device clear failed: %s", exc)

    def close(self) -> None:
        try:
            self._inst.close()
        finally:
            self._rm.close()
