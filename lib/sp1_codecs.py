"""Codecs for the TE YZY SP-1 under CircuitPython: CS42L42 + TAS2505.

Runs on the device. Copy to CIRCUITPY/lib/sp1_codecs.py and:

    import sp1_codecs
    codecs = sp1_codecs.Codecs()          # oscillator up, both codecs init'd
    print(codecs.headphones_connected)
    codecs.volume = 0.8                   # 0.0-1.0, both outputs
    codecs.muted = False                  # they come up muted
    ...
    codecs.power_down()                   # the 6.3 pre-off sequence

Two chips hang off `board.I2C()` (SCL P1.11, SDA P1.07, 4.7k pull-ups on the
PCB):

  * **CS42L42 at 0x48** -- the headphone amp, *and* the I2S frame master: it
    generates LRCLK from a PLL locked to the 3.072 MHz oscillator's SCLK. So
    nothing on this board makes a sound until this chip is configured, the
    speaker included.
  * **TAS2505 at 0x18** -- the speaker amp. Its own PLL locks to the same
    BCLK; it is a clock slave twice over.

Both are held in reset by `board_reset_pin_defaults()` between VM runs, so
every run has to release them; that is what `Codecs()` does, in the order the
CS42L42 datasheet's power-up sequence requires (§5.1: supplies, RST asserted,
*then* clocks, then RST released).

**The oscillator is a battery hazard.** P0.13 (`board.OSC_EN`) draws current
straight through `SYSTEM_OFF`, so a device the owner believes is off with the
oscillator left running has a flat battery in the morning. `deinit()` and
`power_down()` both drop it, board code drops it between VM runs, and
`Codecs()` is a context manager for exactly this reason.

**Where the register values come from.** The CS42L42 sequence is the wiki's
(`sp1_wiki_mirror/I2C.md`), which the tape-looper firmware then shipped
verbatim as `HP_TIM_TEST` and played real headphone audio through -- so it is
proven on this hardware, not merely documented. The TAS2505 sequence is the
wiki's clocking and interface setup (which targets *our* topology: 24-bit,
BCLK from the oscillator, PLL 3.072 MHz x 28 = 86.016 MHz, /2/7/128 = 48 kHz
exactly) plus the output-stage registers the wiki example simply omits -- it
never powers the DAC or the speaker driver, so as written it cannot make a
sound. Those come from the looper's `tas2505_configure()`, which does. Every
divergence between the two sources is listed in `TAS_DIVERGENCES` below with
which one was taken and why.

**What is verified here (updated at 7.1).** Phase 7.1 put audio through this
configuration and graded the result, so the levels below are no longer
"correct by construction": both outputs have been measured and heard. The
headphone mixer's volume law is linear in dB to 0.6 dB and `FULL_SCALE_VOL` is
worth its datasheet 6 dB (7.1.c, over a cabled USB-audio rig); the speaker's
law holds to 0.2 dB and `TAS_DRIVER_GAINS`' 6/12/18 dB entries cancel against
digital attenuation to 0.1 dB (7.1.e, over a room mic); distortion at the
headphone output is -62.8 dB, which is what makes 16-bit samples in 24-bit
slots a non-issue. `sp1_audio.py` is the glue that plays anything through it,
and is where the disciplines those phases learned (mute before you stop the
bus, 48 kHz only) are written down.

The one thing still taken on trust from elsewhere is the *shape* of the
headphone volume law -- attenuation in whole dB -- which came from the
looper's audible calibration point: writing 19 to the mixer volume registers
cost ~19 dB of loudness. 7.1.c's measurement agrees with it.

Timing: a full `Codecs()` bring-up is ~50 ms of `time.sleep()` (5 + 3 + 15 +
10 + change) plus I2C traffic. Every wait here is bounded -- the clock-switch
and lock polls give up after a fixed number of tries -- because on this device
an unbounded wait is a watchdog reset with no REPL to recover through
(plan v2 §2.2).
"""

import time

import board
import digitalio

__version__ = "1.1.0"

CS42L42_ADDRESS = 0x48
TAS2505_ADDRESS = 0x18

# --------------------------------------------------------------------------
# CS42L42 -- headphone amp and I2S frame master

