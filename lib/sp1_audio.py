"""Audio out on the TE YZY SP-1 under CircuitPython: the glue for phase 7.1.

Runs on the device. Copy to CIRCUITPY/lib/ next to `sp1_codecs.py` and:

    import audiocore, sp1_audio

    with sp1_audio.Audio(output="headphones", volume=0.4) as audio:
        audio.play(audiocore.WaveFile("/hello.wav"))
        while audio.playing:
            pass

`Audio` owns the three things that have to happen in one particular order and
that nothing else on this board does for you:

  1. **`OSC_EN` (P0.13) up first.** The 3.072 MHz oscillator is the audio time
     base for the whole board -- the CS42L42 PLLs off it and then generates
     LRCK, the TAS2505 PLLs off it separately. Nothing works until it runs,
     and it draws current straight through `SYSTEM_OFF`, so it has to come
     back down again (`deinit()`, or the `with` block above).
  2. **The codecs, muted** (`sp1_codecs.Codecs`), which is what starts LRCK.
  3. **`audiobusio.I2SOut(..., external_clock=True)`** -- the nRF52840 is I2S
     *slave* on this board, on both clocks. That mode exists in the nordic
     port because 7.1.a added it; on an older image the constructor raises
     `NotImplementedError`.

Then it keeps two disciplines that phase 7.1 paid for in measurements, so that
callers do not have to remember them:

  * **Mute before you stop the bus.** A stopped I2S bus holds its last sample.
    Into a live class-D speaker driver that is a **+20.9 dB** click, where
    muting over I2C first is +7.1 dB -- 14 dB, measured five times (7.1.e).
    Every path here that stops the stream, swaps the sample or drops the
    speaker driver mutes over I2C first.
  * **48 kHz, or nothing.** `LRCK` is 12.000 MHz / 250 = 48.000 kHz exactly
    (measured absolutely to ±500 ppm at 7.1.c) and CircuitPython does not
    resample, so a 44.1 kHz file plays **8.84 % sharp** -- measured, not
    estimated (7.1.d). `play()` therefore *refuses* anything that is not
    48 kHz rather than playing it wrong; pass `strict=False` if you want the
    old behaviour. Convert files on the host:
    `ffmpeg -i in.wav -ar 48000 -ac 2 -sample_fmt s16 out.wav`.

Formats: **16-bit stereo, 48 kHz**. The bus slots are 24-bit and the nRF fills
the top 16 bits of each -- bit-exact, and measured at -62.8 dB distortion
(7.1.c), so nothing is lost by the padding. Mono samples play into one channel
only; that is the I2S peripheral's behaviour, not something this file can fix.

Storage, not RAM, is the limit: the CIRCUITPY drive holds **0.74 s** of 48 kHz
stereo (256 KB at 192 kB/s), so anything longer than a UI blip is either
synthesised or streamed from elsewhere. A `WaveFile` costs 816 B of heap and
the I2S DMA buffers 6176 B, with no leak across repeated plays (7.1.d).

**A user loop may do anything.** The refill runs in `port_background_tick()`,
not on the VM's path, so audio survives a 68 ms `read()` and a 1.9 s host MSC
write without a glitch (7.1.d, nine conditions). There is no 16 ms deadline on
your code -- that deadline is the supervisor's.

Routing
-------

`output` is one of `"headphones"`, `"speaker"`, `"both"`, `"none"` or
`"auto"`, and it is **policy, not hardware**: the SP-1 does no automatic jack
switching in either direction. 7.1.e watched the speaker play with the jack
detect reading "headphones in" the whole time, and nothing in the board or the
codecs consults it. So the default is explicit -- what you asked for is what
plays -- and `"auto"` is opt-in:

    audio = sp1_audio.Audio(output="auto")   # headphones if plugged, else speaker
    while True:
        audio.update()                       # poll: jack detect lags ~2 s
        ...

`"auto"` is a *poll*, not an interrupt: `headphones_connected` is the
CS42L42's debounced detect block and trails a plug or a pull by 1.2-2.0 s
(6.2), and nothing services the tip-sense interrupt on a polled port. Calling
`update()` more often than a few times a second buys nothing but I2C traffic.

Levels
------

`volume` (0.0-1.0) is the CS42L42 mixer attenuation, linear in dB over 0 to
-63 dB and accurate to 0.6 dB (7.1.c). `minus6` is the amp's own -6 dB pad
(`FULL_SCALE_VOL`), the guard worth setting before a first listen at an
unknown level. The speaker has its **own** level (`speaker_volume`, and
`speaker_gain` for the class-D driver's 6/12/18/24 dB), because it needs far
more of it than headphones do: the two ladders cancel to 0.1 dB (7.1.e), so
+6 dB of driver gain and +6 dB of digital volume are interchangeable, and this
file leaves the driver at the library's quiet default and moves the digital
one.

Power-off, and Ctrl-D
---------------------

Nothing here has to be called on the way out. The power-off gesture mutes both
codecs over bit-banged I2C before the rails drop (heard doing exactly that at
7.1.f), and since 7.1.g the same C `quiesce_codecs()` runs on every VM reset,
so Ctrl-D during speaker playback no longer pops. `deinit()` is still the
right thing to call when *your program* is done with the audio path, because
it is what drops the oscillator.
"""

