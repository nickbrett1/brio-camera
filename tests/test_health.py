"""Health JSON against a temporary /sys and /proc tree.

The point of these tests is the two mistakes this file exists to avoid: reading
`thermal_zone` (the Wi-Fi chip) instead of hwmon (the CPU), and treating a
`-1` link speed as a 1 Mb link.
"""

from __future__ import annotations

from pathlib import Path

from brio_camera import health


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _hwmon(root: Path, *, label: str | None, milli: int, index: int = 1) -> None:
    base = root / "sys/class/hwmon" / f"hwmon{index}"
    _write(base / "temp1_input", f"{milli}\n")
    if label:
        _write(base / "temp1_label", f"{label}\n")


def test_cpu_temp_prefers_tctl_and_converts_millidegrees(tmp_path):
    _hwmon(tmp_path, label="Tctl", milli=47400, index=1)
    _hwmon(tmp_path, label="edge", milli=99000, index=2)
    assert health.cpu_temp_c(tmp_path) == 47.4


def test_cpu_temp_falls_back_to_the_hottest_sensor(tmp_path):
    _hwmon(tmp_path, label=None, milli=41000, index=1)
    _hwmon(tmp_path, label=None, milli=52000, index=2)
    assert health.cpu_temp_c(tmp_path) == 52.0


def test_cpu_temp_absent_is_none_not_zero(tmp_path):
    assert health.cpu_temp_c(tmp_path) is None


def test_temperature_already_in_degrees_is_not_divided(tmp_path):
    _hwmon(tmp_path, label="Tctl", milli=47)
    assert health.cpu_temp_c(tmp_path) == 47.0


def test_default_nic_reads_the_default_route(tmp_path):
    _write(
        tmp_path / "proc/net/route",
        "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
        "docker0\t00000000\t00000000\t0000\t0\t0\t0\t00000000\t0\t0\t0\n"
        "enxec1ac315bb98\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
        "tailscale0\t0101A8C0\t00000000\t0001\t0\t0\t0\tFFFFFFFF\t0\t0\t0\n",
    )
    assert health.default_nic(tmp_path) == "enxec1ac315bb98"


def test_nic_mbps_reads_sysfs(tmp_path):
    _write(tmp_path / "sys/class/net/enp1s0f0/speed", "1000\n")
    assert health.nic_mbps(tmp_path, "enp1s0f0") == 1000


def test_nic_mbps_rejects_the_unknown_speed_sentinel(tmp_path):
    _write(tmp_path / "sys/class/net/wlp2s0/speed", "-1\n")
    assert health.nic_mbps(tmp_path, "wlp2s0") is None


def test_camera_present_requires_the_sysfs_entry(tmp_path):
    assert health.camera_present(tmp_path, "/dev/video0") is False
    _write(tmp_path / "sys/class/video4linux/video0/name", "BRIO Ultra HD Webcam\n")
    assert health.camera_present(tmp_path, "/dev/video0") is True


def test_brio_usb_speed_walks_up_to_the_usb_device(tmp_path):
    """The USB device is two levels above the interface dir; `speed` lives there."""
    _write(tmp_path / "sys/devices/pci0000:04/4-4/4-4:1.0/uevent", "DEVTYPE=usb_interface\n")
    _write(tmp_path / "sys/devices/pci0000:04/4-4/speed", "5000\n")
    link = tmp_path / "sys/class/video4linux/video0"
    link.mkdir(parents=True)
    (link / "device").symlink_to(tmp_path / "sys/devices/pci0000:04/4-4/4-4:1.0")
    assert health.brio_usb_speed(tmp_path, "/dev/video0") == "5000M"


def test_brio_usb_speed_is_none_when_never_reported(tmp_path):
    (tmp_path / "sys/class/video4linux/video0").mkdir(parents=True)
    (tmp_path / "sys/class/video4linux/video0/device").symlink_to(tmp_path / "sys/devices/4-4/4-4:1.0")
    (tmp_path / "sys/devices/4-4/4-4:1.0").mkdir(parents=True)
    assert health.brio_usb_speed(tmp_path, "/dev/video0") is None


def test_snapshot_is_one_object_with_every_contract_field(tmp_path):
    _hwmon(tmp_path, label="Tctl", milli=39100)
    _write(tmp_path / "sys/class/video4linux/video0/name", "BRIO Ultra HD Webcam\n")
    payload = health.snapshot(tmp_path)
    assert set(payload) == {
        "cpu_temp_c",
        "load1",
        "disk_free_gb",
        "nic",
        "nic_mbps",
        "camera_present",
        "brio_usb_speed",
    }
    assert payload["cpu_temp_c"] == 39.1
    assert payload["camera_present"] is True
    assert payload["disk_free_gb"] > 0