# Registers are 16-bit: the high byte selects a page by writing register 0x00,
# the low byte is the register within it. Named here as the datasheet does.
CS_DEVID_AB = 0x1001            # 0x42 on a real CS42L42
CS_DEVID_CD = 0x1002
CS_DEVID_E = 0x1003
CS_PWR_CTL1 = 0x1101
CS_OSC_SWITCH = 0x1107          # 1 = switch internal MCLK to SCLK
CS_OSC_SWITCH_STATUS = 0x1109   # 2 = SCLK selected (RCO powered down)
CS_HP_CTL = 0x2001              # mute/unmute both headphone channels
CS_MIXER_CHA_VOL = 0x2301
CS_MIXER_CHB_VOL = 0x2303
CS_DET_STATUS1 = 0x1B77         # headphone status: what tracks the jack here
CS_HP_PLUGGED = 0x80            # ... bit 7, set while something is in it
CS_TSRS_PLUG_STATUS = 0x1B78    # tip/ring sense; frozen at 0xD0 on a polled
CS_TS_PLUG = 0x20               # port, since nothing services the tip-sense
CS_TS_UNPLUG = 0x10             # interrupt the Linux driver reads them from

CS_HP_MUTE = 0x0D               # datasheet "mute all"; wiki ends init here
CS_HP_UNMUTE = 0x01

# ... and what those two numbers are made of, because 0x2001 holds the mutes
# *and* a level control and writing it whole clobbers one with the other. That
# was a real defect: until 1.1.0 the `muted` setter wrote 0x0D/0x01 flat and so
# cleared FULL_SCALE_VOL every time anything was unmuted (found at 7.1.c, which
# had measured the bit as worth its datasheet 6 dB minutes earlier). Everything
# here is read-modify-write now.
CS_HP_MUTE_BITS = 0x0C          # bits 3/2: analog mute B/A
CS_HP_FULL_SCALE_VOL = 0x02     # bit 1: 1 = output full scale -6 dB
CS_HP_CTL_RESERVED = 0x01       # bit 0: set in every sequence on this board

# Mixer volume is attenuation in whole dB: 0x00 is 0 dB and each count is one
# dB down, over a 6-bit field, so 0x3F is -63 dB. The looper is the evidence
# that this is the scale and not something two's-complement: it once wrote 19
# here and measured "about 1/9th" the loudness, i.e. -19 dB.
CS_VOL_MAX_ATTEN = 0x3F

# Wiki §"CS42L42 setup example", part 1: PLL and clock source. Everything up
# to and including the oscillator switch, after which the switch status has to
# read back 0x02 before the serial port is touched -- the datasheet's step 4.2.
CS_INIT_CLOCKS = (
    (0x1508, 0x10),   # PLL Control 3
    (0x1504, 0x80),   # PLL Division Fractional Byte 2
    (0x1505, 0x3E),   # PLL Division Integer
    (0x150A, 0x7D),   # PLL Calibration Ratio
    (0x1009, 0x00),   # MCLK Control
    (0x1201, 0x01),   # MCLK Source Select
    (0x120A, 0x01),   # Input ASRC Clock Select
    (0x120B, 0x01),   # Output ASRC Clock Select
    (0x1501, 0x01),   # PLL Control 1: start
    (0x1107, 0x01),   # Oscillator Switch -- SCLK must already be running
)

# Part 2: serial port, sample rates and power-up. 24-bit channels at 48 kHz,
# ASP clock config 0x34 = master (this chip drives LRCLK for the whole board).
CS_INIT_AUDIO = (
    (0x1007, 0x13),   # Serial Port SRC Control
    (0x1203, 0x1F),   # FSYNC Pulse Width, lower byte (64-SCLK frame)
    (0x1205, 0x3F),   # FSYNC Period, lower byte
    (0x1207, 0x34),   # ASP Clock Configuration 1: master
    (0x1208, 0x1A),   # ASP Frame Configuration
    (0x2A02, 0x02),   # Channel 1: 24 bits per sample
    (0x2A05, 0x42),   # Channel 2: phase + 24 bits
    (0x2601, 0x4C),   # SRC Input Sample Rate  (48 kHz)
    (0x2609, 0x4C),   # SRC Output Sample Rate (48 kHz)
    (0x2A01, 0x0C),   # ASP Receive Enable: channels 1 + 2
    (0x240E, 0x01),   # Equalizer Input Mute Control
    (0x2301, 0x00),   # Mixer Channel A Input Volume: 0 dB
    (0x2303, 0x00),   # Mixer Channel B Input Volume: 0 dB
    (0x1101, 0x96),   # power up the codec
)

