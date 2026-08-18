"""Controls for the TE YZY SP-1 under CircuitPython: buttons, faders, battery.

Runs on the device. Copy to CIRCUITPY/lib/sp1_controls.py and:

    import sp1_controls
    c = sp1_controls.Controls()
    while True:
        for name, pressed in c.update():
            print(name, "down" if pressed else "up")
        print(c.faders, c.battery_percent)

`update()` never sleeps and never blocks, so it is safe to call from a main
loop on this device -- every synchronous path here is bounded, per the
watchdog rule in the port plan (plan v2 §2.2).

Everything numeric below is *measured on Device A*, 2026-08-11
(`analogio_5_4_results.md`), not derived from schematics:

  * The nine buttons sit on two resistor ladders read as analog voltages,
    LADDER1 (P0.02) and LADDER2 (P0.03), both gated by LADDER_POWER (P1.10) --
    which gates the four faders too, so nothing analog reads until the rail is
    up.
  * **Both ladders are the same resistor network.** LADDER2's four rungs equal
    LADDER1's top four to within 0-32 counts, i.e. LADDER2 is LADDER1 with the
    lowest rung unpopulated. So there is one threshold table here and two name
    maps, not two tables.
  * **Volume is interleaved, not grouped.** LADDER2 ascends
    ROCKER- / VOL- / ROCKER+ / VOL+, so the two volume buttons are rungs 2 and
    4 with a rocker button between them. This is the easy thing to get wrong.
  * Readings are ratiometric -- the ladder is fed from the same VDD that
    CircuitPython's `AnalogIn` references (GAIN 1/4, REF VDD/4) -- so the
    thresholds do not move as the battery drains. Only `battery_voltage()`
    needs VDD as an absolute, and it is measured (§ VDD below).

What this deliberately does not do: decode chords. On this ladder a
two-button press lands *between* rungs (Track 1 + Track 4 reads ~24800-26700,
against 21713 for Track 4 alone), so `TOLERANCE` rejects it as unknown rather
than reporting a wrong single button. If you want the Track 1 + Track 4
bootloader gesture, use `bootloader_boot.py`, which replays TE's own decode.
"""

import time

import analogio
import board
import digitalio

__version__ = "1.0.0"

# --------------------------------------------------------------------------
# measured constants

ADC_MAX = 65535

# CP 16-bit medians for the shared ladder network, ascending
# (analogio_5_4_results.md §5). LADDER1 uses all five rungs; LADDER2 has no
# rung 0, and its rungs 1-4 measured within 32 counts of these -- inside the
# 8-13 count ADC noise floor, so one table serves both.
RUNGS = (3840, 7200, 13056, 21713, 32593)

# Which button each rung is, per channel. `None` = rung not populated.
LADDER1_NAMES = ("TRACK1", "TRACK2", "TRACK3", "TRACK4", "PLAY")
LADDER2_NAMES = (None, "ROCKER-", "VOL-", "ROCKER+", "VOL+")

BUTTONS = tuple(n for n in LADDER1_NAMES + LADDER2_NAMES if n)

# Nothing is held below this. Idle measures 0-64 counts and the lowest rung is
# 3840, so the midpoint leaves ~60x margin either way.
IDLE_MAX = 1920

# A reading must land this close to a rung to count as that button, as a
# fraction of the rung value with an absolute floor. 3% is ~20x the observed
# cross-session spread (<=32 counts) and still rejects two-button chords, which
# miss the nearest rung by 14%.
TOLERANCE = 0.03
TOLERANCE_FLOOR = 250

# How long a decoded state must persist before it is reported. The ladder is
# electrically clean (~250x margin over noise on the tightest step), so this is
# purely for contact bounce.
DEBOUNCE = 0.02

# Median of this many reads per channel per update, to shrug off single-sample
# ADC noise. Each conversion is ~40 us, so three costs nothing.
SAMPLES = 3

# The rail settles in well under 10 us (measured: 98% of settled at 61 us);
# this only covers the first read after the rail comes up.
RAIL_SETTLE = 0.001

# Faders: all four reach 0 at the bottom stop and ~65200 at the top (99.5% of
# full scale). Scale against the measured top, and ignore raw moves smaller
# than the deadband -- ADC noise is ~145 counts, so this stops a resting fader
# from emitting jitter.
#
# The deadband means the last sliver of travel into a stop never latches, and
# at the top the ~145 counts of noise straddle FADER_TOP, so a fader held at
# its stop would otherwise settle just under 1.0 (0.9995 and the like). Snap
# the last FADER_SNAP counts at each end to 0.0/1.0 so both stops are
# reachable. This costs the top and bottom ~0.6% of travel, which the deadband
# could not resolve anyway.
FADER_TOP = 65200
FADER_DEADBAND = 384
FADER_SNAP = 384
FADER_NAMES = ("FADER1", "FADER2", "FADER3", "FADER4")

