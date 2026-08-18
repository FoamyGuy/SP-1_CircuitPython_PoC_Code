#!/usr/bin/env python3
"""Flash an application image to the SP-1 app slot (0x20000-0xFF000).

A faithful port of the flash sequence in the solderless.engineering WebSerial
client's firmware.js, with these safety properties:

  * every destructive opcode is gated behind an explicit --yes-i-know
  * the image is checked against the region *and* the reserved bootloader
    settings page at 0xFF000 before a single byte is sent
  * the write counter (C) is logged before and after
  * every phase is timed, because boot mode is a hard ~67 s of wall clock

Sequence, per firmware.js:

  R  0x52  status          -> 0x53      (if state "10510", send 0x51 and wait
                                         for the device to re-enumerate)
  F  0x46  format/erase    -> 0x47
  E  0x45  write chunk     -> no reply  (le32 seq | le32 addr | <=240 B data)
  H  0x48  commit(lastPage)-> 0x49      (returns the chunk counter)
  H  0x48  finalize(count) -> 0x49
  P  0x50  exit bootloader -> (device restarts)

Default mode is a dry run: it parses and validates the image, prints the
full plan and a wire-time estimate, and touches no hardware.

  ./sp1_flash.py firmware.bin                # dry run, no device contact
  ./sp1_flash.py firmware.bin --yes-i-know   # for real, autodetecting the port
  ./sp1_flash.py --list-ports                # what is plugged in right now
"""
import argparse
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sp1_protocol as sp1
import sp1_ports

# Opcodes used here. The reply opcode is always the request + 1.
CMD_STATUS = 0x52          # R -> 0x53
CMD_RESET = 0x51           # Q  (reset to bootloader; no reply expected)
CMD_FORMAT = 0x46          # F -> 0x47   DESTRUCTIVE: erases the app region
CMD_WRITE_CHUNK = 0x45     # E    no reply
CMD_COMMIT = 0x48          # H -> 0x49
CMD_EXIT_BOOTLOADER = 0x50 # P
CMD_WRITE_COUNTER = 0x43   # C -> 0x44

STATE_TRANSFER = "10510"
STATE_BOOT = "00100"

# Measured per-chunk transfer time from a flash of sp1_looper.bin: 476 chunks
# in 6.0 s wall clock, of which 4.85 s was our own pacing, leaving ~2.4 ms per
# chunk actually on the wire.
#
# This replaces an 8N1-at-115200 model that predicted 22 ms per chunk. That
# model was simply wrong: this is native USB CDC and the baud parameter is
# nominal, so the "wire" is a USB bulk transfer, not a UART.
SECONDS_PER_CHUNK = 0.0024

DEFAULTS = dict(
    chunk_delay=0.005,
    page_delay=0.100,
    format_timeout=5000,
    exit_bootloader=True,
)


# --------------------------------------------------------------------- log

