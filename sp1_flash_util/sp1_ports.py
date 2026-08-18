#!/usr/bin/env python3
"""Find the SP-1's bootloader serial port, on Linux, macOS or Windows.

Detection is unambiguous. The SP-1 only exposes a CDC ACM interface in boot
mode -- normal mode is a vendor-specific interface with zero endpoints and no
device node. So *any* serial port whose USB vendor ID is 0x2367 is, by
construction, the bootloader.

This uses pyserial's list_ports rather than sysfs, which is what makes it
portable: pyserial reads the VID from sysfs on Linux, IOKit on macOS and
SetupAPI on Windows, and hands back the same ListPortInfo either way.

On Linux the resulting /dev/ttyACM<N> is then upgraded to its stable
/dev/serial/by-id/... path when one exists, because the ACM number is not
stable across enumerations and a monitor holding the old number will collide
with the flash. Elsewhere the device path is already stable and is returned
as-is.
"""
import glob
import os

TE_VID = 0x2367          # Teenage Engineering; bootloader enumerates as 2367:1701
CP_VID = 0x1209          # generic/pid.codes -- CircuitPython on this board is 1209:0001


def _comports():
    from serial.tools import list_ports
    return list(list_ports.comports())


def stable_path(device):
    """Linux: prefer /dev/serial/by-id/... . Other platforms: unchanged."""
    if not device or not device.startswith("/dev/"):
        return device
    try:
        target = os.path.realpath(device)
        for link in sorted(glob.glob("/dev/serial/by-id/*")):
            if os.path.realpath(link) == target:
                return link
    except OSError:
        pass
    return device


def find_bootloader(vid=TE_VID):
    """Return the stable path of the first VID-matching port, or None."""
    for p in sorted(_comports(), key=lambda p: p.device):
        if p.vid == vid:
            return stable_path(p.device)
    return None


def describe_ports():
    """Human-readable inventory of every serial port, for --list-ports."""
    rows = []
    for p in sorted(_comports(), key=lambda p: p.device):
        vid = f"{p.vid:04x}" if p.vid is not None else "----"
        pid = f"{p.pid:04x}" if p.pid is not None else "----"
        tag = ""
        if p.vid == TE_VID:
            tag = "  <-- SP-1 BOOTLOADER"
        elif p.vid == CP_VID:
            tag = "  <-- CircuitPython (normal mode, not flashable)"
        rows.append(f"  {p.device:<28} {vid}:{pid}  {p.description}{tag}")
    return rows or ["  (no serial ports found)"]


if __name__ == "__main__":
    print("serial ports:")
    for row in describe_ports():
        print(row)
    hit = find_bootloader()
    print(f"\nbootloader: {hit if hit else 'not present'}")