import time

import board
import digitalio

import audiobusio
import audiocore                                       # noqa: F401  (docs)

import sp1_codecs

__version__ = "1.0.0"

# The one sample rate this board has. 3.072 MHz SCLK -> PLL 12.000 MHz ->
# /250. Measured absolutely at 7.1.c, ±500 ppm.
RATE = 48000

OUTPUTS = ("none", "headphones", "speaker", "both", "auto")

# Speaker defaults: the library's quiet driver gain, with the digital volume
# doing the work. 7.1.e's working point, ~20 dB up on the headphone level.
SPEAKER_VOLUME = 0.85       # of 0 to -63.5 dB digital: -9.5 dB
SPEAKER_GAIN = 12           # class-D driver, dB: one of 6/12/18/24

# Powering the class-D driver down ticks ~4 dB over a room-noise peak whether
# or not the DAC is muted (7.1.e) -- it is the driver's own power-down step,
# not the bus holding a sample, so no ordering fixes it. See `speaker_ramp`.
RAMP_STEPS = 6
RAMP_PAUSE = 0.004


class Audio:
    """The oscillator, both codecs and the I2S bus, in the order they need.

    Comes up **muted**, like `Codecs` does: construct it, `play()` something,
    then `muted = False`. Everything is bounded and nothing here waits on the
    hardware (plan v2 §2.2).
    """

    def __init__(self, output="headphones", volume=0.5, minus6=False,
                 speaker_volume=SPEAKER_VOLUME, speaker_gain=SPEAKER_GAIN,
                 speaker_ramp=False, speaker=True, codecs=None, i2c=None,
                 check_id=True):
        if output not in OUTPUTS:
            raise ValueError("output must be one of {}".format(OUTPUTS))

        self.speaker_ramp = speaker_ramp
        self._output = output
        self._muted = True
        self._sample = None
        self._loop = False

        self._owns_codecs = codecs is None
        self._osc = None
        self.codecs = codecs
        self.i2s = None
        try:
            if self._owns_codecs:
                # OSC_EN is claimed here rather than inside Codecs so that the
                # audio path is visibly the owner of the board's time base --
                # and so that a caller who hands us their own Codecs keeps
                # theirs.
                self._osc = digitalio.DigitalInOut(board.OSC_EN)
                self._osc.direction = digitalio.Direction.OUTPUT
                self._osc.value = False
                self.codecs = sp1_codecs.Codecs(
                    i2c=i2c, speaker=speaker, oscillator=self._osc,
                    check_id=check_id)

            ok, raw = self.codecs.clock_status()
            if not ok:
                raise sp1_codecs.CodecError(
                    "clock tree is not up (0x1109 = {}) -- no LRCK, so the "
                    "I2S peripheral would wait for a clock that never "
                    "comes".format(raw))

            self.codecs.headphone.muted = True
            self.codecs.headphone.full_scale_minus6 = minus6
            self.codecs.headphone.volume = volume
            if self.codecs.speaker is not None:
                self.codecs.speaker.muted = True
                self.codecs.speaker.speaker = False
                self.codecs.speaker.driver_gain_db = speaker_gain
                self.codecs.speaker.volume = speaker_volume

            self.i2s = audiobusio.I2SOut(board.I2S_BCLK, board.I2S_LRCLK,
                                         board.I2S_DATA, external_clock=True)
        except Exception:
            self.deinit()
            raise

    # -- playing -----------------------------------------------------------

    def play(self, sample, loop=False, strict=True):
        """Play a 48 kHz sample, muting across the swap (plan A5).

        `sample` is anything `audiobusio.I2SOut.play()` takes: a
        `RawSample`, a `WaveFile`, an `audiomixer.Mixer`. Raises `ValueError`
        for any other sample rate -- see the module docstring; `strict=False`
        plays it anyway, 8.84 % sharp in the 44.1 kHz case.

        Leaves the output muted or unmuted exactly as it found it, so
        `play()` during playback is a seamless-as-the-hardware-allows swap
        and `play()` from cold stays silent until you unmute.
        """
        rate = getattr(sample, "sample_rate", RATE)
        if strict and rate != RATE:
            raise ValueError(
                "this board is {} Hz only ({} Hz would play {:+.2f} % off "
                "pitch) -- resample on the host, or pass "
                "strict=False".format(RATE, rate, 100.0 * (RATE - rate) / rate))

        live = not self._muted
        if live:
            self._mute_all()                  # before the bus stops. Always.
        self.i2s.stop()
        self._sample = sample
        self._loop = loop
        self.i2s.play(sample, loop=loop)
        if live:
            self._apply_output()

    def stop(self):
        """Mute over I2C, then stop the bus. Idempotent."""
        self._mute_all()
        self._muted = True
        if self.i2s is not None:
            self.i2s.stop()
        self._sample = None

    def pause(self):
        """Mute and pause the stream (the bus keeps its slot)."""
        self._mute_all()
        self._muted = True
        if self.i2s is not None and self.i2s.playing:
            self.i2s.pause()

    def resume(self):
        if self.i2s is not None and self.i2s.paused:
            self.i2s.resume()

    @property
    def playing(self):
        return self.i2s is not None and self.i2s.playing

    # -- level and routing -------------------------------------------------

    @property
    def muted(self):
        """The master mute. False routes according to `output`."""
        return self._muted

    @muted.setter
    def muted(self, value):
        value = bool(value)
        self._muted = value
        if value:
            self._mute_all()
        else:
            self._apply_output()

    @property
    def output(self):
        """Which outputs are live: see OUTPUTS. Policy, not hardware."""
        return self._output

    @output.setter
    def output(self, value):
        if value not in OUTPUTS:
            raise ValueError("output must be one of {}".format(OUTPUTS))
        self._output = value
        if self._muted:
            self._mute_all()      # still muted, but drop the driver if it went
        else:
            self._apply_output()

    def update(self):
        """Re-check the jack in `output="auto"`. Returns True if it changed.

        Cheap to call in a main loop, but pointless to call fast: jack detect
        is debounced in the codec and trails reality by 1.2-2.0 s.
        """
        if self._output != "auto" or self._muted:
            return False
        want = self._auto_targets()
        if want == self._live:
            return False
        self._apply_output()
        return True

    @property
    def headphones_connected(self):
        """The CS42L42's debounced jack detect. Nothing routes on it for you."""
        return self.codecs.headphones_connected

    @property
    def volume(self):
        """Headphone level, 0.0-1.0 (linear in dB). The speaker has its own."""
        return self.codecs.headphone.volume

    @volume.setter
    def volume(self, value):
        self.codecs.headphone.volume = value

    @property
    def minus6(self):
        """The headphone amp's -6 dB pad -- the first-listen guard."""
        return self.codecs.headphone.full_scale_minus6

    @minus6.setter
    def minus6(self, value):
        self.codecs.headphone.full_scale_minus6 = value

    @property
    def speaker_volume(self):
        return None if self.codecs.speaker is None else self.codecs.speaker.volume

    @speaker_volume.setter
    def speaker_volume(self, value):
        if self.codecs.speaker is not None:
            self.codecs.speaker.volume = value

    @property
    def speaker_gain(self):
        return (None if self.codecs.speaker is None
                else self.codecs.speaker.driver_gain_db)

    @speaker_gain.setter
    def speaker_gain(self, value):
        if self.codecs.speaker is not None:
            self.codecs.speaker.driver_gain_db = value

    # -- the routing itself ------------------------------------------------

    @property
    def _live(self):
        hp = not self.codecs.headphone.muted
        spk = (self.codecs.speaker is not None and
               self.codecs.speaker.speaker and not self.codecs.speaker.muted)
        return hp, spk

    def _auto_targets(self):
        """(headphones, speaker) for the current `output`."""
        out = self._output
        if out == "auto":
            out = "headphones" if self.headphones_connected else "speaker"
        if out == "none":
            return False, False
        if out == "both":
            return True, True
        return out == "headphones", out == "speaker"

    def _apply_output(self):
        hp, spk = self._auto_targets()
        if self.codecs.speaker is None:
            spk = False
        # Up before down, so a switch between outputs never leaves a gap
        # longer than the I2C writes take; down last, and always muted first.
        if spk:
            self._speaker_up()
        self.codecs.headphone.muted = not hp
        if not spk:
            self._speaker_down()

    def _mute_all(self):
        self.codecs.headphone.muted = True
        self._speaker_down()

    def _speaker_up(self):
        spk = self.codecs.speaker
        if spk is None:
            return
        spk.speaker = True            # class-D driver, then unmute (7.1.e:
        spk.muted = False             # both edges measured silent this way)

    def _speaker_down(self):
        """Mute, optionally ramp, then power the driver down. Never the reverse.

        The mute is A5's 14 dB. The ramp is not: the driver's own power-down
        step ticks ~4 dB over a room-noise peak with the DAC already muted
        (7.1.e), so this walks the *digital* volume down first in case the
        signal path still has charge in it. It is off by default because it
        costs ~25 ms and 7.1.g could not measure it helping; `speaker_ramp=True`
        if the tick bothers you.
        """
        spk = self.codecs.speaker
        if spk is None:
            return
        was_up = spk.speaker
        spk.muted = True
        if was_up and self.speaker_ramp:
            db = spk.volume_db
            for i in range(RAMP_STEPS):
                spk.volume_db = db + (sp1_codecs.TAS_VOL_MIN_DB - db) * \
                    (i + 1) / float(RAMP_STEPS)
                time.sleep(RAMP_PAUSE)
            spk.speaker = False
            spk.volume_db = db
        else:
            spk.speaker = False

    # -- shutdown ----------------------------------------------------------

    def deinit(self):
        """Mute, stop, release the bus, then power the codecs and the
        oscillator down. Safe to call twice, and safe on a half-built object."""
        if self.codecs is not None:
            try:
                self._mute_all()
            except Exception:
                pass            # a codec that has stopped answering must not
                                # be able to stop us dropping the oscillator
        self._muted = True
        if self.i2s is not None:
            self.i2s.stop()
            self.i2s.deinit()
            self.i2s = None
        self._sample = None
        if self.codecs is not None and self._owns_codecs:
            self.codecs.deinit()        # power_down() drops OSC_EN, and
            self.codecs = None          # releases the reset lines
        if self._osc is not None:
            # Ours, not the Codecs': it was passed in, so `Codecs` deliberately
            # left it alone (`_owns_osc` is False there).
            self._osc.deinit()
            self._osc = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.deinit()