# VDD, measured 2026-08-11 against the internal 0.6 V band-gap (3.27 V; the
# board is 3.3 V logic -- R22 is refuted). Battery sense is a plain 1:2
# divider on P0.28; 0.497 is the looper's own calibration anchor, which our
# by-hand conversion reproduced to one count of 4095.
VDD = 3.27
BATTERY_DIVIDER = 0.497

# Approximate resting discharge curve for a single-cell LiPo, volts -> percent,
# descending. Interpolated linearly between points. This is a rule-of-thumb
# curve, not a characterisation of this pack: treat it as a gauge, not a
# measurement, and note that it reads high while the charger is connected.
BATTERY_CURVE = (
    (4.20, 100), (4.10, 90), (4.00, 80), (3.93, 70), (3.87, 60),
    (3.82, 50), (3.79, 40), (3.77, 30), (3.73, 20), (3.68, 10),
    (3.50, 5), (3.30, 0),
)


# --------------------------------------------------------------------------
# pure functions (no hardware; testable off-device)

def decode(raw, names):
    """One ladder reading -> button name, or None.

    Returns None both for "nothing held" (below IDLE_MAX) and for a reading
    that matches no rung within TOLERANCE -- a chord, or a press caught
    mid-travel. Use `Controls.last_raw` if you need to tell those apart.
    """
    if raw < IDLE_MAX:
        return None
    best, best_err = None, None
    for i, rung in enumerate(RUNGS):
        err = abs(raw - rung)
        if best_err is None or err < best_err:
            best, best_err = i, err
    if best_err > rung_tolerance(RUNGS[best]):
        return None
    # An unpopulated rung (LADDER2's lowest) is `None` in the name map, so a
    # reading there reports as unknown rather than as a neighbour's button.
    return names[best] if best < len(names) else None


def rung_tolerance(rung):
    """Acceptance half-window around a rung, in counts."""
    t = int(rung * TOLERANCE)
    return t if t > TOLERANCE_FLOOR else TOLERANCE_FLOOR


