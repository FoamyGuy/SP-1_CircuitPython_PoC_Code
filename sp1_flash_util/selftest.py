#!/usr/bin/env python3
"""No-hardware sanity check. Run this first on a machine you just copied to.

Covers the parts that can be wrong without a device attached: pyserial is
importable and new enough, port enumeration works, the COBS/CRC framing
round-trips, the chunk plan tiles the image exactly, and the image guards
accept a good vector table and reject the bad ones.

  ./selftest.py        # or: ./venv/bin/python selftest.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sp1_protocol as sp1
import sp1_flash
import sp1_ports

FAILS = []


def check(name, fn):
    try:
        detail = fn()
    except Exception as e:
        FAILS.append(name)
        print(f"  FAIL  {name}: {type(e).__name__}: {e}")
    else:
        print(f"  ok    {name}{'  ' + detail if detail else ''}")


def good_image(size=9000):
    """A minimal image the guards must accept: plausible vector table + fill."""
    head = (0x20040000).to_bytes(4, "little") + (0x20001 | 0).to_bytes(4, "little")
    return head + bytes(range(256)) * ((size - 8) // 256 + 1)


def t_pyserial():
    import serial
    major = int(serial.__version__.split(".")[0])
    minor = int(serial.__version__.split(".")[1])
    assert (major, minor) >= (3, 5), f"pyserial {serial.__version__} < 3.5"
    return f"pyserial {serial.__version__}"


def t_ports():
    rows = sp1_ports.describe_ports()
    return f"{len(rows)} port line(s); bootloader: {sp1_ports.find_bootloader()}"


def t_framing():
    for cmd, pl in ((0x52, b""), (0x62, b""), (0x45, bytes(range(240)))):
        pkt = sp1.build_packet(cmd, pl, seq=1)
        body = bytes([sp1.MAGIC, 1, cmd, len(pl)]) + pl
        assert sp1.cobs_decode(pkt) == body + bytes([sp1.crc8(body)])
        assert pkt[-1] == 0 and 0 not in pkt[:-1], "delimiter invariant violated"
        r = sp1.parse_response(pkt)
        assert r and r["cmd"] == cmd and r["crc_ok"] and bytes(r["payload"]) == pl
    return "COBS + CRC8 round-trip"


def t_chunk_plan():
    for size in (1, 240, 241, 4096, 4097, 9000, 363212):
        chunks = sp1_flash.chunk_plan(size)
        assert sum(n for _, _, _, n in chunks) == size, f"coverage at {size}"
        seen = 0
        for _, addr, off, n in chunks:
            assert off == seen, f"gap/overlap at {size}"
            assert addr == sp1.FLASH_START + off, f"address at {size}"
            assert n <= sp1.FW_CHUNK_SIZE
            seen += n
        # no chunk may straddle a 4 KB page boundary
        for _, _, off, n in chunks:
            assert off // sp1.FW_PAGE_SIZE == (off + n - 1) // sp1.FW_PAGE_SIZE
    return "coverage, ordering and page alignment"


def t_image_accept():
    sp1_flash.set_log_path(None)          # quiet: check_image() logs as it goes
    pages = sp1_flash.check_image(good_image(), "<synthetic>")
    assert pages == 3, pages
    return "a plausible image validates"


def t_image_reject():
    def rejects(data, why):
        try:
            sp1_flash.check_image(data, "<synthetic>")
        except SystemExit:
            return
        raise AssertionError(f"accepted an image it must reject: {why}")

    rejects(b"", "empty")
    rejects(b"\x00" * 4, "too short for a vector table")
    rejects((0).to_bytes(4, "little") + (0x20001).to_bytes(4, "little") + b"\x00" * 64,
            "SP not in RAM")
    rejects((0x20040000).to_bytes(4, "little") + (0x00001).to_bytes(4, "little")
            + b"\x00" * 64, "reset handler outside the app region")
    rejects((0x20040000).to_bytes(4, "little") + (0x20000).to_bytes(4, "little")
            + b"\x00" * 64, "no thumb bit")
    rejects(good_image(sp1.FLASH_END - sp1.FLASH_START + 4096), "over-size")
    return "empty / short / bad SP / bad reset / no thumb bit / over-size"


def t_estimate():
    chunks = sp1_flash.chunk_plan(363212)
    est, frame, wire = sp1_flash.estimate(chunks, 0.005, 0.100)
    assert len(chunks) == 1596, len(chunks)
    assert 18 < est < 30, est          # the measured CircuitPython flash was ~21 s
    assert frame == 255, frame         # 4 hdr + 8 addr/seq + 240 + crc, COBS + delimiter
    return f"{len(chunks)} chunks, ETA {est:.0f}s, {frame} B frames"


if __name__ == "__main__":
    print("sp1_flash_util selftest (no hardware needed)")
    for name, fn in [
        ("pyserial", t_pyserial),
        ("port enumeration", t_ports),
        ("protocol framing", t_framing),
        ("chunk plan", t_chunk_plan),
        ("image guards accept", t_image_accept),
        ("image guards reject", t_image_reject),
        ("write-phase estimate", t_estimate),
    ]:
        check(name, fn)
    print("\nFAILED" if FAILS else "\nall good")
    sys.exit(1 if FAILS else 0)
