"""Four stems off the eMMC *as four WAV files*, four faders riding them.

Runs on the device. It lives in the drive root; copied to `code.py` it plays
the whole song on reset, and imported at the REPL it plays nothing until you
call `run()`, so the arguments below are reachable without interrupting a song
first. `sp1_wavplayer.py`, `sp1_audio.py`, `sp1_codecs.py` and
`sp1_controls.py` all have to be in `CIRCUITPY/lib/`.

    FADER1  stem 0        FADER3  stem 2
    FADER2  stem 1        FADER4  stem 3

    bottom stop = silent, top stop = the level the stems were mastered at.

Ctrl-C at the REPL stops it. `run()` takes the whole song by default:

    import code_fader_demo as d
    d.run(seconds=30)                 # a taste
    d.run(at=60.0, volume=0.5)        # a minute in, louder
    d.run(poll="all")                 # all four faders every chunk (see below)

What this is
------------

7.3.d's player (`sp1_wavplayer.Player`) plays a song's four stems as four
ordinary 48 kHz/16-bit/stereo WAVs off a FAT volume -- four `readinto()`s a
chunk and no decode -- through four `audiomixer` voices, and a voice's `level`
is a live gain that the mixer's C mixdown applies on its next block. So a fader
is already wired to a stem in everything but the wire. This file is the wire:
it opens the same pieces `sp1_wavplayer.listen()` does (the read-only `/sd`
mount, the song directory, the audio path, the player), adds `sp1_controls`'
faders, and hands the player an `on_chunk` hook that samples the faders and
writes the four voice levels.

**This is version 2, repointed from TE's raw-sector album format at
`sp1_player`/`sp1_album` onto `sp1_wavplayer` (phase 7.3.e).** The fader half
did not change at all -- `FaderMix` is the same class, and it is the same class
because the two players deliberately present the same `levels`/`on_chunk`/
`mixer.voice` surface. What changed is everything about the *shape* of a chunk
(512 B PCM blocks, not 8 KB TE sectors) and, because of that, what the hook can
afford. See `backups/code_fader_demo_sectors_v1.0.0.py` for the album version.

Where the fader poll runs, and what it costs
--------------------------------------------

CircuitPython gives a Python program no thread and no callback, so there is
exactly one place to poll: `Player.play()`'s `on_chunk` hook, which fires once
a chunk *after* the handover. That is the only spot in the loop with slack in
front of it, and it is the same slack the refill runs on -- so the size of the
slack is the whole story, and it is the number that changed:

    album format, 4 stems (7.2.w.f)  fill 0.98 of a 42.5 ms chunk   ~0.85 ms
    four WAVs,    4 stems (7.3.e)    fill 0.72 of a 40.0 ms chunk   11.1 ms

Measured on Device A, 2026-08-14, at rest (no fader moving); unchanged by the
new player, since these are ADC reads and Python:

    Controls.update(), faders only        546 us      + 122 us for .fader_raw
    all four, unrolled (`poll=4`)         395 us
    one fader, round robin (`poll=1`)     131 us
    a fader that *moved*                  +100 us for that stem (scale + 2 levels)

`poll` is how many of the four to sample per chunk, round robin -- so it trades
~130 us of the chunk's slack against each fader's update rate. On the album
player that trade was tight enough that `poll=4` dripped about one underrun a
minute; here it is not close. 30 s of `Real Existence`, all four stems, a soft
reboot before each row so they get the same heap, nothing else changed (7.3.e,
`tools/sp1_fader_demo_check.py poll`):

    poll   per fader   worst fill / mean   underruns   slips     (player)
    4      25 Hz       0.684 / 0.609       0 / 750     0 / 750    sp1_wavplayer
    2      12.5 Hz     0.687 / 0.610       0 / 750     0 / 750    sp1_wavplayer
    1       6.3 Hz     0.701 / 0.610       0 / 750     0 / 750    sp1_wavplayer
    4      24 Hz       1.00  of 35.4 ms    3 / 7,113   3 / 7,113  sp1_player (v1)
    2      12 Hz       0.97  of 42.5 ms    0 / 5,928   0 / 5,928  sp1_player (v1)

The three WAV rows are the same run three times over: **the fader poll is not
measurable in the refill any more.** What separates them is 0.017 of a *worst*
chunk, which is inside the +/-0.02 spread 7.3.d measured on that statistic
between identical runs, and the means are identical to three places. Timed
directly (`measure=True`, poll=4) the hook costs **589 us a chunk, 1.5% of a
40 ms chunk**, worst 854 us -- with the timing's own two allocations in it.

Hence the default is now **4** -- all four faders every chunk, which is the
responsive setting and the one the phase existed to make affordable. `poll=2`
and `poll=1` still work and are still there; they are for a board with less
headroom than this one, and `poll=1` sets a balance fine but is sluggish to
ride.

The 546 us row is why this file does not simply call `Controls.update()` in the
hook: its per-channel loop costs more in Python overhead than the four ADC
reads it wraps (201 us for the reads themselves). `Controls` is still what owns
the pins, the LADDER_POWER rail and the scaling -- the hook borrows
`fader_scale()` and `FADER_DEADBAND` from the same module, so there is still
one definition of what a fader reading means. Only the loop is unrolled.

`play()` does not time the hook, so a hook that overruns shows up as an
underrun rather than in the fill ratio. This file can time it -- `measure=True`
-- but that is a bring-up run and not the demo: `time.monotonic_ns()` returns a
number past the small-int range, so timing makes the hook the only thing in the
whole play loop that allocates, and the collect that eventually provokes is a
3 ms hook and an underrun that an untimed run does not have. Trust the mean it
reports, not its maximum.

What this file no longer does
-----------------------------

Two helpers went away with the repoint, and both went away because
`sp1_wavplayer.Player` now does the job itself:

* **`mixer_bytes()` / `dead_air_ms()` / `build_player()`.** The mixer buffer has
  to be sized to the chunk -- `audiomixer.Mixer` produces `buffer_size / 8`
  frames a block and pads the last, part-full block of a chunk with silence
  before Python is told the voice stopped, so the dead air at a boundary is
  `block - (chunk frames mod block)` and a chunk that tiles the block *exactly*
  loses a whole block rather than nothing. This file measured that (14.5 ms a
  boundary, with zero underruns, on the first build of v1) and worked around it
  by rebuilding the player until the shape fitted. 7.3.d moved the whole idea
  into the player: `mixer_buffer=None` sizes the buffer to the chunk the heap
  granted, the chunk and its mixer are shopped for together, and
  `player.dead_air_ms` is the prediction this file used to compute. So the
  build loop is one constructor call now.
* **`chunk_ms()`.** `sp1_player` took a chunk length in milliseconds and floored
  it back into sectors; `sp1_wavplayer` takes `chunk_bytes` and rounds to whole
  512 B blocks, so there is nothing to round-trip.

Taper
-----

A mixer `level` is linear amplitude, and a linear fader on linear amplitude
spends its top third doing almost nothing audible. `TAPER = 2` squares the
fader (a square law, -12 dB at half travel) so the travel sounds even. Both
stops survive it exactly: `fader_scale()` snaps the last 0.6% of travel, so the
bottom is a true 0.0 -- silence, not a whisper -- and the top is exactly 1.0.

Levels are only written when a fader moves past `FADER_DEADBAND` (384 counts,
~0.6% of travel), so a resting fader writes nothing and a moving one steps by
at most -44 dB relative -- well under a click.

Headroom, said once
-------------------

Top of travel is unity on all four, which is the song as it was mixed, and the
mixer's `__QADD16` saturates rather than wraps, so the worst a full-up mix can
do is clip. If a particular song wants headroom, pull the faders down or drop
`volume`; nothing here scales the sum behind your back.

Where the faders start
----------------------

Wherever the sliders physically are. The panel is read once before the first
chunk and the levels are set from it, so a demo that starts with two faders
down starts with those two stems down -- there is no fade-in from unity and no
"pick up the fader" mode. That is the honest behaviour for a mixer and it is
also the only one that cannot surprise you: what you see on the panel is what
you hear from the first bar.

Measured, end to end
--------------------

Device A, 2026-08-14, `Real Existence` as four WAVs in
`/sd/songs/real_existence/`, all four stems, 7,680 B chunks (40.0 ms) with a
15,424 B mixer -- the shape the heap granted every single run of the phase
(`tools/sp1_fader_demo_check.py`):

    whole song, poll=4   0/6,298 underruns   0/6,298 slips   0.23 ms a boundary
                         251.9 s of audio in 253.3 s, worst fill 0.723, mean 0.610
    30 s,       poll=4   0/  750 underruns   0/  750 slips   0.22 ms a boundary
    30 s,       poll=2   0/  750 underruns   0/  750 slips   0.22 ms a boundary
    30 s,       poll=1   0/  750 underruns   0/  750 slips   0.22 ms a boundary

The 7.3.d player with no faders at all, for scale: the same 7,680 B shape
measured 0.706 worst and 0.61 mean, 0.23 ms a boundary. **So the faders cost
about 0.017 of a worst chunk and nothing at all of the mean.**

One thing the faders do cost, and it is not the hook: `Controls` and its four
ADCs are in the heap when the player shops for a chunk, and this board then
grants 7,680 B where 7.3.d sometimes got 9,216 (which is worth ~0.04 of the
worst-case fill). Asking for `chunk_bytes=9216` here is refused and the ladder
walks back down to 7,680, and building `Controls` *after* the player instead of
before it changes nothing -- measured both ways, same shape, same fill. It is
the heap's ceiling, not the ordering.

and the fader wiring proven from outside during playback: a forced move reaches
all four stems, each level is its own fader through the square law to within
1e-5, both banks of voices agree exactly, and four synthetic readings driven
across the travel on the board land on the square law to 1e-6.
"""