# --------------------------------------------------------------------------
# small helpers, so that "make a sound" is one line

def sine(hz=440, amplitude=6000, frames=1200):
    """A seamless looping stereo `RawSample` at `hz`.

    `frames` at 48 kHz must hold a whole number of cycles or the loop point
    clicks: the default 1200 frames (25 ms) is exact for 440, 880 and 1000 Hz
    among others. Raises if it is not.
    """
    import array
    import math

    cycles = hz * frames / float(RATE)
    if abs(cycles - round(cycles)) > 1e-9:
        raise ValueError(
            "{} Hz is {:.3f} cycles in {} frames -- the loop point would "
            "click; pick a frequency that divides evenly".format(
                hz, cycles, frames))
    cycles = int(round(cycles))
    # array('h', bytearray(n)) reinterprets the bytes as machine words. The
    # obvious array('h', [0] * n) builds an n-element list of ints first and is
    # a MemoryError on a 256 KB part.
    buf = array.array('h', bytearray(frames * 4))
    for i in range(frames):
        v = int(amplitude * math.sin(2 * math.pi * cycles * i / frames))
        buf[2 * i] = v
        buf[2 * i + 1] = v
    return audiocore.RawSample(buf, channel_count=2, sample_rate=RATE)


def wave(path):
    """`audiocore.WaveFile` with this board's contract checked up front.

    The file stays open for as long as it plays -- close it (or let the
    `WaveFile` be collected) when you are done.
    """
    w = audiocore.WaveFile(path)
    if w.sample_rate != RATE:
        raise ValueError(
            "{} is {} Hz; this board plays {} Hz only (it would be "
            "{:+.2f} % off pitch). ffmpeg -i in.wav -ar 48000 -ac 2 "
            "-sample_fmt s16 out.wav".format(
                path, w.sample_rate, RATE,
                100.0 * (RATE - w.sample_rate) / w.sample_rate))
    return w


def report(audio=None):
    """Print what the audio path says about itself.

        import sp1_audio; sp1_audio.report()
    """
    own = audio is None
    a = audio or Audio()
    try:
        ok, raw = a.codecs.clock_status()
        print("clock tree   ", hex(raw) if raw is not None else "?",
              "ok" if ok else "NOT SWITCHED -- oscillator?")
        print("i2s          ", "playing" if a.playing else "idle",
              "(slave, external clock, {} Hz)".format(RATE))
        print("output       ", a.output, "->",
              "headphones" if a._live[0] else "-",
              "+ speaker" if a._live[1] else "")
        print("muted        ", a.muted)
        print("volume       ", "{:.2f} ({:.0f} dB{})".format(
            a.volume, a.codecs.headphone.volume_db,
            ", -6 dB pad" if a.minus6 else ""))
        if a.codecs.speaker is not None:
            print("speaker      ", "{:.2f} ({:.1f} dB digital + {} dB "
                  "driver)".format(a.speaker_volume,
                                   a.codecs.speaker.volume_db, a.speaker_gain))
        print("jack detect  ",
              "connected" if a.headphones_connected else "out",
              "(policy only -- nothing routes on it unless output='auto')")
    finally:
        if own:
            a.deinit()