def default_log_path():
    """Next to this script when that is writable, else the temp dir.

    A copied-out tool can easily land somewhere read-only (a shared drive, a
    mounted image); losing the log is not a reason to lose the flash.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    if os.access(here, os.W_OK):
        return os.path.join(here, "sp1_flash.log")
    return os.path.join(tempfile.gettempdir(), "sp1_flash.log")


LOG_PATH = default_log_path()


def set_log_path(path):
    global LOG_PATH
    LOG_PATH = path


def log(msg=""):
    print(msg, flush=True)
    if not LOG_PATH:
        return
    try:
        with open(LOG_PATH, "a") as f:
            f.write(str(msg) + "\n")
    except OSError:
        pass


# ------------------------------------------------------------------ image

def le32(v):
    return v.to_bytes(4, "little")


def check_image(data, path):
    """Validate size, placement and the Cortex-M vector table.

    Returns the page count. Raises SystemExit with a reason on anything that
    would put bytes where they must not go.
    """
    size = len(data)
    region = sp1.FLASH_END - sp1.FLASH_START
    if size == 0:
        raise SystemExit("image is empty")
    if size > region:
        raise SystemExit(
            f"image is {size} B; the app region 0x{sp1.FLASH_START:05X}-"
            f"0x{sp1.FLASH_END:05X} holds only {region} B")

    pages = (size + sp1.FW_PAGE_SIZE - 1) // sp1.FW_PAGE_SIZE
    last_page = sp1.FIRST_PAGE + pages - 1
    if last_page > sp1.LAST_PAGE:
        raise SystemExit(
            f"image spans up to page 0x{last_page:02X}; 0x{sp1.LAST_PAGE:02X} "
            f"is the last writable page (0xFF000 is the bootloader settings "
            f"page and must never be written)")

    # Cortex-M vector table: [0] initial SP, [1] reset handler (thumb, so odd).
    if size < 8:
        raise SystemExit("image is too short to contain a vector table")
    sp_init = int.from_bytes(data[0:4], "little")
    reset = int.from_bytes(data[4:8], "little")
    problems = []
    if not (0x20000000 <= sp_init <= 0x20040000):
        problems.append(f"initial SP 0x{sp_init:08X} is not in nRF52840 RAM "
                        f"(0x20000000-0x20040000)")
    if not (sp1.FLASH_START <= (reset & ~1) < sp1.FLASH_END):
        problems.append(f"reset handler 0x{reset:08X} is not inside the app "
                        f"region — image is probably linked for the wrong base")
    if not reset & 1:
        problems.append(f"reset handler 0x{reset:08X} has no thumb bit set")
    if problems:
        for p in problems:
            log(f"  !! {p}")
        raise SystemExit("image does not look like a valid app-slot image; "
                         "refusing to flash")

    log(f"image     {path}")
    log(f"  size    {size} B ({size/1024:.1f} KB), {pages} pages "
        f"0x{sp1.FIRST_PAGE:02X}-0x{last_page:02X}")
    log(f"  maps to 0x{sp1.FLASH_START:05X}-0x{sp1.FLASH_START+size:05X} "
        f"({region-size} B of region left over)")
    log(f"  vectors SP=0x{sp_init:08X}  reset=0x{reset:08X}  (plausible)")
    return pages


def chunk_plan(size):
    """(page index, address, offset, length) for every chunk, in send order.

    Chunks never straddle a 4 KB page: the device latches a page buffer and
    commits it at the boundary, which is also where the long pacing delay goes.
    """
    out = []
    pages = (size + sp1.FW_PAGE_SIZE - 1) // sp1.FW_PAGE_SIZE
    for pg in range(pages):
        base = pg * sp1.FW_PAGE_SIZE
        page_len = min(sp1.FW_PAGE_SIZE, size - base)
        for off in range(0, page_len, sp1.FW_CHUNK_SIZE):
            n = min(sp1.FW_CHUNK_SIZE, page_len - off)
            out.append((pg, sp1.FLASH_START + base + off, base + off, n))
    return out


def estimate(chunks, chunk_delay, page_delay):
    """Wall-clock estimate for the write phase.

    Each chunk is flushed before we sleep, deliberately: the pacing has to be
    device-facing. If we let the kernel buffer absorb it, we would "send" a
    500 KB image in 11 s while the wire took 51 s, and the 100 ms page-boundary
    pause the device needs to commit a page buffer would vanish into the
    buffer. So wire time and delay add rather than overlap.
    """
    frame = len(sp1.build_packet(sp1.CMD_DESTRUCTIVE["FW_WRITE_CHUNK"],
                                 bytes(8 + sp1.FW_CHUNK_SIZE)))
    wire = SECONDS_PER_CHUNK
    per_chunk = wire + chunk_delay
    boundaries = len({c[0] for c in chunks}) - 1
    return len(chunks) * per_chunk + boundaries * page_delay, frame, wire


# ----------------------------------------------------------------- device

def port_present(path):
    """True if `path` is openable-in-principle right now.

    POSIX device nodes are files; Windows COM names are not, so fall back to
    asking pyserial what it can see.
    """
    if os.path.exists(path):
        return True
    try:
        from serial.tools import list_ports
        return any(p.device == path for p in list_ports.comports())
    except Exception:
        return False


def wait_for_port(path, timeout=120.0):
    t0 = time.time()
    while not port_present(path):
        if time.time() - t0 > timeout:
            return False
        time.sleep(0.05)
    time.sleep(0.25)  # let the CDC interface settle before opening
    return True


def expect(dev, cmd, payload=b"", reply=None, timeout_ms=3000, what=""):
    """Send a command and require a good CRC and the expected reply opcode."""
    r = dev.send(cmd, payload, timeout_ms=timeout_ms)
    if r is None:
        raise SystemExit(f"{what}: no response to 0x{cmd:02X}")
    if r["cmd"] == 0xFF:
        msg = bytes(r["payload"][4:]).decode("ascii", "replace")
        raise SystemExit(f"{what}: device error {msg!r} "
                         f"(status={bytes(r['payload'][:4]).hex()})")
    if not r["crc_ok"]:
        raise SystemExit(f"{what}: bad CRC on reply to 0x{cmd:02X}")
    if reply is not None and r["cmd"] != reply:
        raise SystemExit(f"{what}: expected reply 0x{reply:02X}, "
                         f"got 0x{r['cmd']:02X}")
    return r


def read_counter(dev, when):
    """Log the device's write counter. Advisory only — never fatal."""
    try:
        r = dev.send(CMD_WRITE_COUNTER, b"", timeout_ms=1500)
    except Exception as e:
        log(f"  write counter ({when}): unavailable [{e}]")
        return None
    if not r or len(r["payload"]) < 4:
        log(f"  write counter ({when}): no/short reply")
        return None
    v = int.from_bytes(r["payload"][:4], "little")
    log(f"  write counter ({when}): {v}")
    return v


