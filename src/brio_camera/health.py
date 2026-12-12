"""The host-side facts ustreamer's `/state` cannot know.

Read-only, from `/sys` and `/proc`, with every path parameterised so the test
suite can point at a temporary tree instead of the host it happens to run on.
Nothing here raises for a missing file: a field that cannot be read is `None`
and the consumer decides how to show that. The alternative - a 500 from the
whole endpoint because one sensor is absent - would turn "no CPU sensor" into
"the box is down".
"""

from __future__ import annotations

import os
from pathlib import Path

# The Brio, as reported by `lsusb` on tiny (046d:085e, "BRIO Ultra HD Webcam").
BRIO_VENDOR_ID = "046d"
BRIO_PRODUCT_ID = "085e"


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _read_float(path: Path) -> float | None:
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def cpu_temp_c(root: Path = Path("/")) -> float | None:
    """CPU temperature from hwmon, in whole-degree Celsius.

    Deliberately not `thermal_zone`: the only thermal zone on this box is the
    Wi-Fi chip, which is why the sill looks cool forever if you read that one.
    hwmon labels are preferred (`Tctl` first) and the maximum sensor wins when
    no label matches, because the hottest sensor is the one that throttles.
    """
    base = root / "sys/class/hwmon"
    try:
        entries = sorted(base.glob("hwmon*"))
    except OSError:
        return None
    labelled: dict[str, float] = {}
    plain: list[float] = []
    for hwmon in entries:
        for temp in sorted(hwmon.glob("temp*_input")):
            value = _read_float(temp)
            if value is None:
                continue
            # Millidegrees, per the hwmon ABI; guard against a driver that
            # already reports degrees so the caller never sees 39100.0.
            celsius = value / 1000.0 if value > 1000 else value
            label = _read_text(temp.with_name(temp.name.replace("_input", "_label")))
            if label:
                labelled[label] = celsius
            else:
                plain.append(celsius)
    for preferred in ("Tctl", "Package id 0", "Tdie"):
        if preferred in labelled:
            return round(labelled[preferred], 1)
    candidates = list(labelled.values()) + plain
    if not candidates:
        return None
    return round(max(candidates), 1)


def load1() -> float | None:
    try:
        return round(os.getloadavg()[0], 2)
    except OSError:
        return None


def disk_free_gb(path: Path = Path("/")) -> float | None:
    try:
        usage = os.statvfs(path)
    except OSError:
        return None
    return round(usage.f_bavail * usage.f_frsize / 1024**3, 1)


def default_nic(root: Path = Path("/")) -> str | None:
    """The interface carrying the default route.

    Read from `/proc/net/route` rather than a socket call so the answer is the
    same in a test tree, and so an interface that is up but not the default
    (docker0, tailscale0) cannot win by being first.
    """
    raw = _read_text(root / "proc/net/route")
    if not raw:
        return None
    for line in raw.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 3:
            continue
        iface, destination, flags = fields[0], fields[1], fields[3] if len(fields) > 3 else ""
        if destination == "00000000" and flags != "0000":
            return iface
    return None


def nic_mbps(root: Path = Path("/"), iface: str | None = None) -> int | None:
    """Link speed in Mb/s, from `/sys/class/net/<iface>/speed`.

    Newer kernels report `-1` for an interface that cannot answer (a Wi-Fi
    chip or a `tailscale0` device), so anything non-positive reads as unknown
    rather than as a 1 Mb link.
    """
    iface = iface or default_nic(root)
    if not iface:
        return None
    value = _read_float(root / "sys/class/net" / iface / "speed")
    if value is None or value <= 0:
        return None
    return int(value)


def camera_node(root: Path = Path("/"), device: str = "/dev/video0") -> Path | None:
    """The `/sys/class/video4linux` entry for `device`, if the node exists."""
    name = Path(device).name
    node = root / "sys/class/video4linux" / name
    return node if node.exists() else None


def camera_present(root: Path = Path("/"), device: str = "/dev/video0") -> bool:
    node = camera_node(root, device)
    if node is None:
        return False
    return _read_text(node / "name") is not None


def brio_usb_speed(root: Path = Path("/"), device: str = "/dev/video0") -> str | None:
    """Negotiated link speed of the camera's USB device, e.g. `5000M`.

    Walked from the V4L2 node up to the USB device rather than parsed from
    `lsusb -t`: same answer, no subprocess, and it still works when someone
    unplugs the adapter but leaves the device node behind.
    """
    node = (root / "sys/class/video4linux" / Path(device).name / "device").resolve()
    if not str(node).startswith(str((root / "sys").resolve())):
        return None
    for candidate in [node, *node.parents]:
        speed = _read_float(candidate / "speed")
        if speed is not None and speed > 0:
            return f"{int(speed)}M"
    return None


def snapshot(root: Path = Path("/"), device: str = "/dev/video0") -> dict[str, object]:
    """The `/` payload: one object the viewer merges into its status strip."""
    iface = default_nic(root)
    return {
        "cpu_temp_c": cpu_temp_c(root),
        "load1": load1(),
        "disk_free_gb": disk_free_gb(root),
        "nic": iface,
        "nic_mbps": nic_mbps(root, iface),
        "camera_present": camera_present(root, device),
        "brio_usb_speed": brio_usb_speed(root, device),
    }