# Part 3: after the 10 ms the headphone amplifier needs to become operational
# (datasheet example 5-1). Ends muted, as the wiki's sequence does -- unmuting
# is `muted = False`, so a caller decides when it is safe to make noise.
CS_INIT_OUTPUT = (
    (0x1121, 0x41),   # Headset switch control
    (0x1B74, 0x03),   # Miscellaneous detect control
    (0x1129, 0x01),   # Headset clamp disable
    (0x2001, 0x0D),   # HP Control: mute all
    (0x1F06, 0x84),   # DAC Control 2
    (0x2301, 0x00),   # Mixer A volume again (the wiki writes both twice)
    (0x2303, 0x00),   # Mixer B volume again
    (0x1B73, 0xC2),   # Tip Sense Control 2   -- headphone detect from here on
    (0x1B75, 0x9F),   # Mic detect control 1
)

# --------------------------------------------------------------------------
# TAS2505 -- speaker amp

# 8-bit registers, paged like the CS42L42 but with a plain byte address.
TAS_PAGE = 0x00
TAS_SW_RESET = 0x01             # page 0
TAS_DAC_SETUP = 0x3F            # page 0: DAC power
TAS_DAC_MUTE = 0x40             # page 0
TAS_DAC_VOLUME = 0x41           # page 0: digital gain, 0.5 dB steps
TAS_SPK_ANALOG_VOL = 0x2E       # page 1
TAS_SPK_DRIVER_GAIN = 0x30      # page 1
TAS_SPK_POWER = 0x2D            # page 1

TAS_MUTED = 0x0C
TAS_UNMUTED = 0x04

# Class-D driver gain steps, dB -> page-1 register 0x30 bits 6:4. 6 dB is the
# default here rather than the looper's 18: this library has no way to hear
# what it is driving, so it starts quiet.
TAS_DRIVER_GAINS = {6: 0x10, 12: 0x20, 18: 0x30, 24: 0x40}

# Digital volume is two's complement in 0.5 dB steps. Only attenuation is
# offered (the chip goes to +24 dB, which is a way to clip a speaker).
TAS_VOL_MIN_DB = -63.5

# Clocking and interface, straight from the wiki. BCLK is the 3.072 MHz
# oscillator, so f_PLL = 3.072 MHz x R4 x J7 = 86.016 MHz and
# DAC_FS = 86.016 MHz / (NDAC2 x MDAC7 x DOSR128) = 48000 Hz exactly.
TAS_INIT_CLOCKS = (
    (1, 0x02, 0x04),   # LDO control
    (0, 0x04, 0x07),   # PLL_CLKIN = BCLK, CODEC_CLKIN = PLL
    (0, 0x05, 0x94),   # PLL powered, P = 1, R = 4
    (0, 0x06, 0x07),   # PLL J = 7   -> 86.016 MHz
    (0, 0x07, 0x00),   # PLL D = 0 (MSB)
    (0, 0x08, 0x00),   # PLL D = 0 (LSB)
)
TAS_INIT_DIVIDERS = (
    (0, 0x0B, 0x82),   # NDAC = 2, powered
    (0, 0x0C, 0x87),   # MDAC = 7, powered
    (0, 0x0D, 0x00),   # DOSR MSB
    (0, 0x0E, 0x80),   # DOSR = 128  -> DAC_FS = 48 kHz
    (0, 0x1B, 0x20),   # I2S, 24-bit, BCLK and WCLK both inputs (slave)
    (0, 0x1C, 0x00),   # data offset 0 BCLKs
    (0, 0x3C, 0x03),   # DAC signal processing block PRB_P3
)

# Output stage. The wiki example stops before this and so cannot make a sound;
# these are the looper's, which does. The DAC comes up muted and the speaker
# driver comes up powered down -- with no I2S data flowing yet, an amplifier
# that is already live is just a way to hear the bus being wrong.
TAS_INIT_OUTPUT = (
    (0, 0x3F, 0x90),   # DAC powered, left data -> left channel, soft-step
    (0, 0x41, 0x00),   # DAC digital gain 0 dB
    (0, 0x40, 0x0C),   # DAC muted
    (1, 0x01, 0x10),   # master analog reference powered up
    (1, 0x0A, 0x00),   # output common mode 0.9 V
    (1, 0x0C, 0x04),   # DAC -> output mixer
    (1, 0x18, 0x80),   # AINL volume control (wiki value)
    (1, 0x2E, 0x00),   # speaker analog volume: 0 dB (looper value -- see below)
    (1, 0x30, 0x10),   # class-D driver gain +6 dB
    (1, 0x2D, 0x00),   # speaker driver powered *down*
)