def send_chunk(dev, payload):
    """Write one E chunk, no reply expected.

    Deliberately not sp1.SP1.send(): that resets the input buffer before every
    write, which would discard any error the device raised about the *previous*
    chunk before drain_notices() could see it. Flushing is kept — see
    estimate() for why the pacing must be device-facing.
    """
    pkt = sp1.build_packet(CMD_WRITE_CHUNK, payload, dev.seq)
    dev.seq = (dev.seq + 1) & 0xFF
    dev.s.write(pkt)
    dev.s.flush()


def drain_notices(dev, label):
    """Report anything the device volunteered while we were streaming chunks.

    The JS client discards this. A NAK during the write phase is exactly the
    kind of thing worth seeing, so surface it rather than flashing on blind.
    """
    try:
        n = dev.s.in_waiting
        if not n:
            return
        raw = dev.s.read(n)
    except Exception:
        return
    log(f"  [{label}] device sent {len(raw)} unsolicited bytes: "
        f"{raw[:64].hex(' ')}{' ...' if len(raw) > 64 else ''}")
    for frame in raw.split(b"\x00"):
        if not frame:
            continue
        r = sp1.parse_response(frame + b"\x00")
        if r and r["cmd"] == 0xFF:
            log(f"  [{label}] ERROR frame: "
                f"{bytes(r['payload'][4:]).decode('ascii', 'replace')!r}")


# ------------------------------------------------------------------- flash