import gc
import time

import audiocore

import sp1_controls
import sp1_wavplayer

__version__ = "2.0.0"

STEMS = (0, 1, 2, 3)            # stem per fader, left to right
TAPER = 2                       # fader**TAPER -> voice level; see the docstring
FADER_POLL = 4                  # faders sampled per chunk; see poll_count()
BAR = 12                        # characters in a meter bar

# One collect in 16 chunks, which is `sp1_wavplayer`'s own default and the
# setting every number in 7.3.d was measured at. A collect costs 5.9 ms on this
# heap, so this is 368 us of a 40 ms chunk; v1 halved the rate to buy back what
# polling the faders cost, and at 11 ms of slack that trade no longer needs
# making. It is still a knob.
GC_EVERY = 16

RATE = sp1_wavplayer.RATE
BLOCK_SECONDS = sp1_wavplayer.BLOCK_SECONDS


def poll_count(poll, nstems):
    """How many faders to sample per chunk: an int 1..nstems, or "all"/"one".

    Each one costs ~130 us of the chunk's slack and each *unsampled* one adds a
    chunk to its own update period. On the WAV player four stems leave 11-13 ms
    of a 40 ms chunk spare, so the default is all of them -- see the module
    docstring for the table, and for why the album player defaulted to two."""
    if poll == "all":
        return nstems
    if poll == "one":
        return 1
    poll = int(poll)
    if not 1 <= poll <= nstems:
        raise ValueError("poll must be 1-%d, 'one' or 'all'" % nstems)
    return poll