# Where the wiki and the looper disagree about a register both write, and what
# this file does about it. Kept as data so the host harness can assert that
# the sequences above still match the choice recorded here.
TAS_DIVERGENCES = (
    # (page, reg, wiki, looper, taken, why)
    (1, 0x02, 0x04, 0x00, 0x04,
     "LDO control: took the wiki, which is the SP-1-specific document"),
    (0, 0x05, 0x94, 0x91, 0x94,
     "PLL R: wiki R=4/J=7 and looper R=1/J=32 both land on 48 kHz; took the "
     "wiki's, whose J is inside the datasheet's recommended range"),
    (0, 0x1B, 0x20, 0x00, 0x20,
     "word length: 24-bit, because the CS42L42 is configured for 24-bit "
     "channels and the two have to agree; the looper ran 16-bit"),
    (0, 0x3C, 0x03, 0x02, 0x03,
     "processing block: wiki PRB_P3"),
    (1, 0x18, 0x80, 0x00, 0x80,
     "AINL volume: took the wiki"),
    (1, 0x2E, 0x7F, 0x00, 0x00,
     "speaker analog volume: took the looper's 0 dB. The wiki's 0x7F is deep "
     "attenuation on a sequence that never powers the driver at all, so it "
     "was never a level anyone heard; this register is the speaker volume "
     "control and is set through `speaker_volume` anyway"),
)

# --------------------------------------------------------------------------
# timing, all bounded

RESET_ASSERT = 0.001        # RST held low before release
CS_RESET_SETTLE = 0.003     # datasheet step 2: wait 2.5 ms after RST release
CS_POWER_UP = 0.010         # example 5-1: HP amp operational after 10 ms
CS_SWITCH_POLL = 0.001      # between clock-switch status reads
CS_SWITCH_RETRIES = 10      # wiki gives up here too; 10 ms all told
TAS_RESET_SETTLE = 0.005    # no register writes within 1 ms of RST release
TAS_SW_RESET_SETTLE = 0.005
TAS_PLL_LOCK = 0.015        # app guide 5.1
OSC_SETTLE = 0.001

LOCK_RETRIES = 200          # I2C bus lock: ~0.2 s, then give up rather than spin
LOCK_POLL = 0.001


class CodecError(RuntimeError):
    """A codec did not do what it was told (or the bus was never free)."""


# --------------------------------------------------------------------------

def scan(i2c=None, release=True):
    """Addresses that ACK on the codec bus. Expect [0x18, 0x48].

    A one-liner worth running before anything else on a board whose codecs
    have never been talked to:

        import sp1_codecs; print([hex(a) for a in sp1_codecs.scan()])

    **A codec held in reset does not ACK.** Measured on Device A: with the
    board defaults in force (both RST lines low, which is how every VM run
    starts) a scan comes back completely empty; release the two resets and
    both chips appear. So this releases them itself and puts them back
    afterwards, and `release=False` is for when something else -- a live
    `Codecs` -- already owns those pins.
    """
    if i2c is None:
        i2c = board.I2C()
    resets = []
    if release:
        for pin in (board.CS42_RESET, board.TAS_RESET):
            try:
                resets.append(_output(pin, True))
            except ValueError:
                pass        # already claimed, so already out of reset
        if resets:
            time.sleep(TAS_RESET_SETTLE)
    _lock(i2c)
    try:
        return i2c.scan()
    finally:
        i2c.unlock()
        for pin in resets:
            pin.value = False
            pin.deinit()


def _lock(i2c):
    """Take the bus lock, or give up. Never spins forever (plan v2 §2.2)."""
    for _ in range(LOCK_RETRIES):
        if i2c.try_lock():
            return
        time.sleep(LOCK_POLL)
    raise CodecError("I2C bus stayed locked by something else")


class _Device:
    """Shared I2C plumbing: one lock per transaction, page tracking."""

    def __init__(self, i2c, address):
        self._i2c = i2c
        self._address = address
        self._page = None
        self._out = bytearray(2)
        self._in = bytearray(1)

    def _set_page(self, page):
        if page == self._page:
            return
        self._out[0] = 0x00
        self._out[1] = page
        self._i2c.writeto(self._address, self._out)
        self._page = page

    def _write_paged(self, page, reg, value):
        _lock(self._i2c)
        try:
            self._set_page(page)
            self._out[0] = reg
            self._out[1] = value
            self._i2c.writeto(self._address, self._out)
        finally:
            self._i2c.unlock()

    def _read_paged(self, page, reg):
        _lock(self._i2c)
        try:
            self._set_page(page)
            self._i2c.writeto_then_readfrom(
                self._address, bytes((reg,)), self._in)
            return self._in[0]
        finally:
            self._i2c.unlock()


