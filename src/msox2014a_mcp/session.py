"""Process-wide connection state shared by all MCP tools."""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any

from .driver import Capture, MSOX2014A
from .simulator import SimulatedTransport
from .transport import VisaTransport, is_agilent_usb, list_visa_resources

log = logging.getLogger(__name__)

SIM_RESOURCES = ("SIM", "SIM::MSOX2014A::INSTR", "SIMULATOR")
MODEL_HINTS = ("MSO-X 2014A", "MSOX2014A", "DSO-X 20", "MSO-X 20")


def _is_sim(resource: str) -> bool:
    return resource.strip().upper() in SIM_RESOURCES


class Session:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.scope: MSOX2014A | None = None
        self.resource: str | None = None
        self.last_capture: Capture | None = None

    # ---- configuration --------------------------------------------------

    @property
    def capture_dir(self) -> Path:
        d = Path(os.environ.get("MSOX_MCP_CAPTURE_DIR") or Path.home() / "msox2014a_captures")
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def simulated(self) -> bool:
        return self.resource is not None and _is_sim(self.resource)

    # ---- discovery ------------------------------------------------------

    def discover(self, probe: bool = True) -> dict[str, Any]:
        found: list[dict[str, Any]] = []
        error = None
        try:
            resources = list_visa_resources()
        except Exception as exc:  # no VISA backend at all
            resources = []
            error = f"VISA enumeration failed: {exc}"
        for r in resources:
            entry: dict[str, Any] = {"resource": r, "agilent_usb": is_agilent_usb(r)}
            if probe and (is_agilent_usb(r) or r.upper().startswith("TCPIP")):
                try:
                    t = VisaTransport(r, timeout_s=2.0)
                    try:
                        entry["idn"] = t.query("*IDN?")
                    finally:
                        t.close()
                except Exception as exc:
                    entry["idn_error"] = str(exc)
            found.append(entry)
        found.append({"resource": "SIM", "idn": "Built-in simulator (no hardware needed)"})
        return {"resources": found, "error": error,
                "connected": self.resource, "env_MSOX_RESOURCE": os.environ.get("MSOX_RESOURCE")}

    def _auto_resource(self) -> str:
        env = os.environ.get("MSOX_RESOURCE")
        if env:
            return env
        info = self.discover(probe=True)
        real = [e for e in info["resources"] if e["resource"] != "SIM"]
        for e in real:
            if any(h in e.get("idn", "") for h in MODEL_HINTS):
                return e["resource"]
        for e in real:
            if e.get("agilent_usb"):
                return e["resource"]
        raise RuntimeError(
            "No MSO-X 2014A found. Connect it via USB (rear 'device' port) and install "
            "Keysight IO Libraries Suite (or libusb for pyvisa-py), give a resource string "
            "explicitly, or use resource='SIM' for the simulator. "
            f"Resources seen: {[e['resource'] for e in real] or 'none'}"
            + (f" ({info['error']})" if info["error"] else "")
        )

    # ---- connection -----------------------------------------------------

    def connect(self, resource: str | None = None, timeout_s: float = 10.0) -> dict[str, Any]:
        with self.lock:
            self.disconnect()
            resource = resource or self._auto_resource()
            if _is_sim(resource):
                transport = SimulatedTransport()
                resource = transport.resource
            else:
                transport = VisaTransport(resource, timeout_s=timeout_s)
            scope = MSOX2014A(transport)
            try:
                idn = scope.identify()
                scope.clear_status()
            except Exception:
                transport.close()
                raise
            self.scope, self.resource = scope, resource
            if not any(h.replace(" ", "") in idn["model"].replace(" ", "") for h in MODEL_HINTS):
                log.warning("Connected instrument %s is not an MSO-X 2014A", idn["model"])
            return {"connected": True, "resource": resource, "simulated": self.simulated, "identity": idn}

    def disconnect(self) -> bool:
        with self.lock:
            if self.scope is None:
                return False
            try:
                self.scope.close()
            finally:
                self.scope, self.resource = None, None
            return True

    def require(self) -> MSOX2014A:
        """Return the connected scope, auto-connecting from MSOX_RESOURCE if set."""
        with self.lock:
            if self.scope is None:
                if os.environ.get("MSOX_RESOURCE"):
                    self.connect(os.environ["MSOX_RESOURCE"])
                else:
                    raise RuntimeError(
                        "Not connected. Call scope_device(operation='connect') first "
                        "(resource='SIM' for the simulator)."
                    )
            assert self.scope is not None
            return self.scope


SESSION = Session()