def flash(dev, data, port, chunk_delay=DEFAULTS["chunk_delay"],
          page_delay=DEFAULTS["page_delay"],
          format_timeout=DEFAULTS["format_timeout"],
          exit_bootloader=DEFAULTS["exit_bootloader"]):
    size = len(data)
    chunks = chunk_plan(size)
    pages = (size + sp1.FW_PAGE_SIZE - 1) // sp1.FW_PAGE_SIZE
    last_page = sp1.FIRST_PAGE + pages - 1
    t_start = time.time()

    # ---- phase 0: status ------------------------------------------------
    log("\nphase 0: status (R)")
    r0 = expect(dev, CMD_STATUS, reply=0x53, what="status")
    state = "".join(str(b) for b in r0["payload"])
    names = {STATE_BOOT: "boot mode", STATE_TRANSFER: "transfer mode"}
    log(f"  state {state!r} -> {names.get(state, 'unknown')}")
    read_counter(dev, "before")

    if state == STATE_TRANSFER:
        log("  device is in transfer mode; sending reset (0x51) and waiting "
            "for re-enumeration")
        dev.send(CMD_RESET, b"", expect_reply=False)
        dev.close()
        time.sleep(1.0)
        if not wait_for_port(port, timeout=60):
            raise SystemExit(f"{port} did not come back after reset")
        dev = sp1.SP1(port)
        expect(dev, CMD_STATUS, reply=0x53, what="status after reset")
        log("  back in boot mode")

    # ---- phase 1: format ------------------------------------------------
    log("\nphase 1: format (F)  [DESTRUCTIVE — erases the app region]")
    t0 = time.time()
    expect(dev, CMD_FORMAT, reply=0x47, timeout_ms=format_timeout,
           what="format")
    log(f"  erase ok ({time.time()-t0:.2f}s)")

    # ---- phase 2: write -------------------------------------------------
    log(f"\nphase 2: write {size} B in {len(chunks)} chunks over {pages} pages")
    t_write = time.time()
    last_pg = 0
    for i, (pg, addr, off, n) in enumerate(chunks, start=1):
        payload = le32(i) + le32(addr) + data[off:off + n]
        send_chunk(dev, payload)
        if pg != last_pg:
            # page boundary: the device commits the previous page buffer
            time.sleep(page_delay)
            last_pg = pg
        else:
            time.sleep(chunk_delay)
        drain_notices(dev, f"chunk {i} @ 0x{addr:05X}")
        if i % 100 == 0 or i == len(chunks):
            el = time.time() - t_write
            rate = i / el if el else 0
            eta = (len(chunks) - i) / rate if rate else 0
            log(f"  {i:5d}/{len(chunks)} chunks  page 0x{sp1.FIRST_PAGE+pg:02X}"
                f"  addr 0x{addr:05X}  {el:6.1f}s elapsed, ~{eta:.0f}s left")
    t_write_done = time.time()
    log(f"  wrote {len(chunks)} chunks in {t_write_done-t_write:.1f}s "
        f"({size/(t_write_done-t_write)/1024:.1f} KB/s)")

    # ---- phase 3: commit ------------------------------------------------
    log("\nphase 3: commit (H)")
    time.sleep(0.15)
    r3 = expect(dev, CMD_COMMIT, le32(last_page), reply=0x49,
                timeout_ms=5000, what="commit")
    counter = len(chunks)
    if len(r3["payload"]) >= 4:
        counter = int.from_bytes(r3["payload"][:4], "little")
    log(f"  committed through page 0x{last_page:02X}; counter {counter}")
    if counter != len(chunks):
        # Measured on hardware across two successful flashes of 476 chunks
        # each: commit returned 0 every time, finalize echoed 0, and
        # GET_WRITE_COUNTER read 0 both before and after. The field is simply
        # always 0 on this bootloader — it carries no chunk-count information,
        # and its actual semantics remain unknown. Treat it as an opaque token
        # to echo into finalize, which is what the JS client does. Not an
        # error, and NOT something to gate the flash on: an over-strict check
        # here aborted a working flash and cost a boot-mode window.
        log(f"  (counter {counter} != {len(chunks)} chunks sent — expected; "
            f"this field reads 0 on this bootloader, it is not a chunk count)")

    # ---- phase 4: finalize ----------------------------------------------
    log("\nphase 4: finalize (H)")
    r4 = expect(dev, CMD_COMMIT, le32(counter), reply=0x49, timeout_ms=5000,
                what="finalize")
    if len(r4["payload"]) >= 4:
        log(f"  finalize counter {int.from_bytes(r4['payload'][:4], 'little')}")
    read_counter(dev, "after")

    total = time.time() - t_start
    log(f"\nflash complete in {total:.1f}s total "
        f"(write phase alone: {t_write_done-t_write:.1f}s)")
    log(f"  >> boot-mode window check: the whole session took {total:.1f}s of "
        f"the ~67s window measured from plug-in")

    if exit_bootloader:
        log("\nphase 5: exit bootloader (P) — device restarts into the new app")
        try:
            dev.send(CMD_EXIT_BOOTLOADER, b"", timeout_ms=3000)
        except Exception as e:
            log(f"  (no clean reply, expected if it reset immediately: {e})")
    else:
        log("\nnot sending P (--no-exit); device stays in the bootloader")
    return dev