class CS42L42(_Device):
    """The headphone amp, and the board's I2S frame master.

    `reset` is a `DigitalInOut` on `board.CS42_RESET` (active low). The
    oscillator must already be running when `init()` is called: the chip
    switches its internal MCLK over to SCLK and reports whether that worked,
    which is this library's one real proof that the clock tree is alive.
    """

    def __init__(self, i2c, reset, address=CS42L42_ADDRESS):
        super().__init__(i2c, address)
        self._reset = reset
        self.device_id = None       # (0x42, 0xA4, revision) on a real part
        self.clock_ok = False       # did MCLK switch to SCLK?
        self.switch_status = None   # last 0x1109 reading (2 = SCLK selected)
        self.switch_tries = 0
        self._muted = True
        self._atten = 0
        self._minus6 = False        # 0x2001 bit 1, FULL_SCALE_VOL

    # -- register access, in the datasheet's 16-bit terms -------------------

    def write(self, reg, value):
        self._write_paged(reg >> 8, reg & 0xFF, value)

    def read(self, reg):
        return self._read_paged(reg >> 8, reg & 0xFF)

    # -- bring-up ----------------------------------------------------------

    def reset_pulse(self):
        """Assert RST, per datasheet §5.1 step 1. Call with clocks stopped."""
        self._reset.value = False
        self._page = None
        time.sleep(RESET_ASSERT)

    def release_reset(self):
        """Release RST -- clocks must already be running."""
        self._reset.value = True
        time.sleep(CS_RESET_SETTLE)

    def init(self, check_id=True):
        """Configure the chip. RST must already have been released.

        Raises `CodecError` if the part does not identify itself, or if the
        internal MCLK never switches over to SCLK -- which on this board means
        the 3.072 MHz oscillator is not running, and nothing downstream (the
        speaker included) will work either.
        """
        self.device_id = (self.read(CS_DEVID_AB), self.read(CS_DEVID_CD),
                          self.read(CS_DEVID_E))
        if check_id and self.device_id[0] != 0x42:
            raise CodecError(
                "CS42L42 device ID reads {} -- expected 0x42 first".format(
                    tuple(hex(b) for b in self.device_id)))

        for reg, value in CS_INIT_CLOCKS:
            self.write(reg, value)

        # Datasheet 4.2: confirm the RCO is powered down, i.e. SCLK is now the
        # internal MCLK. Bounded: 10 tries, 1 ms apart.
        self.clock_ok = False
        for i in range(CS_SWITCH_RETRIES):
            time.sleep(CS_SWITCH_POLL)
            self.switch_tries = i + 1
            self.switch_status = self.read(CS_OSC_SWITCH_STATUS)
            if self.switch_status == 0x02:
                self.clock_ok = True
                break
        if not self.clock_ok:
            raise CodecError(
                "CS42L42 oscillator switch timed out (0x1109 = {}) -- is "
                "OSC_EN high and the 3.072 MHz oscillator running?".format(
                    self.switch_status))

        for reg, value in CS_INIT_AUDIO:
            self.write(reg, value)
        time.sleep(CS_POWER_UP)
        for reg, value in CS_INIT_OUTPUT:
            self.write(reg, value)
        self._muted = True
        self._atten = 0
        self._minus6 = False

    # -- what a caller actually wants --------------------------------------

    @property
    def headphones_connected(self):
        """True while something is in the jack.

        This is the wiki's `(0x1B77 >> 7) & 1`, and it is measured, not
        assumed. A cued capture on Device A (`sp1_codecs_check.py detect`,
        headphones in and out twice on a 5 s metronome) has that bit set for
        both "in" windows and clear for all three "empty" ones: 0x96 plugged,
        0x16 empty.

        The tip/ring sense pair (0x1B78 bits 5/4) that the Linux driver
        (`sound/soc/codecs/cs42l42.c`) switches on stayed frozen at 0xD0 --
        permanently "unplugged" -- across that whole capture. The driver reads
        those bits from inside a tip-sense interrupt handler, and nothing here
        services that interrupt, so on a polled port they never update.
        `detect_status` still returns both if you want to look.

        Expect up to ~2 s of lag: the observed transitions trailed the cue by
        1.2-2.0 s, which is the detect block's own debounce (0x1B73) plus a
        human hand. Anything polling this should not treat it as instant.

        Detect is only armed by the last two writes of `init()`; before that
        this reads whatever the chip powered up with.
        """
        return bool(self.read(CS_DET_STATUS1) & CS_HP_PLUGGED)

    @property
    def detect_status(self):
        """Raw (0x1B77, 0x1B78) -- for arguing about the above."""
        return self.read(CS_DET_STATUS1), self.read(CS_TSRS_PLUG_STATUS)

    def _write_hp_ctl(self, muted, minus6):
        """Read-modify-write 0x2001: the mutes and FULL_SCALE_VOL share it.

        Only bits 3/2 (analog mute B/A) and bit 1 (FULL_SCALE_VOL) are ours;
        everything else the chip has in there is read back and put back. Bit 0
        is forced set because every register sequence this board is known to
        work with sets it (the wiki's, the looper's, the datasheet's example),
        and an unconfigured part reads 0x00 -- so preserving alone could write
        an unmute value nobody has ever heard.
        """
        value = self.read(CS_HP_CTL) & ~(CS_HP_MUTE_BITS | CS_HP_FULL_SCALE_VOL)
        value = (value | CS_HP_CTL_RESERVED) & 0xFF
        if muted:
            value |= CS_HP_MUTE_BITS
        if minus6:
            value |= CS_HP_FULL_SCALE_VOL
        self.write(CS_HP_CTL, value)
        self._muted = muted
        self._minus6 = minus6

    @property
    def muted(self):
        return self._muted

    @muted.setter
    def muted(self, value):
        self._write_hp_ctl(bool(value), self._minus6)

    @property
    def full_scale_minus6(self):
        """The headphone amp's -6 dB pad (0x2001 bit 1, `FULL_SCALE_VOL`).

        Worth its datasheet 6 dB, measured at 7.1.c, and the natural guard for
        a first listen: set it *before* unmuting and whatever the volume
        setting turns out to mean, it means 6 dB less. It is an analog output
        control, not the mixer attenuator `volume` drives, so the two stack.

        The datasheet (p. 160) wants the output muted across a change of this
        bit, which is what the setter does: if the amp is live it mutes, moves
        the bit, and unmutes again.
        """
        return self._minus6

    @full_scale_minus6.setter
    def full_scale_minus6(self, value):
        value = bool(value)
        if value == self._minus6:
            return
        was_live = not self._muted
        self._write_hp_ctl(True, value)
        if was_live:
            self._write_hp_ctl(False, value)

    @property
    def volume_db(self):
        """Mixer attenuation in dB, 0.0 (full scale) down to -63.0."""
        return -float(self._atten)

    @volume_db.setter
    def volume_db(self, db):
        atten = int(round(-db))
        if atten < 0:
            atten = 0
        elif atten > CS_VOL_MAX_ATTEN:
            atten = CS_VOL_MAX_ATTEN
        self.write(CS_MIXER_CHA_VOL, atten)
        self.write(CS_MIXER_CHB_VOL, atten)
        self._atten = atten

    @property
    def volume(self):
        """0.0-1.0 over the usable attenuation range. See `volume_db`."""
        return 1.0 - self._atten / float(CS_VOL_MAX_ATTEN)

    @volume.setter
    def volume(self, value):
        self.volume_db = _fraction_to_db(value, -float(CS_VOL_MAX_ATTEN))