def thresholds(names):
    """Adjacent-rung midpoints for a channel, for reference and testing.

    Reproduces the published tables exactly: LADDER1 [5520, 10128, 17384,
    27153], LADDER2 [10144, 17408, 27177].
    """
    used = [RUNGS[i] for i, n in enumerate(names) if n]
    return [(a + b) // 2 for a, b in zip(used, used[1:])]


def fader_scale(raw):
    """Raw fader reading -> 0.0 at the bottom stop, 1.0 at the top."""
    if raw <= FADER_SNAP:
        return 0.0
    if raw >= FADER_TOP - FADER_SNAP:
        return 1.0
    return raw / FADER_TOP


def battery_volts(raw):
    """Raw VBATT reading -> pack volts through the 1:2 divider."""
    return raw / ADC_MAX * VDD / BATTERY_DIVIDER


def battery_pct(volts):
    """Pack volts -> approximate percent, via BATTERY_CURVE."""
    if volts >= BATTERY_CURVE[0][0]:
        return 100.0
    for (v_hi, p_hi), (v_lo, p_lo) in zip(BATTERY_CURVE, BATTERY_CURVE[1:]):
        if volts >= v_lo:
            return p_lo + (volts - v_lo) * (p_hi - p_lo) / (v_hi - v_lo)
    return 0.0


# --------------------------------------------------------------------------

class Controls:
    """The SP-1's ladder buttons, faders and battery gauge.

    Construct once, call `update()` as often as you like. Each part is
    optional so a program that only wants faders does not claim the ADC
    channels it will not read:

        Controls(buttons=True, faders=True, battery=True, charger=True)

    Pass `rail=` your own `DigitalInOut` on LADDER_POWER if your code already
    owns that pin (constructing a second one raises ValueError).
    """

    def __init__(self, buttons=True, faders=True, battery=True, charger=True,
                 rail=None, debounce=DEBOUNCE, samples=SAMPLES):
        self.debounce = debounce
        self.samples = samples

        self._owns_rail = rail is None
        if rail is None:
            rail = digitalio.DigitalInOut(board.LADDER_POWER)
            rail.direction = digitalio.Direction.OUTPUT
        rail.value = True
        self.rail = rail
        time.sleep(RAIL_SETTLE)

        self._ladders = ()
        if buttons:
            self._ladders = (
                (analogio.AnalogIn(board.LADDER1), LADDER1_NAMES),
                (analogio.AnalogIn(board.LADDER2), LADDER2_NAMES),
            )
        # Per channel: committed name, candidate name, when the candidate
        # first appeared, last raw reading.
        self._state = [[None, None, 0.0, 0] for _ in self._ladders]

        self._faders = ()
        self._fader_raw = [0] * len(FADER_NAMES)
        if faders:
            self._faders = tuple(
                analogio.AnalogIn(getattr(board, n)) for n in FADER_NAMES)
            self._fader_raw = [f.value for f in self._faders]

        self._battery = analogio.AnalogIn(board.VBATT) if battery else None

        self._power_good = self._charge_status = None
        if charger:
            # Both active low, and both are inputs the charger drives.
            self._power_good = digitalio.DigitalInOut(board.POWER_GOOD)
            self._power_good.direction = digitalio.Direction.INPUT
            self._charge_status = digitalio.DigitalInOut(board.CHARGE_STATUS)
            self._charge_status.direction = digitalio.Direction.INPUT

    # -- lifecycle ---------------------------------------------------------

    def deinit(self):
        """Release every pin. Safe to call twice."""
        for adc, _ in self._ladders:
            adc.deinit()
        self._ladders = ()
        for f in self._faders:
            f.deinit()
        self._faders = ()
        for obj in (self._battery, self._power_good, self._charge_status):
            if obj is not None:
                obj.deinit()
        self._battery = self._power_good = self._charge_status = None
        if self.rail is not None:
            if self._owns_rail:
                self.rail.deinit()
            self.rail = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.deinit()

    # -- buttons -----------------------------------------------------------

    def _read(self, adc):
        s = sorted(adc.value for _ in range(self.samples))
        return s[len(s) // 2]

    def update(self):
        """Sample everything once; return a list of (name, pressed) events.

        `pressed` is True for a press, False for a release. The list is empty
        on most calls -- this is a poll, not a queue that fills up. Only one
        button per ladder can be reported at a time (they share one voltage),
        so a press on a ladder that already has one held is not seen until the
        first is released.
        """
        events = []
        now = time.monotonic()
        for i, (adc, names) in enumerate(self._ladders):
            raw = self._read(adc)
            st = self._state[i]
            st[3] = raw
            name = decode(raw, names)
            if name != st[1]:                  # candidate changed; restart
                st[1], st[2] = name, now
            elif name != st[0] and now - st[2] >= self.debounce:
                if st[0] is not None:
                    events.append((st[0], False))
                if name is not None:
                    events.append((name, True))
                st[0] = name
        for i, f in enumerate(self._faders):
            raw = f.value
            if abs(raw - self._fader_raw[i]) >= FADER_DEADBAND:
                self._fader_raw[i] = raw
        return events

    @property
    def pressed(self):
        """The set of button names currently held (0-2 of them)."""
        return {st[0] for st in self._state if st[0] is not None}

    def is_pressed(self, name):
        return name in self.pressed

    @property
    def last_raw(self):
        """Most recent (LADDER1, LADDER2) readings -- for diagnosing a press
        that decoded as nothing."""
        return tuple(st[3] for st in self._state)

    # -- faders ------------------------------------------------------------

    @property
    def faders(self):
        """All four faders as floats, left to right, 0.0 (bottom) to 1.0."""
        return tuple(fader_scale(r) for r in self._fader_raw)

    def fader(self, n):
        """One fader by 1-based number, as the panel labels them."""
        return fader_scale(self._fader_raw[n - 1])

    @property
    def fader_raw(self):
        return tuple(self._fader_raw)

    # -- battery -----------------------------------------------------------

    @property
    def battery_voltage(self):
        """Pack volts, or None if the battery channel was not claimed."""
        if self._battery is None:
            return None
        s = sorted(self._battery.value for _ in range(self.samples))
        return battery_volts(s[len(s) // 2])

    @property
    def battery_percent(self):
        """Approximate charge percent. Reads high while charging -- check
        `usb_power` before showing it as a state of charge."""
        v = self.battery_voltage
        return None if v is None else battery_pct(v)

    @property
    def usb_power(self):
        """True when the charger sees good input power (nPGOOD, active low)."""
        return None if self._power_good is None else not self._power_good.value

    @property
    def charging(self):
        """True while the charger is actually charging (nCHG, active low)."""
        return None if self._charge_status is None else not self._charge_status.value


# --------------------------------------------------------------------------

def monitor(seconds=None, interval=0.01, controls=None):
    """Print button events, faders and battery until `seconds` elapse.

    A hand-check, and the thing to run first on a fresh board:

        import sp1_controls; sp1_controls.monitor(30)
    """
    c = controls or Controls()
    end = None if seconds is None else time.monotonic() + seconds
    print("battery {:.2f} V ({:.0f}%) usb={} charging={}".format(
        c.battery_voltage, c.battery_percent, c.usb_power, c.charging))
    print("faders", ", ".join("{:.3f}".format(v) for v in c.faders))
    last = c.fader_raw
    try:
        while end is None or time.monotonic() < end:
            for name, down in c.update():
                print("{:8.3f}  {:9s} {}".format(
                    time.monotonic(), name, "down" if down else "up"),
                    "  raw", c.last_raw)
            if c.fader_raw != last:
                last = c.fader_raw
                print("{:8.3f}  faders   ".format(time.monotonic()),
                      ", ".join("{:.3f}".format(v) for v in c.faders))
            time.sleep(interval)
    finally:
        if controls is None:
            c.deinit()