def prepare(image_path, chunk_delay=DEFAULTS["chunk_delay"],
            page_delay=DEFAULTS["page_delay"]):
    """Read and validate an image and print the plan. Touches no hardware.

    Returns the image bytes. Raises SystemExit on anything that would put
    wrong bytes in flash. Call this *before* the device is in boot mode --
    that is the whole point of splitting it out.
    """
    with open(image_path, "rb") as f:
        data = f.read()
    check_image(data, image_path)

    chunks = chunk_plan(len(data))
    est, frame, wire = estimate(chunks, chunk_delay, page_delay)
    log(f"plan      {len(chunks)} chunks of <={sp1.FW_CHUNK_SIZE} B, "
        f"{frame} B on the wire each ({wire*1000:.1f} ms, measured)")
    log(f"  pacing  {chunk_delay*1000:.0f} ms per chunk, "
        f"{page_delay*1000:.0f} ms per page boundary")
    log(f"  ETA     ~{est:.0f}s for the write phase "
        f"({'comfortable' if est < 45 else 'TIGHT'} against the ~67s "
        f"boot-mode window, which is wall clock and does not extend)")
    return data


def flash_image(data, port, wait=120.0, **kw):
    """Open `port` (waiting for it to appear) and run the flash. Destructive.

    `data` must be an already-validated image from prepare(). This is the
    entry point sp1_autoflash.py calls in-process, so no interpreter path is
    ever hardcoded anywhere.
    """
    log(f"\nwaiting for {port} ...")
    t0 = time.time()
    if not wait_for_port(port, wait):
        log("timed out waiting for the port")
        return 1
    log(f"  port appeared after {time.time()-t0:.1f}s "
        f"(the ~67s window starts at plug-in, not here)")

    dev = sp1.SP1(port)
    try:
        flash(dev, data, port, **kw)
    finally:
        dev.close()
    return 0


# -------------------------------------------------------------------- main

def add_common_args(ap):
    ap.add_argument("--chunk-delay", type=float, default=DEFAULTS["chunk_delay"],
                    help="inter-chunk pacing, seconds (default 0.005)")
    ap.add_argument("--page-delay", type=float, default=DEFAULTS["page_delay"],
                    help="pacing at 4 KB page boundaries (default 0.100)")
    ap.add_argument("--format-timeout", type=int, default=DEFAULTS["format_timeout"],
                    help="ms to wait for the erase to finish (default 5000)")
    ap.add_argument("--no-exit", action="store_false", dest="exit_bootloader",
                    help="skip the final P; leave the device in the bootloader")
    ap.add_argument("--log", default=None,
                    help=f"append the transcript here (default {LOG_PATH}); "
                         f"pass '' to disable")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image", nargs="?", help="raw .bin linked for 0x20000")
    ap.add_argument("--port", default=None,
                    help="serial port; default is to autodetect the VID 2367 "
                         "bootloader port")
    ap.add_argument("--yes-i-know", action="store_true", dest="confirm",
                    help="actually send the destructive opcodes (F/E/H). "
                         "Without this the run is a dry run.")
    ap.add_argument("--wait", type=float, default=120.0,
                    help="seconds to wait for the port to appear")
    ap.add_argument("--list-ports", action="store_true",
                    help="list serial ports, flag the SP-1, and exit")
    add_common_args(ap)
    args = ap.parse_args()

    if args.log is not None:
        set_log_path(args.log or None)

    if args.list_ports:
        print("serial ports:")
        for row in sp1_ports.describe_ports():
            print(row)
        return 0
    if not args.image:
        ap.error("an image is required (or use --list-ports)")

    log(f"\n\n######## sp1 flash {time.strftime('%Y-%m-%d %H:%M:%S')} ########")
    data = prepare(args.image, args.chunk_delay, args.page_delay)

    if not args.confirm:
        log("\nDRY RUN — no device contact, nothing sent. "
            "Re-run with --yes-i-know to flash.")
        return 0

    port = args.port or sp1_ports.find_bootloader()
    if not port:
        log("no VID 2367 bootloader port found. Put the device in boot mode "
            "first, or pass --port explicitly. `--list-ports` shows what is "
            "visible. To flash the instant it appears, use sp1_autoflash.py.")
        return 1
    log(f"port      {port}")

    return flash_image(data, port, wait=args.wait,
                       chunk_delay=args.chunk_delay,
                       page_delay=args.page_delay,
                       format_timeout=args.format_timeout,
                       exit_bootloader=args.exit_bootloader)


if __name__ == "__main__":
    sys.exit(main())