class TAS2505(_Device):
    """The speaker amp. A clock slave to the oscillator and the CS42L42.

    Comes out of `init()` muted with the class-D driver powered down; raise
    `speaker` to make it live. Its PLL locks to BCLK, so the oscillator has to
    be running before `init()` -- the chip will happily accept the register
    writes without it and simply never produce a sample.
    """

    def __init__(self, i2c, reset, address=TAS2505_ADDRESS):
        super().__init__(i2c, address)
        self._reset = reset
        self._muted = True
        self._speaker = False
        self._db = 0.0
        self._driver_gain = 6

    def write(self, page, reg, value):
        self._write_paged(page, reg, value)

    def read(self, page, reg):
        return self._read_paged(page, reg)

    # -- bring-up ----------------------------------------------------------

    def reset_pulse(self):
        self._reset.value = False
        self._page = None
        time.sleep(RESET_ASSERT)

    def release_reset(self):
        self._reset.value = True
        time.sleep(TAS_RESET_SETTLE)

    def init(self):
        """Configure the chip. RST must already have been released."""
        self.write(0, TAS_SW_RESET, 0x01)
        self._page = 0        # a software reset lands the chip back on page 0
        time.sleep(TAS_SW_RESET_SETTLE)

        for page, reg, value in TAS_INIT_CLOCKS:
            self.write(page, reg, value)
        time.sleep(TAS_PLL_LOCK)
        for page, reg, value in TAS_INIT_DIVIDERS:
            self.write(page, reg, value)
        for page, reg, value in TAS_INIT_OUTPUT:
            self.write(page, reg, value)
        self._muted = True
        self._speaker = False
        self._db = 0.0
        self._driver_gain = 6

    # -- what a caller actually wants --------------------------------------

    @property
    def muted(self):
        return self._muted

    @muted.setter
    def muted(self, value):
        value = bool(value)
        self.write(0, TAS_DAC_MUTE, TAS_MUTED if value else TAS_UNMUTED)
        self._muted = value

    @property
    def speaker(self):
        """Class-D driver powered up. Mute before dropping this, not after."""
        return self._speaker

    @speaker.setter
    def speaker(self, value):
        value = bool(value)
        self.write(1, TAS_SPK_POWER, 0x02 if value else 0x00)
        self._speaker = value

    @property
    def driver_gain_db(self):
        """Class-D output gain: one of 6, 12, 18, 24 dB."""
        return self._driver_gain

    @driver_gain_db.setter
    def driver_gain_db(self, db):
        db = int(db)
        if db not in TAS_DRIVER_GAINS:
            raise ValueError("driver gain must be one of {}".format(
                sorted(TAS_DRIVER_GAINS)))
        self.write(1, TAS_SPK_DRIVER_GAIN, TAS_DRIVER_GAINS[db])
        self._driver_gain = db

    @property
    def volume_db(self):
        """DAC digital gain, 0.0 dB down to -63.5, in 0.5 dB steps."""
        return self._db

    @volume_db.setter
    def volume_db(self, db):
        if db > 0.0:
            db = 0.0
        elif db < TAS_VOL_MIN_DB:
            db = TAS_VOL_MIN_DB
        steps = int(round(db * 2))
        self.write(0, TAS_DAC_VOLUME, steps & 0xFF)
        self._db = steps / 2.0

    @property
    def volume(self):
        """0.0-1.0 over the usable attenuation range. See `volume_db`."""
        return 1.0 - self._db / TAS_VOL_MIN_DB

    @volume.setter
    def volume(self, value):
        self.volume_db = _fraction_to_db(value, TAS_VOL_MIN_DB)