def _bar(v):
    n = int(v * BAR + 0.5)
    return "#" * n + "-" * (BAR - n)


class FaderMix:
    """The four faders, wired to a `Player`'s four voices.

    Owns nothing but the `Controls`; the player, the audio path and the mount
    belong to whoever built them. `poll()` is the hook -- see the module
    docstring for what it is allowed to cost.

    It takes any player that presents `nstems`, `mixer.voice` and two banks of
    voices, which is both `sp1_wavplayer.Player` and `sp1_player.Player`: the
    two banks are the double-buffered handover, so stem `j` is voices `j` and
    `nstems + j` and a level has to be written to both or it changes at the
    next boundary.
    """

    def __init__(self, player, controls, taper=TAPER, poll=FADER_POLL,
                 measure=False):
        self.player = player
        self.controls = controls
        self.taper = taper
        self.per_chunk = poll_count(poll, player.nstems)
        self.next = 0
        # Timing the hook costs more than it measures, and it is the only
        # allocation in the whole play loop: `time.monotonic_ns()` returns a
        # value past the small-int range, so a timed hook makes two heap
        # objects a chunk and can trip an automatic collect -- which is the
        # 3 ms worst case (and the one underrun) a measured run reports and an
        # unmeasured one does not have. Off by default; `measure=True` for a
        # bring-up run, and read its mean rather than its maximum.
        self.measure = measure
        self.hook_us_max = 0.0
        self.hook_us_total = 0.0
        self.hook_calls = 0
        self.changes = 0

        # The pins themselves. `Controls` owns them (and the rail that gates
        # them); this is a reference to its ADCs so the hook can read them
        # without paying for the generic update loop.
        self._adc = controls._faders
        if len(self._adc) < player.nstems:
            raise ValueError("need %d faders" % player.nstems)
        self._raw = [f.value for f in self._adc]
        self._deadband = sp1_controls.FADER_DEADBAND
        self._scale = sp1_controls.fader_scale

        # Two banks of voices, so a stem is voices `j` and `nstems + j`.
        self._voice = player.mixer.voice
        self._n = player.nstems
        self.levels = [0.0] * self._n
        for i in range(self._n):
            self._set(i, self._raw[i])

    def _set(self, i, raw):
        """One fader's raw reading -> both banks' level for that stem."""
        g = self._scale(raw)
        if self.taper != 1:
            g = g ** self.taper
        self.levels[i] = g
        self._voice[i].level = g
        self._voice[self._n + i].level = g

    def poll(self, player=None, stats=None):
        """The `on_chunk` hook. Signature takes the player's two arguments so
        it can be passed straight in, and ignores both."""
        t0 = time.monotonic_ns() if self.measure else 0
        adc = self._adc
        raw = self._raw
        db = self._deadband
        n = self._n
        i = self.next
        for _ in range(self.per_chunk):
            r = adc[i].value
            if r - raw[i] >= db or raw[i] - r >= db:
                raw[i] = r
                self._set(i, r)
                self.changes += 1
            i = i + 1 if i + 1 < n else 0
        self.next = i
        if not self.measure:
            return 0.0
        us = (time.monotonic_ns() - t0) / 1000.0
        # Mean and max both, because they answer different questions here: the
        # mean is what the hook costs the refill every chunk, and the max is
        # dominated by the automatic collect that timing it provokes (see
        # `measure`), so the max of a measured run is not the max of a real
        # one. Grade the mean; read the max as an upper bound with the
        # measurement's own overhead in it.
        self.hook_us_total += us
        self.hook_calls += 1
        if us > self.hook_us_max:
            self.hook_us_max = us
        return us

    @property
    def hook_us_mean(self):
        return self.hook_us_total / self.hook_calls if self.hook_calls else 0.0

    def meter(self):
        return "  ".join("F%d %s %.2f" % (i + 1, _bar(v), v)
                         for i, v in enumerate(self.levels))


