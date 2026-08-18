#!/usr/bin/env python3
"""Arm a watcher that flashes the SP-1 the instant its bootloader enumerates.

The boot-mode window is ~67 s of wall clock from plug-in / reset and does not
extend, so the whole point here is to spend none of it on human reaction time:
the image is read and validated *before* the device appears, and the flash
starts within ~20 ms of the port showing up.

Detection is unambiguous — see sp1_ports.py. Any serial port with USB VID
0x2367 is, by construction, the SP-1 bootloader.

This does not reimplement the flash. It waits, resolves a port, and calls
sp1_flash.flash_image() in-process, which owns every image guard and every
destructive opcode. In-process on purpose: there is no interpreter path,
virtualenv or subprocess to get wrong on a machine that is not the one this
was written on.

  ./sp1_autoflash.py firmware.bin              # arm and wait, then flash
  ./sp1_autoflash.py firmware.bin --dry-run    # detect and report, send nothing
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sp1_flash
import sp1_ports

POLL = 0.02


def log(msg=""):
    sp1_flash.log(f"[{time.strftime('%H:%M:%S')}] {msg}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image")
    ap.add_argument("--dry-run", action="store_true",
                    help="detect and report the port, but do not flash")
    ap.add_argument("--timeout", type=float, default=3600.0,
                    help="seconds to stay armed (default 3600)")
    ap.add_argument("--allow-present", action="store_true",
                    help="arm even if a bootloader port is already present, "
                         "and flash it immediately (the window is already "
                         "running — you are trusting your own stopwatch)")
    sp1_flash.add_common_args(ap)
    args = ap.parse_args()

    if args.log is not None:
        sp1_flash.set_log_path(args.log or None)

    if not os.path.exists(args.image):
        raise SystemExit(f"image not found: {args.image}")

    pre = sp1_ports.find_bootloader()
    if pre and not args.allow_present:
        raise SystemExit(
            f"an SP-1 bootloader port is ALREADY present ({pre}). Refusing to "
            f"arm — unplug/reset it first, so the flash is triggered by an "
            f"entry into boot mode you can time the ~67 s window from. "
            f"(--allow-present overrides; sp1_flash.py --yes-i-know flashes it "
            f"directly.)")

    # Validate before arming, not inside the window. check_image() aborts on
    # anything that would put wrong bytes in flash, and it costs nothing here.
    log(f"######## sp1 autoflash {time.strftime('%Y-%m-%d %H:%M:%S')} ########")
    data = sp1_flash.prepare(args.image, args.chunk_delay, args.page_delay)

    log(f"armed. image: {args.image} ({len(data)} B)")
    log(f"watching for a VID {sp1_ports.TE_VID:04x} CDC port, "
        f"polling every {POLL*1000:.0f} ms")
    log("put the device into boot mode now.")

    t0 = time.time()
    port = pre
    while not port and time.time() - t0 < args.timeout:
        port = sp1_ports.find_bootloader()
        if not port:
            time.sleep(POLL)
    if not port:
        log("timed out; nothing appeared. Nothing was sent.")
        return 1

    t_seen = time.time()
    log(f"DETECTED {port} after {t_seen-t0:.1f}s of waiting — "
        f"the ~67 s boot-mode window is now running")

    # On Linux the /dev/serial/by-id link is created by udev a moment after the
    # tty node itself, so re-resolve once it has had time to land. Never trust
    # a ttyACM *number*: a monitor holding the old one collides with the flash.
    time.sleep(0.25)
    port = sp1_ports.find_bootloader() or port
    log(f"port: {port}")

    if args.dry_run:
        log("DRY RUN — port resolved, nothing destructive sent.")
        return 0

    rc = sp1_flash.flash_image(data, port, wait=10.0,
                               chunk_delay=args.chunk_delay,
                               page_delay=args.page_delay,
                               format_timeout=args.format_timeout,
                               exit_bootloader=args.exit_bootloader)
    log(f"flash returned {rc} at +{time.time()-t_seen:.1f}s into the window")
    return rc


if __name__ == "__main__":
    sys.exit(main())