def _fraction_to_db(value, min_db):
    """0.0-1.0 -> dB, linear in dB (so it is linear in perceived loudness)."""
    if value <= 0.0:
        return min_db
    if value >= 1.0:
        return 0.0
    return min_db * (1.0 - value)


# --------------------------------------------------------------------------

class Codecs:
    """Both codecs, the oscillator, and the order they have to be touched in.

        with sp1_codecs.Codecs() as codecs:
            codecs.volume = 0.5
            codecs.muted = False

    Construction brings everything up: oscillator on, CS42L42 out of reset and
    configured (which starts LRCLK), then the TAS2505. Both come up **muted**
    and the speaker driver powered down, so nothing makes a noise until a
    caller says so.

    `speaker=False` skips the TAS2505; there is deliberately no matching
    option for the CS42L42, because it is the frame master and even a
    speaker-only setup has to configure it. Pass `oscillator=` your own
    `DigitalInOut` on `board.OSC_EN` if something else already owns that pin
    (audio code will, at 7.1).
    """

    def __init__(self, i2c=None, speaker=True,
                 oscillator=None, init=True, check_id=True):
        self.i2c = board.I2C() if i2c is None else i2c

        self._owns_osc = oscillator is None
        if oscillator is None:
            oscillator = digitalio.DigitalInOut(board.OSC_EN)
            oscillator.direction = digitalio.Direction.OUTPUT
        self.oscillator = oscillator

        self._cs_reset = self._tas_reset = None
        self.headphone = self.speaker = None
        try:
            self._cs_reset = _output(board.CS42_RESET, False)
            self.headphone = CS42L42(self.i2c, self._cs_reset)
            if speaker:
                self._tas_reset = _output(board.TAS_RESET, False)
                self.speaker = TAS2505(self.i2c, self._tas_reset)
            if init:
                self.init(check_id=check_id)
        except Exception:
            self.deinit()
            raise

    def init(self, check_id=True):
        """Run the whole bring-up. Safe to call again after `power_down()`."""
        # Datasheet §5.1: RST asserted *before* clocks appear, released after.
        self.headphone.reset_pulse()
        if self.speaker is not None:
            self.speaker.reset_pulse()

        self.oscillator.value = True
        time.sleep(OSC_SETTLE)

        self.headphone.release_reset()
        self.headphone.init(check_id=check_id)

        if self.speaker is not None:
            self.speaker.release_reset()
            self.speaker.init()

    # -- the aggregate controls --------------------------------------------

    @property
    def headphones_connected(self):
        return self.headphone.headphones_connected

    @property
    def muted(self):
        """True when everything that can make a sound is muted."""
        return self.headphone.muted and (
            self.speaker is None or self.speaker.muted)

    @muted.setter
    def muted(self, value):
        self.headphone.muted = value
        if self.speaker is not None:
            self.speaker.muted = value

    @property
    def volume(self):
        """Headphone volume, 0.0-1.0. Setting it sets both outputs."""
        return self.headphone.volume

    @volume.setter
    def volume(self, value):
        self.headphone.volume = value
        if self.speaker is not None:
            self.speaker.volume = value

    def clock_status(self):
        """What the CS42L42 says about the clock tree: (ok, raw 0x1109)."""
        return self.headphone.clock_ok, self.headphone.switch_status

    # -- shutdown ----------------------------------------------------------

    def power_down(self):
        """Quiet the audio hardware, in the order the looper learned to.

        Mute the CS42L42, mute and soft-reset the TAS2505, hold the CS42L42 in
        reset, then drop the oscillator -- the last one matters most, since it
        draws current straight through `SYSTEM_OFF`. This is the codec half of
        plan v2 §6.3; the rest of the off sequence (eMMC rail, LEDs, the
        `SYSTEM_OFF` itself) is C code that already runs on every VM reset.

        Leaves the objects alive, so `init()` can bring it all back.
        """
        try:
            if self.headphone is not None:
                self.headphone.muted = True
            if self.speaker is not None:
                self.speaker.muted = True
                self.speaker.speaker = False
                self.speaker.write(0, TAS_SW_RESET, 0x01)
        except (OSError, CodecError):
            # A codec that has stopped answering must not be able to stop us
            # from dropping the rails, which is the part that saves a battery.
            pass
        if self._tas_reset is not None:
            self._tas_reset.value = False
        if self._cs_reset is not None:
            self._cs_reset.value = False
        self.oscillator.value = False

    def deinit(self):
        """Power down, then release every pin. Safe to call twice."""
        if self.oscillator is not None:
            self.power_down()
        for pin in (self._cs_reset, self._tas_reset):
            if pin is not None:
                pin.deinit()
        self._cs_reset = self._tas_reset = None
        self.headphone = self.speaker = None
        if self.oscillator is not None and self._owns_osc:
            self.oscillator.deinit()
        self.oscillator = None
        # `board.I2C()` is a singleton shared with anything else that asked for
        # it, so the bus is deliberately never deinit'd here.

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.deinit()


def _output(pin, value):
    out = digitalio.DigitalInOut(pin)
    out.direction = digitalio.Direction.OUTPUT
    out.value = value
    return out


# --------------------------------------------------------------------------

def report(codecs=None):
    """Print what the codecs say about themselves. The hand-check to run first.

        import sp1_codecs; sp1_codecs.report()
    """
    own = codecs is None
    c = codecs or Codecs()
    try:
        print("i2c scan     ", [hex(a) for a in scan(c.i2c)])
        print("cs42l42 id   ", tuple(hex(b) for b in c.headphone.device_id))
        print("clock switch ", "ok" if c.headphone.clock_ok else "FAILED",
              "(0x1109 = {}, {} tries)".format(
                  c.headphone.switch_status, c.headphone.switch_tries))
        print("headphones   ", "connected" if c.headphones_connected else "out")
        print("muted        ", c.muted)
        print("volume       ", "{:.2f} ({:.0f} dB hp)".format(
            c.volume, c.headphone.volume_db))
        if c.speaker is not None:
            print("speaker      ", "on" if c.speaker.speaker else "off",
                  "driver +{} dB".format(c.speaker.driver_gain_db))
    finally:
        if own:
            c.deinit()