def run(seconds=None, at=0.0, path=sp1_wavplayer.DEFAULT_SONG, stems=STEMS,
        output="headphones", volume=0.35, taper=TAPER, poll=FADER_POLL,
        high_speed=True, chunk_bytes=None, fade_ms=None, gc_every=GC_EVERY,
        mount=True, progress=5.0, measure=False, watch=None):
    """Play a song off the card with the faders on its stems.

    `seconds=None` plays the song out; `at` is seconds in; `path` is the
    directory of prepared WAVs (`tools/sp1_wav_prep.py` makes them). Everything
    is built here and released on the way out, including on Ctrl-C.

    `watch(player, stats, mix)` is called once a chunk, right after the faders
    are polled -- the seam a harness needs to see the mix from outside without
    this file growing a test mode. It runs inside the same chunk budget as
    everything else in the hook, so keep it cheap.
    """
    import sp1_audio

    audio = controls = player = None
    gc.collect()
    dev = sp1_wavplayer.mount_card(high_speed=high_speed) if mount else None
    try:
        if dev is not None:
            print("BUS|%d|%d" % (dev.frequency, 1 if dev.high_speed else 0))
        song = sp1_wavplayer.open_song(path)
        print("SONG|%s|%d|%d|%.2f|%d|%d"
              % (song.path, song.nstems, song.blocks, song.seconds,
                 1 if song.aligned else 0, 1 if song.ragged else 0))
        for i in range(song.nstems):
            print("STEM|%d|%s|%d|%d" % (i, song.paths[i], song.starts[i],
                                        song.sizes[i]))
        if not song.aligned:
            print("  (a stem's `data` does not start on a 512 B boundary -- "
                  "every read leaves f_read's fast path, at about half the "
                  "rate; re-prepare it with tools/sp1_wav_prep.py)")

        skip = int(at / BLOCK_SECONDS)
        if skip >= song.blocks:
            raise ValueError("%.1f s is past the end of a %.1f s song"
                             % (at, song.seconds))
        start = skip
        count = song.blocks - skip

        audio = sp1_audio.Audio(output=output, volume=volume)
        # Start the bus on a scrap of silence *before* the player takes the
        # heap. `I2SOut.play()` allocates a 3 KB DMA buffer of its own, and by
        # the time `Player.play()` gets around to calling it the player has
        # taken every large block there was -- measured on the album player,
        # and it is a MemoryError three lines into the song rather than at
        # construction. Claiming it now costs 256 bytes of silence and survives
        # the swap: `Audio.play()` stops the bus (freeing the buffer) and
        # restarts it on the mixer, which lands in the hole the same call just
        # made. The board is muted throughout, so nothing is audible either
        # way. It matters more here than in `sp1_wavplayer.listen()`, because
        # `Controls` and its ADCs are in the heap as well.
        silence = audiocore.RawSample(
            memoryview(bytearray(256)).cast('h'),
            channel_count=2, sample_rate=RATE)
        audio.play(silence, loop=True)
        # Before the player: `Controls` is a handful of small objects, and the
        # player wants the biggest contiguous blocks the heap still has (it
        # shops for a chunk *and a mixer* it can actually allocate). Building
        # it last is what lets it see the heap it will really run on.
        controls = sp1_controls.Controls(buttons=False, faders=True,
                                         battery=False, charger=False)
        player = sp1_wavplayer.Player(song, audio, stems=stems,
                                      chunk_bytes=chunk_bytes,
                                      fade_ms=fade_ms, gc_every=gc_every)
        mix = FaderMix(player, controls, taper=taper, poll=poll,
                       measure=measure)
        dead = player.dead_air_ms

        played = ",".join([str(x) for x in player.stems])
        print("PLAY|%s|%d|%d|%d|%.3f|%d|%d|%.3f|%d|%.2f"
              % (played, start, count, player.chunk_bytes,
                 player.chunk_seconds, gc.mem_free(), player.fade_frames,
                 player.fill_ratio_predicted, player.mixer_buffer, dead))
        if player.chunk_shrunk:
            print("  (the heap only had room for %d B chunks -- %.0f ms, so a "
                  "boundary %.1f times a second)"
                  % (player.chunk_bytes, player.chunk_seconds * 1e3,
                     1.0 / player.chunk_seconds))
        print("  %s -- stems %s on %d voices, %d B chunks (%.0f ms)"
              % (song.path, played, 2 * player.nstems, player.chunk_bytes,
                 player.chunk_seconds * 1e3))
        print("  faders: %s"
              % "  ".join("FADER%d -> stem %d" % (i + 1, st)
                          for i, st in enumerate(player.stems)))
        print("  poll %d fader(s) a chunk, %.0f Hz each, taper %s"
              % (mix.per_chunk,
                 mix.per_chunk / (player.nstems * player.chunk_seconds), taper))
        print("  mixer %d B, %d-frame block -> %.2f ms of silence a boundary "
              "(%.1f%% of the song)"
              % (player.mixer_buffer, player.mixer_buffer // 8, dead,
                 100.0 * dead / (dead + player.chunk_seconds * 1e3)))
        print("MIX|%s" % ",".join("%.3f" % v for v in mix.levels))
        print("  start %s" % mix.meter())

        state = [time.monotonic()]

        def tick(p, st):
            mix.poll()
            if watch is not None:
                watch(p, st, mix)
            if progress and time.monotonic() - state[0] >= progress:
                state[0] = time.monotonic()
                # One print, not two: a print is CDC work inside the chunk the
                # refill is spending two thirds of, and the meter is readable
                # enough as the tail of the tagged line.
                print("POS|%.1f|%d|%.2f|%s|%s"
                      % (st["blocks"] * BLOCK_SECONDS, st["underruns"],
                         st["fill_ratio"],
                         ",".join("%.3f" % v for v in mix.levels),
                         mix.meter()))

        audio.muted = False            # Audio comes up muted, like Codecs
        print("  playing -- move the faders. Ctrl-C to stop.")
        st = player.play(start, count, seconds=seconds, on_chunk=tick)

        print("STATS|%d|%d|%d|%.3f|%.1f|%.2f|%.2f|%d|%d|%.3f"
              % (st["chunks"], st["blocks"], st["underruns"],
                 st["fill_ratio"], st["fill_ms_max"], st["audio_seconds"],
                 st["seconds"], gc.mem_free(), st["slips"],
                 st["fill_ratio_mean"]))
        print("HOOK|%.1f|%d|%.4f|%d|%.1f|%.4f"
              % (mix.hook_us_max, mix.changes,
                 mix.hook_us_max / (player.chunk_seconds * 1e6),
                 1 if measure else 0, mix.hook_us_mean,
                 mix.hook_us_mean / (player.chunk_seconds * 1e6)))
        # Wall clock minus audio is the dead air, and it is the number the
        # player sized its mixer for -- printed against the prediction so a
        # bad shape is visible rather than merely audible.
        gap = (st["seconds"] - st["audio_seconds"]) / max(1, st["chunks"] - 1)
        print("DEAD|%.3f|%.3f" % (gap * 1e3, dead))
        print("  %.1f s played in %.1f s -- %d chunk(s), %d underrun(s), "
              "%d slip(s), worst fill %.0f%% of a chunk (%.0f%% mean)"
              % (st["audio_seconds"], st["seconds"], st["chunks"],
                 st["underruns"], st["slips"], st["fill_ratio"] * 100,
                 st["fill_ratio_mean"] * 100))
        print("  dead air %.2f ms a boundary (%.2f ms predicted)"
              % (gap * 1e3, dead))
        if measure:
            print("  fader hook: %.0f us a chunk (%.1f%%), worst %.0f us, "
                  "%d level change(s)"
                  % (mix.hook_us_mean,
                     100.0 * mix.hook_us_mean / (player.chunk_seconds * 1e6),
                     mix.hook_us_max, mix.changes))
        else:
            print("  %d fader level change(s) (hook not timed -- measure=True)"
                  % mix.changes)
        print("  final %s" % mix.meter())
        return st
    finally:
        # Mute over I2C before anything stops -- always, on the error path too.
        if audio is not None:
            audio.stop()
        if player is not None:
            # The player releases its own mixer (it built it), unlike the
            # album player this file used to have to clean up after.
            player.deinit()
        if audio is not None:
            audio.deinit()
        if controls is not None:
            controls.deinit()
        if mount:
            sp1_wavplayer.umount_card()
        gc.collect()


if __name__ == "__main__":
    # Only when this file *is* code.py. An `import code_fader_demo` at the
    # REPL leaves you the knobs instead of starting a 252 s song you then have
    # to interrupt to pass an argument.
    try:
        run()
    except KeyboardInterrupt:
        print("\nstopped.")
