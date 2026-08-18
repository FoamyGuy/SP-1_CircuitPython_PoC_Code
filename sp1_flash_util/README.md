# sp1_flash_util — portable SP-1 firmware flasher

Flashes an application image into the Teenage Engineering SP-1's app slot
(`0x20000`–`0xFF000`) over the bootloader's USB CDC protocol, and can arm a
watcher that starts the flash within ~20 ms of the bootloader enumerating.

This directory is **self-contained**: copy the whole folder to any machine,
make sure `pyserial` is importable, and run it. Nothing outside it is imported,
no interpreter path is hardcoded, and no part of the `TE_yzy_sp1` repo is
needed. Linux, macOS and Windows.

```
sp1_autoflash.py    arm, wait for boot mode, flash the instant it appears
sp1_flash.py        flash a device that is already in boot mode; also the library
sp1_ports.py        find the bootloader's serial port on any of the three OSes
sp1_protocol.py     COBS/CRC8 framing + the serial client
selftest.py         no-hardware sanity check — run this first on a new machine
setup_venv.sh       optional: make ./venv with the one dependency
99-te-probe.rules   Linux only: udev rules so the ports are accessible non-root
```

---

## Install

The only dependency is **pyserial ≥ 3.5**. If you already have it, there is
nothing to install:

```bash
python3 -c "import serial; print(serial.__version__)"
```

Otherwise, either `pip install pyserial` into whatever Python you use, or make
a local venv:

```bash
./setup_venv.sh                 # creates ./venv here (PYTHON=... to pick an interpreter)
./venv/bin/python selftest.py
```

Every command below works with plain `python3` or with `./venv/bin/python` —
pick one and use it throughout.

Then verify, with no hardware attached:

```bash
python3 selftest.py             # framing, chunk plan, image guards, port enumeration
python3 sp1_flash.py --list-ports
```

`--list-ports` flags a VID `2367` port as the bootloader and a VID `1209` port
as CircuitPython in normal mode (which is *not* flashable — it has no
bootloader protocol).

### Linux permissions

If opening the port fails with `Permission denied`, either add yourself to the
`dialout` group (log out and back in), or install the bundled rules:

```bash
sudo cp 99-te-probe.rules /etc/udev/rules.d/ && sudo udevadm control --reload
```

### Windows / macOS

No driver setup is needed — the bootloader is a standard CDC ACM device. On
Windows the port is a `COM<N>` name; pass it with `--port COM7` if autodetection
somehow misses it. On macOS it is `/dev/cu.usbmodem…`.

---

## Use

### 1. Dry run — always do this first

Touches no hardware. Validates the image against the app region, the reserved
bootloader settings page at `0xFF000`, and the Cortex-M vector table, then
prints the chunk plan and an ETA:

```bash
python3 sp1_flash.py firmware.bin
```

Expect something like `1827 chunks … ETA ~24s`. **If the ETA approaches 67 s,
stop and re-plan** — see the window note below.

### 2. Arm the watcher, *then* put the device in boot mode

```bash
python3 sp1_autoflash.py firmware.bin
```

It prints `armed.` and polls for a VID `2367` port every 20 ms. Leave that
terminal running, then enter boot mode. On detection it resolves the stable
port path and flashes, with no further input.

`--dry-run` rehearses the trigger and sends nothing destructive.
`--timeout <s>` sets how long it stays armed (default 3600).

It **refuses to arm if a bootloader port is already present**, because then the
window is already running and you cannot time it. Flash such a device directly
(step 3) or let the window lapse and start over. `--allow-present` overrides.

### 3. Or flash a device already in boot mode

```bash
python3 sp1_flash.py firmware.bin --yes-i-know
```

The port is autodetected; `--port` overrides. Without `--yes-i-know` this is a
dry run — every destructive opcode is gated behind that flag.

---

## The ~67 second window

Boot mode is a hard **~67 s of wall clock from plug-in / reset**, and protocol
activity does *not* hold it open. That single fact drives the whole design:

- `sp1_autoflash.py` reads and validates the image **before** it arms, so none
  of the window is spent on parsing, and none on human reaction time.
- It calls the flasher **in-process** rather than spawning an interpreter — one
  less thing to be wrong on a machine that isn't the one it was written on, and
  no subprocess startup inside the window.
- Pacing is device-facing: each chunk is flushed before the delay, so the
  100 ms page-boundary pause the device needs to commit a page buffer actually
  reaches it instead of vanishing into a kernel buffer.

Measured: ~2.4 ms per chunk on the wire (native USB CDC — the 115200 baud
parameter is nominal, there is no UART here), ~21 s for a 363 KB image.

## Entering boot mode

Depends on what is resident on the device — check the project notes for the
current recipe. Two routes have been used:

- **From a CircuitPython REPL:** set `microcontroller.on_next_reset(
  microcontroller.RunMode.BOOTLOADER)` and reset. No buttons needed, provided
  the firmware sets the bootloader's magic `GPREGRET` pair.
- **Buttons:** hold Track 1 + Track 4 together for ≥1200 ms while the tape
  looper runs, or cold — power off, hold 1 + 4, plug USB. The cold route works
  under the looper; under CircuitPython it has been observed to boot straight
  into CP instead.

The window starts at that reset/plug-in, not when the port appears.

## Pitfalls

1. **Don't disarm early.** If you re-enter boot mode after a failed attempt,
   the watcher must already be armed again — re-arming costs window.
2. **Aborted flash → re-format before walking away.** Chunks go out in
   ascending order, so the vector-table page commits *first*; a partial image
   has plausible vectors and it is unverified whether the bootloader would jump
   to it. Re-enter boot mode and re-run.
3. **Never hold a serial monitor on the port by `ttyACM` number.** The number
   follows the device onto the bootloader's node and the lock collides with the
   flash inside the window. This tool always resolves to
   `/dev/serial/by-id/…` on Linux for that reason.
4. **Unmount `CIRCUITPY` everywhere before the reset**, including the desktop
   session's mount. A stale mount writes its page cache back over the new
   filesystem.
5. **The flasher aborts only on things that would put wrong bytes in flash.**
   Unknown protocol values are logged, never enforced — notably the commit
   counter, which reads 0 on this bootloader and is *not* a chunk count. Don't
   add gates there; an over-strict check once aborted a working flash and cost
   a window.

## Log

Both tools append a transcript to `sp1_flash.log` beside the script, falling
back to the system temp dir if this directory is read-only. `--log PATH`
redirects it; `--log ''` disables it.

## Protocol

```
R  0x52  status           -> 0x53   (state "10510" = transfer mode: send 0x51, re-enumerate)
F  0x46  format/erase     -> 0x47   DESTRUCTIVE — erases the app region
E  0x45  write chunk      -> none   le32 seq | le32 addr | <=240 B data
H  0x48  commit(lastPage) -> 0x49
H  0x48  finalize(count)  -> 0x49
P  0x50  exit bootloader  -> device restarts
```

Framed as `COBS([0x51, seq, cmd, len, *payload, crc8]) + 0x00`. Ported from the
solderless.engineering WebSerial client's `firmware.js`; the CRC8 table is not
a standard polynomial preset and is reproduced verbatim in `sp1_protocol.py`.
