"""SP-1 playback from ordinary WAV files on the eMMC's FAT volume.

Phase 7.3.d / `emmc_fat_plan.md` §6. 7.2.w.f's `sp1_player.py` streams TE's raw
sector album: one 8,192-byte read per 7.083 ms, four `decode_sector()` calls to
throw away the low byte of every 24-bit sample, 87% of the budget spent. This
plays the same music out of four ordinary 48 kHz/16-bit/stereo WAVs -- one per
stem, written by `tools/sp1_wav_prep.py` and put on the card by
`sp1_fileload.py` -- and the whole refill is **four `readinto()`s and nothing
else**. No decode, no read buffer, no album metadata sector.

    import sp1_wavplayer
    sp1_wavplayer.listen(seconds=30)                       # four stems
    sp1_wavplayer.listen(seconds=60, at=12.0, stems=(1,), volume=0.4)

`listen()` mounts the card read-only at 32 MHz, opens the song, brings the 7.1
audio path up and streams. `Player` is the same thing with the pieces handed
in, for a caller that already owns a mount and an `sp1_audio.Audio` -- which is
what the fader demo is.

Why this is cheaper, in one line
--------------------------------

A TE sector carries four stems of 340 frames as 24-bit samples: 8,192 bytes of
card for 5,440 bytes of PCM the board can actually play. The WAVs carry the 16
bits that survive `decode_sector()` and nothing else, so **real time is 768 KB/s
instead of 1,157 KB/s** and the decode disappears with the third byte. Measured
on Device A over the whole of *Real Existence*: the refill costs **0.645 of a
chunk against the sector player's 0.87**, with zero underruns and zero slips.

The unit is 512 bytes, and that is not arbitrary
------------------------------------------------

`f_read` (`lib/oofatfs/ff.c`) reads whole sectors straight into the caller's
buffer with one `disk_read(sect, cc)` -- but **only while `fp->fptr % 512 ==
0`**. One misaligned byte and every read for the rest of the file degrades to
cached single-sector reads plus a memcpy. So:

  * the WAV header is padded to exactly 512 bytes with a `JUNK` chunk
    (7.3.b), so `data` starts on a sector;
  * this player counts in **blocks of 512 PCM bytes = 128 frames = 2.667 ms**
    and every read it issues is a whole number of them.

`open_song()` checks the first of those and says so loudly, because a stem
prepared by anything else will still *play* -- it will just play at about half
the rate, which is an underrun and not an error message.

This is also why the class is not a subclass of `sp1_player.Player`. Every
piece of arithmetic in that file is per TE sector -- 340 frames, 1,360 PCM
bytes per stem -- and 1,360 is not a multiple of 512. Inheriting it would mean
inheriting the one property this phase exists to get rid of. The structure, the
names and the invariants below are deliberately identical; the unit is not.

What is inherited in spirit, and unchanged
------------------------------------------

Everything about how the audio reaches the codec, because none of it was the
problem (`sp1_player.py`'s docstring is the long version):

  * **Ping-ponged mixer voices.** Two banks of `nstems` voices; one bank plays
    a chunk while the other is refilled, and the handover happens the instant
    `voice.playing` goes False. The I2S bus never stops, so there is no restart
    click (7.1.e: stopping a live bus is +20.9 dB).
  * **The stems must start on the same mixer block or they drift.** A voice is
    picked up at the mixer's own production boundary, so a `play()` call that
    misses it puts that stem 42.7 ms behind for a whole chunk. `_samples()`
    builds every `RawSample` *before* the wait, `_start()` does nothing but
    call `play()`, and `play()` counts a `slips` stat when the bank that just
    ended still had a voice running. **`slips` must be 0.**
  * **The mixer sums in C** (`__QADD16`, so the sum saturates rather than
    wraps), which is why four stems cost Python nothing to mix and why
    `levels`/`solo` take effect mid-chunk with no reallocation.
  * **The chunk edges are ramped to zero.** The handover is not sample
    accurate, so a chunk lands next to a short silence; landing on zero makes
    that a dip rather than a click. The ramp is priced against the chunk
    (`FADE_BUDGET`), never set by ear -- it costs 183 us a *frame* per stem.
  * **Nothing allocates inside the refill.** `_alloc()` carves every view the
    loop touches, so `gc.collect()` can drop to one chunk in `gc_every`
    instead of costing 5.9 ms every chunk.

The mixer buffer is sized to the chunk, and that is not a detail
----------------------------------------------------------------

`audiomixer.Mixer` produces `buffer_size / 8` frames a block and pads the
last, part-full block of a chunk with silence *before* Python is told the voice
stopped. So the silence at a boundary is

    block - (chunk frames mod block)

and a chunk that tiles the block **exactly** loses a whole block rather than
nothing. This player's natural chunk is 8,192 bytes = 2,048 frames, which is
precisely the block of the 16384-byte buffer `sp1_player` inherited -- and the
first hardware run of this file duly played 30 s of audio in 60.2 s, half of it
silence, **with `underruns 0` and a 68% fill ratio throughout**. No refill
number can see this; only the wall clock can.

So `mixer_buffer=None` (the default) sizes the buffer to the chunk the heap
actually granted, leaving it `MIXER_PAD_FRAMES` short of a whole block, and the
mixer is rebuilt if `_plan()`'s shopping changed the chunk out from under the
first guess. `player.dead_air_ms` is what that predicts, and `listen()` prints
it on the PLAY line so a gappy run says why on its first line rather than
after a stopwatch.

What went away with the sector format
-------------------------------------

  * **The 32 KB read buffer.** `readinto()` lands PCM directly in the chunk
    buffer; there is no intermediate and no copy. That is ~32 KB of the
    tightest heap on the board back, and it is why this player can afford a
    42.7 ms chunk at four stems where `sp1_player` got 6 sectors = 42.5 ms
    only after `_plan()` went shopping.
  * **The read-buffer half of `_plan()`.** There is one knob left (the chunk),
    the cost model is monotonic in it, and the constructor still walks the
    shapes cheapest first and takes the first one the heap will allocate --
    the heap fragments, and a `MemoryError` should cost boundary ticks, not a
    traceback.
  * **`decode_sector()`**, and with it 894 us of every 7.083 ms.

Costs, and where the numbers come from
--------------------------------------

`READ_US_BASE` / `READ_US_PER_BYTE` are fitted to **this player, on the card,
at four stems, with the audio path live** (Device A, 2026-08-14): a read costs
1,023 us plus 0.6994 us a byte. Everything is in there -- FatFS, the audio
path's background work, Python's own overhead.

The interesting half is what they are *not*. 7.3.a measured one stream through
FatFS at 421 + 0.6157 (1.499 MB/s at 8 KiB), and 7.3.b modelled four separate
reads over the card's own cluster map at a fill of 0.546. Four **interleaved**
streams turn out to cost 2.4x that per-call base and 12% more per byte, which
is the question `emmc_fat_plan.md` §7 left open from 7.3.a onward -- one shared
`FF_FS_TINY` window, four files. At the shape the heap grants:

    4 x (1023 + 0.6994 x 9216)   = 29.9 ms
    + fade (3.0%) + gc/16 (0.8%) = 31.7 ms of a 48.0 ms chunk = 0.66 predicted
                                                                0.645 measured

The plan's 0.62 bar was set from the one-stream model and is missed by 0.025;
what the design actually buys is in the line above -- 0.645 against 0.87, with
the decode, the read buffer and 894 us a sector gone. `play()` reports both the
worst chunk and the mean, because the worst is one sample of hundreds and moves
+/-0.02 between runs.

Staging: copy this next to `sp1_audio.py` and `sp1_codecs.py` in
`CIRCUITPY/lib/`. It needs no album module -- there is no album any more.
"""

import gc
import time

import audiocore
import audiomixer

__version__ = "1.0.0"

RATE = 48000                                   # the only rate this board has
CHANNELS = 2
FRAME = 4                                      # bytes, 16-bit stereo

# The alignment unit, and this file's unit of position: 512 PCM bytes per stem.
# One block is 128 frames = 2.6667 ms, and every read is a whole number of
# them, which is what keeps `f_read` on its whole-sector fast path.
BLOCK = 512
BLOCK_FRAMES = BLOCK // FRAME                  # 128
BLOCK_SECONDS = BLOCK_FRAMES / float(RATE)     # 2.6667 ms

HEADER_BYTES = 512          # where `data`'s payload starts in a prepared stem

# The PCM budget, shared between `2 * nstems` chunk buffers: where the
# constructor starts asking, not what it gets. The heap is the real arbiter and
# it answers with a cliff -- measured on Device A 2026-08-14 with the audio
# path up and the card mounted, 158 KB free, 8 x 9,216 B allocates and
# 8 x 9,728 B does not -- so `_plan()` walks down from here and takes the first
# shape that lands. Asking high costs a few failed allocations at start-up and
# buys the biggest chunk the heap will actually grant, which is worth 0.04 of
# the fill ratio.
PCM_BUDGET = 98304
MAX_CHUNK_BYTES = 16384     # per stem; 16 KiB reads are the card's best rate
MIN_CHUNK_BYTES = 2048

# One `readinto()` of N bytes costs READ_US_BASE + READ_US_PER_BYTE * N, and
# four stems pay the base four times -- which is the whole reason a bigger
# chunk is worth having. **Both numbers are fitted to this player on Device A,
# 2026-08-14**, playing the real song at four stems with the audio path live
# (chunks of 4,096 / 8,192 / 9,216 B), so they already contain FatFS, the
# audio path's background work and Python's own overhead.
#
# They are also the phase's headline finding, because 7.3.a's *single* stream
# through FatFS fits 421 + 0.6157 (1.499 MB/s at 8 KiB): four interleaved
# streams cost **2.4x the per-call base** and 12% more per byte. That is what
# `emmc_fat_plan.md` §7 left open and what puts the measured fill at 0.645
# where the model built from one stream said 0.55.
READ_US_BASE = 1023.0
READ_US_PER_BYTE = 0.6994
AUDIO_LOAD = 1.0            # already in the constants above; kept as a knob

# What a frame of Python fade costs per stem (7.2.w.f, measured: 8,789 us for
# the 48 frames of a 1 ms ramp). It is a per-*chunk* cost paid `nstems` times,
# so it is priced as a share of the chunk rather than chosen in milliseconds.
FADE_US_PER_FRAME = 183.0
FADE_BUDGET = 0.025                            # of a chunk's playing time
GC_US = 5890.0                                 # one gc.collect() on this heap

# How far short of a whole mixer production block a chunk is left to land
# (`mixer_buffer=None`). 8 frames is 0.17 ms of padding a boundary; see
# "The mixer buffer is sized to the chunk" in the docstring for why an exact
# tiling is the worst case rather than the best.
MIXER_PAD_FRAMES = 8

DEFAULT_MOUNT = "/sd"
DEFAULT_SONG = "/sd/songs/real_existence"


class WavError(Exception):
    """A stem file this player cannot stream, and why."""


# ---------------------------------------------------------------------------
# the song: four prepared WAVs in a directory
# ---------------------------------------------------------------------------

def wav_info(f):
    """`(data_offset, data_bytes)` for an open 48 kHz/16-bit/stereo WAV.

    Walks the RIFF chunk list rather than assuming a 44-byte header, because
    the whole point of the prepared files is that theirs is 512 (7.3.b pads
    with a `JUNK` chunk so `data` starts on a sector boundary). Anything that
    is not the one format this board can play is a `WavError` naming what it
    found -- a 44.1 kHz stem would otherwise play 8.8% flat.
    """
    import struct

    f.seek(0)
    head = f.read(12)
    if len(head) < 12 or head[0:4] != b"RIFF" or head[8:12] != b"WAVE":
        raise WavError("not a RIFF/WAVE file")
    fmt = None
    pos = 12
    while True:
        f.seek(pos)
        h = f.read(8)
        if len(h) < 8:
            raise WavError("no data chunk")
        cid = bytes(h[0:4])
        size = struct.unpack("<I", h[4:8])[0]
        if cid == b"fmt ":
            fmt = f.read(min(size, 16))
        elif cid == b"data":
            if fmt is None:
                raise WavError("data chunk before fmt")
            tag, ch, rate, _bps, _align, bits = struct.unpack("<HHIIHH", fmt)
            if tag != 1 or bits != 16:
                raise WavError("not 16-bit PCM (format %d, %d bits)"
                               % (tag, bits))
            if ch != CHANNELS:
                raise WavError("%d channel(s), need %d" % (ch, CHANNELS))
            if rate != RATE:
                raise WavError("%d Hz, this board is %d Hz only" % (rate, RATE))
            return pos + 8, size
        pos += 8 + size + (size & 1)


class Song:
    """The four stem files of one song, opened and measured.

    `paths` are in stem order, so `paths[0]` is stem 0 -- note that
    `sp1_wav_prep.py` names them 1-based, i.e. `stem1.wav` is stem 0.
    `blocks` is the playable length in 512-byte PCM blocks, taken from the
    *shortest* stem so no stem ever reads past its own data.
    """

    def __init__(self, path, paths, starts, sizes):
        self.path = path
        self.paths = paths
        self.starts = starts
        self.sizes = sizes
        self.nstems = len(paths)
        self.aligned = all(s % BLOCK == 0 for s in starts)
        self.blocks = min(sizes) // BLOCK
        self.frames = self.blocks * BLOCK_FRAMES
        self.seconds = self.frames / float(RATE)
        self.ragged = len(set(sizes)) != 1

    def __repr__(self):
        return "<Song %s %d stems %.1f s%s>" % (
            self.path, self.nstems, self.seconds,
            "" if self.aligned else " UNALIGNED")


def open_song(path=DEFAULT_SONG, names=None):
    """Find and validate a song directory: `stem1.wav` ... `stem4.wav`.

    Opens each file only long enough to read its header. Raises `WavError`
    with the offending file named -- an unplayable stem should say which one
    and why, not fail later as an underrun.
    """
    import os

    if names is None:
        names = sorted([n for n in os.listdir(path)
                        if n.lower().endswith(".wav")])
    if not names:
        raise WavError("no .wav files in %s" % path)
    paths, starts, sizes = [], [], []
    for name in names:
        full = path + "/" + name
        f = open(full, "rb")
        try:
            off, size = wav_info(f)
        except WavError as err:
            raise WavError("%s: %s" % (name, err))
        finally:
            f.close()
        paths.append(full)
        starts.append(off)
        sizes.append(size)
    return Song(path, paths, starts, sizes)


# ---------------------------------------------------------------------------
# the player
# ---------------------------------------------------------------------------

class Player:
    """Stream a `Song`'s stems through an `sp1_audio.Audio`.

    `song` is an `open_song()` result on a mounted volume, `audio` an
    `sp1_audio.Audio` that is already constructed. The player owns the mixer,
    the chunk buffers and the open files; it does not own the mount or the
    audio path, and deinits neither.

    `stems` is which of the song's stems to play and in what voice order,
    `levels` one float per stem (settable at any time), `chunk_bytes` the PCM
    per stem per chunk -- a request, since the heap decides (see `_plan()`).
    """

    def __init__(self, song, audio, stems=None, stem=None, levels=None,
                 chunk_bytes=None, fade_ms=None, gc_every=16,
                 mixer_buffer=None):
        if stem is not None:
            stems = (stem,)
        if stems is None:
            stems = tuple(range(song.nstems))
        stems = tuple(stems)
        if not stems:
            raise ValueError("at least one stem")
        for s in stems:
            if not 0 <= s < song.nstems:
                raise ValueError("stem must be 0-%d" % (song.nstems - 1))
        self.song = song
        self.audio = audio
        self.stems = list(stems)
        self.nstems = len(stems)

        if chunk_bytes is None:
            chunk_bytes = min(MAX_CHUNK_BYTES, PCM_BUDGET // (2 * self.nstems))
        self.chunk_bytes = _round_blocks(chunk_bytes)
        self.fade_ms = fade_ms
        self.gc_every = max(1, gc_every)
        self.chunk_shrunk = False
        self._levels_want = levels
        self._files = None
        self._buf = self._bmv = self._mv = self._full = None

        # One mixer, played once, running for the whole song: the voices swap
        # underneath it, so the I2S bus never stops. It is built **twice**, and
        # deliberately: a 1 KB placeholder while the chunk is shopped for, so
        # the PCM buffers get first refusal on the heap, and the real one once
        # the chunk is known -- its size depends on the chunk (`dead_air()`),
        # and a 24 KB mixer sitting in the heap during the shopping costs a
        # whole rung of the ladder (measured: 7,680 B chunks with it there,
        # 10,752 without).
        self.mixer = None
        self.auto_mixer = mixer_buffer is None
        self._build_mixer(1024)

        # Shopping is for the *pair*, because they come out of the same heap:
        # 2 x nstems chunk buffers plus a mixer buffer of 2 chunks + 64 B, and
        # a shape that fits the first but not the second is not a shape that
        # works. It was measured being wrong: a 10,752 B chunk allocates, its
        # 21.5 KB mixer then does not, and the 1 KB fallback costs 8.1 ms of
        # silence at every boundary -- against 9,216 B, which fits both and
        # measured 0.64 to 10,752's 0.685. So a mixer that will not fit sends
        # the whole shape back.
        want = self.chunk_bytes
        self.shapes = self._plan()
        self.fill_us_predicted = 0.0
        last = len(self.shapes) - 1
        for i in range(len(self.shapes)):
            cb, cost = self.shapes[i]
            self.chunk_bytes = cb
            self.fill_us_predicted = cost
            gc.collect()
            try:
                self._alloc()
            except MemoryError:
                self._release()
                if i == last:
                    raise
                continue
            nbytes = self._mixer_bytes(cb) if self.auto_mixer else mixer_buffer
            if self._build_mixer(nbytes) or i == last:
                break
            # The mixer is back to 1 KB and the chunk is what is in the way.
            self._release()
            self._build_mixer(1024)
        self.chunk_shrunk = self.chunk_bytes != want
        self.chunk_blocks = self.chunk_bytes // BLOCK
        self.chunk_frames = self.chunk_bytes // FRAME
        self.chunk_seconds = self.chunk_frames / float(RATE)
        self.fade_frames = self._fade_frames(self.chunk_bytes)
        self.fill_ratio_predicted = (self.fill_us_predicted
                                     / (self.chunk_seconds * 1e6))

        self.levels = self._levels_want
        self.dead_air_ms = self.dead_air(self.chunk_bytes, self.mixer_buffer)

        self._open()
        self._started = False
        self.stats = {}

    # -- the mixer, sized to the chunk -------------------------------------

    def _mixer_bytes(self, chunk_bytes):
        """The buffer that leaves a chunk `MIXER_PAD_FRAMES` short of a whole
        production block. 4 bytes a frame, double buffered."""
        return 8 * (chunk_bytes // FRAME + MIXER_PAD_FRAMES)

    def dead_air(self, chunk_bytes, mixer_buffer):
        """Predicted silence per chunk boundary, in ms.

        The mixer produces `buffer_size / 8` frames a block and pads the last,
        part-full block of a chunk with silence *before* Python is told the
        voice stopped, so the boundary costs `block - (frames mod block)` --
        and a chunk that tiles the block exactly loses a **whole block**, not
        zero. Measured to within 0.2 ms across six (chunk, buffer) pairs while
        the fader demo was built, and it is the reason `mixer_buffer=None`
        sizes the buffer here instead of taking the API's 1024 or 7.2.w.f's
        16384: an 8 KiB chunk is 2,048 frames, which is *exactly* the stock
        16384 buffer's block, which cost a whole 42.7 ms of silence a boundary
        -- half the wall clock -- with `underruns 0` throughout.
        """
        block = mixer_buffer // 8
        frames = chunk_bytes // FRAME
        return (block - frames % block) * 1000.0 / RATE

    def _build_mixer(self, nbytes):
        """(Re)build the mixer at `nbytes`, releasing any old one. Returns
        False if the heap refused and it came up at 1024 instead.

        The old one is always released: the audio path holds the mixer while
        it plays and `deinit()` is the only thing that drops it, so a rebuild
        that does not release costs 16 KB a go -- a leak the fader demo found
        the hard way.
        """
        if self.mixer is not None:
            try:
                self.mixer.deinit()
            except Exception:
                pass
            self.mixer = None
            gc.collect()
        nvoices = 2 * self.nstems
        try:
            self.mixer = audiomixer.Mixer(voice_count=nvoices,
                                          buffer_size=nbytes,
                                          channel_count=CHANNELS,
                                          bits_per_sample=16,
                                          samples_signed=True,
                                          sample_rate=RATE)
            self.mixer_buffer = nbytes
            return True
        except MemoryError:
            self.mixer = audiomixer.Mixer(voice_count=nvoices,
                                          buffer_size=1024,
                                          channel_count=CHANNELS,
                                          bits_per_sample=16,
                                          samples_signed=True,
                                          sample_rate=RATE)
            self.mixer_buffer = 1024
            return nbytes == 1024

    # -- shopping for a shape the heap will take ---------------------------

    def _fade_frames(self, chunk_bytes):
        """The ramp is priced, not chosen (`FADE_US_PER_FRAME`): `fade_ms=None`
        spends `FADE_BUDGET` of the chunk on it. Even two frames turn the step
        at a chunk edge into a slope, which is the whole job."""
        frames = chunk_bytes // FRAME
        if self.fade_ms is None:
            f = max(2, int(FADE_BUDGET * frames / float(RATE) * 1e6
                           / (FADE_US_PER_FRAME * self.nstems)))
        else:
            f = int(self.fade_ms * RATE / 1000.0)
        if f * 2 >= frames:
            f = 0
        return f

    def fill_us(self, chunk_bytes):
        """Predicted cost of one chunk's refill, in microseconds, from the
        measured constants above. `fill_us(cb) / (chunk seconds)` is the fill
        ratio `play()` will report, and 1.0 is an underrun by definition."""
        read = (READ_US_BASE + READ_US_PER_BYTE * chunk_bytes) * AUDIO_LOAD
        fade = self._fade_frames(chunk_bytes) * FADE_US_PER_FRAME * self.nstems
        return read * self.nstems + fade + GC_US / self.gc_every

    def _plan(self):
        """Every chunk size worth trying, cheapest refill first.

        One knob, unlike `sp1_player._plan()`'s two: with no read buffer there
        is nothing to trade the chunk against, and the model is monotonic --
        a bigger chunk always amortises the per-call base and the fade better.
        So this is the requested size and a descending ladder behind it, and
        the constructor takes the first one the heap will actually allocate.
        """
        out = []
        cb = self.chunk_bytes
        while True:
            out.append((cb, self.fill_us(cb)))
            if cb <= MIN_CHUNK_BYTES:
                break
            # An eighth at a time, not a quarter. The heap's ceiling here is a
            # cliff, not a slope -- 9,216 B allocates and 9,728 does not -- and
            # `sp1_player`'s quartering ladder walks straight past the best
            # shape it could have had (asked for 10,240 it took 7,680, which
            # measured 0.68 against 9,216's 0.64). Each rung it adds costs one
            # failed allocation at start-up and nothing at all after that.
            cb = max(MIN_CHUNK_BYTES, _round_blocks(cb - max(BLOCK, cb // 8)))
        out.sort(key=lambda row: row[1] / row[0])
        return out

    # -- what plays --------------------------------------------------------

    @property
    def stem(self):
        """The stem, for a one-stem player. Settable mid-song; it takes effect
        on the next chunk filled (and re-seeks that stem's file)."""
        if self.nstems != 1:
            raise ValueError("this player has %d stems; use .stems"
                             % self.nstems)
        return self.stems[0]

    @stem.setter
    def stem(self, value):
        if self.nstems != 1:
            raise ValueError("this player has %d stems; use .stems"
                             % self.nstems)
        if not 0 <= value < self.song.nstems:
            raise ValueError("stem must be 0-%d" % (self.song.nstems - 1))
        self.stems[0] = value
        self._open()

    @property
    def levels(self):
        """Per-stem voice level, 0.0-1.0. Writing it retunes the mix on the
        mixer's next block -- mid-chunk, no reallocation, so this is how a
        fader moves. `None` means unity."""
        return tuple(self._levels)

    @levels.setter
    def levels(self, value):
        if value is None:
            value = 1.0
        if isinstance(value, (int, float)):
            value = [float(value)] * self.nstems
        value = [float(v) for v in value]
        if len(value) != self.nstems:
            raise ValueError("levels needs %d value(s)" % self.nstems)
        self._levels = value
        voice = self.mixer.voice
        for bank in range(2):
            for j in range(self.nstems):
                voice[bank * self.nstems + j].level = value[j]

    # -- the buffers and the files ----------------------------------------

    def _alloc(self):
        """Two banks of one PCM chunk per stem, and the views over them.

        `bytearray` + `memoryview.cast('h')`, never `array('h', ...)`: the
        array idiom holds two n-byte blocks at once, and on this heap a chunk
        has died of exactly that. Both views are kept -- `readinto()` wants
        bytes, the fade wants signed 16-bit items -- and both are carved here
        so the refill allocates nothing at all.
        """
        n = self.chunk_bytes
        self._buf, self._bmv, self._mv, self._full = [], [], [], []
        for _ in range(2):
            bufs = [bytearray(n) for _ in range(self.nstems)]
            bmv = [memoryview(b) for b in bufs]
            mv = [memoryview(b).cast("h") for b in bufs]
            self._buf.append(bufs)
            self._bmv.append(bmv)
            self._mv.append(mv)
            self._full.append([audiocore.RawSample(m, channel_count=CHANNELS,
                                                   sample_rate=RATE)
                               for m in mv])

    def _release(self):
        self._full = None
        self._mv = None
        self._bmv = None
        self._buf = None
        gc.collect()

    def _open(self):
        """One open file per playing stem, positioned at nothing in
        particular -- `_fill()` seeks when its own idea of the position and
        the file's disagree, which is once per `play()` and after a stem
        switch. Re-openable, because `.stem` can change mid-song."""
        self._close()
        song = self.song
        self._files = [open(song.paths[s], "rb") for s in self.stems]
        self._fpos = [-1] * self.nstems

    def _close(self):
        if self._files:
            for f in self._files:
                try:
                    f.close()
                except Exception:
                    pass
        self._files = None

    # -- the two halves of a chunk ----------------------------------------

    def _fill(self, idx, block, count):
        """Read `count` blocks from `block` for every stem into bank `idx`.

        The whole refill: `nstems` seeks-that-usually-do-nothing and `nstems`
        `readinto()`s straight into the buffers a `RawSample` already points
        at. Nothing is decoded, nothing is copied, and nothing is allocated
        unless the chunk is short (the last one of a song, once).

        A read that comes up short is the end of a stem: the tail is zeroed
        rather than left holding the previous chunk, which would otherwise be
        an audible stutter on the last chunk of a ragged song.
        """
        n = count * BLOCK
        bufs = self._bmv[idx]
        files = self._files
        pos = self._fpos
        starts = self.song.starts
        stems = self.stems
        full = n == self.chunk_bytes
        for j in range(self.nstems):
            f = files[j]
            want = starts[stems[j]] + block * BLOCK
            if pos[j] != want:
                f.seek(want)
            got = f.readinto(bufs[j] if full else bufs[j][:n])
            pos[j] = want + got
            if got < n:
                self._buf[idx][j][got:n] = b"\x00" * (n - got)
        self._fade(idx, count)

    def _fade(self, idx, count):
        """Ramp the first and last `fade_frames` of every stem's chunk to zero.

        The handover is not sample-accurate, so every chunk starts and ends
        next to a short silence; landing on zero turns the click that would be
        into a dip. Fading each stem is the same as fading their sum, and the
        mixer sums after."""
        f = self.fade_frames
        if not f:
            return
        last = count * BLOCK_FRAMES - 1
        for buf in self._mv[idx]:
            for i in range(f):
                g = i + 1
                j = 2 * i
                buf[j] = buf[j] * g // f
                buf[j + 1] = buf[j + 1] * g // f
                k = 2 * (last - i)
                buf[k] = buf[k] * g // f
                buf[k + 1] = buf[k + 1] * g // f

    def _samples(self, idx, count):
        """One `RawSample` per stem for bank `idx`. Built *before* the
        handover waits, never during it: an allocation between two voices'
        `play()` calls is how a stem ends up a mixer block behind."""
        if count * BLOCK == self.chunk_bytes:
            return self._full[idx]
        n = count * BLOCK_FRAMES * CHANNELS          # int16 items
        return [audiocore.RawSample(mv[:n], channel_count=CHANNELS,
                                    sample_rate=RATE)
                for mv in self._mv[idx]]

    def _start(self, idx, samples):
        """Hand bank `idx`'s chunk to its voices, back to back. The tightest
        loop in the file, and on purpose: every `play()` has to land inside
        the same mixer production block as the others."""
        voice = self.mixer.voice
        j = idx * self.nstems
        for s in samples:
            voice[j].play(s)
            j += 1

    # -- playing -----------------------------------------------------------

    def play(self, start_block=0, blocks=None, seconds=None, on_chunk=None):
        """Stream `blocks` 512-byte blocks from `start_block`, or `seconds`.

        Blocks until the audio has played out (or Ctrl-C). Returns `stats`:
        chunks, blocks, underruns, slips, the worst fill/chunk ratio and the
        wall clock. **Two of those are the bar, and both must be zero.**
        `underruns` is a chunk whose refill took longer than the chunk before
        it lasted -- an audible gap, not a boundary tick. `slips` is a
        handover where the stems did not all start on the same mixer block,
        which no fill ratio can show and a listener hears as one instrument
        stumbling.
        """
        if blocks is None:
            blocks = self.song.blocks - start_block
        if seconds is not None:
            want = int(seconds / BLOCK_SECONDS) + 1
            if want < blocks:
                blocks = want
        if blocks <= 0:
            raise ValueError("nothing to play")

        voice = self.mixer.voice
        ns = self.nstems
        if not self._started:
            # Audio.play() mutes across the swap and leaves the mute where it
            # found it, so the caller's `muted` state survives this.
            self.audio.play(self.mixer)
            self._started = True

        st = {"chunks": 0, "blocks": 0, "underruns": 0, "fill_ratio": 0.0,
              "fill_ms_max": 0.0, "seconds": 0.0, "slips": 0,
              "fill_ms_sum": 0.0, "fill_ratio_mean": 0.0,
              "stems": tuple(self.stems)}
        if ns == 1:
            st["stem"] = self.stems[0]
        self.stats = st

        pos = start_block
        left = blocks
        idx = 0
        n = min(self.chunk_blocks, left)
        self._fill(idx, pos, n)
        pos += n
        left -= n
        self._start(idx, self._samples(idx, n))
        t_start = time.monotonic()
        st["chunks"] = 1
        st["blocks"] = n

        try:
            while left:
                nxt = 1 - idx
                m = min(self.chunk_blocks, left)
                t0 = time.monotonic_ns()
                self._fill(nxt, pos, m)
                fill_ms = (time.monotonic_ns() - t0) / 1e6
                # The chunk that was playing while we filled is `n` blocks
                # long; taking longer than that to fill is an underrun by
                # definition, and the gap is fill_ms - n * 2.667 ms.
                ratio = fill_ms / (n * BLOCK_SECONDS * 1e3)
                if ratio > st["fill_ratio"]:
                    st["fill_ratio"] = ratio
                if fill_ms > st["fill_ms_max"]:
                    st["fill_ms_max"] = fill_ms
                # The worst chunk is what the bar is about, but it is one
                # sample of hundreds and it moves +/-0.02 between runs; the
                # mean is what the design costs, so both are reported.
                st["fill_ms_sum"] += fill_ms
                if ratio >= 1.0:
                    st["underruns"] += 1

                # Everything that can allocate happens on this side of the
                # wait; past it there is nothing but `play()` calls, so the
                # stems cannot land on different mixer blocks.
                nextsamples = self._samples(nxt, m)
                while voice[idx * ns].playing:
                    pass
                self._start(nxt, nextsamples)

                # Did the bank that just ended end *together*? Slot 0 is done
                # -- it is what the wait waited on -- so any other slot still
                # playing started a mixer block later, which is the alignment
                # failure the docstring warns about. Counting it here is free
                # (a few property reads, after the handover) and it is the
                # only way this design can tell "the stems are together" from
                # "nobody complained".
                j = idx * ns + 1
                end = idx * ns + ns
                while j < end:
                    if voice[j].playing:
                        st["slips"] += 1
                        break
                    j += 1

                # Collect here, with a whole chunk of slack ahead, rather than
                # letting the automatic one fire inside a refill -- or, far
                # worse, between two stems' `play()` calls. Not every chunk:
                # a collect costs 5.9 ms on this heap, and since `_fill()`
                # allocates nothing the only garbage a chunk makes is this
                # loop's own timing floats.
                if st["chunks"] % self.gc_every == 0:
                    gc.collect()

                pos += m
                left -= m
                idx = nxt
                n = m
                st["chunks"] += 1
                st["blocks"] += m
                if on_chunk is not None:
                    on_chunk(self, st)
            while voice[idx * ns].playing:
                pass
        except KeyboardInterrupt:
            self.stop()
            st["interrupted"] = True

        if st["chunks"] > 1:
            st["fill_ratio_mean"] = (st["fill_ms_sum"] / (st["chunks"] - 1)
                                     / (self.chunk_seconds * 1e3))
        st["seconds"] = time.monotonic() - t_start
        st["audio_seconds"] = st["blocks"] * BLOCK_SECONDS
        st["frames"] = st["blocks"] * BLOCK_FRAMES
        return st

    def solo(self, stem=None):
        """Hear one stem, or (with no argument) all of them again. A level
        change, so it lands on the mixer's next block rather than the next
        chunk."""
        if stem is None:
            self.levels = 1.0
        else:
            self.levels = [1.0 if s == stem else 0.0 for s in self.stems]

    def stop(self):
        for v in self.mixer.voice:
            v.stop()

    def deinit(self):
        """Drop the buffers, close the files and release the mixer. The mount
        and the `Audio` are the caller's.

        **Stop the audio path first** (`audio.stop()`): it holds the mixer
        while it plays, and a player rebuilt without releasing it leaks the
        whole mixer buffer -- 16 KB a go, which this heap notices."""
        self.stop()
        self._close()
        self._release()
        if self.mixer is not None:
            try:
                self.mixer.deinit()
            except Exception:
                pass
            self.mixer = None


def _round_blocks(n):
    """Down to a whole number of 512-byte blocks, never below one."""
    n = int(n) // BLOCK * BLOCK
    return max(BLOCK, n)


# ---------------------------------------------------------------------------
# the mount, and the demo in one call. Prints tagged lines a host harness can
# grade (`tools/sp1_wavplayer_check.py`) and a human can read.
# ---------------------------------------------------------------------------

_MOUNTED = None


def card_is_automounted(path=DEFAULT_MOUNT):
    """True when the supervisor already has the card mounted at `path` (7.3.f).

    The test is the one `usb_msc_flash.c`'s `get_vfs()` makes: a path that
    resolves to a *different* filesystem object than `/` has something mounted
    on it. A plain `os.listdir(path)` cannot tell the automount apart from an
    empty `/sd` directory sitting on CIRCUITPY, and that directory really
    does exist on this board -- 7.3.a had to create it so `storage.mount()`
    would work.
    """
    import storage

    try:
        return storage.getmount(path) is not storage.getmount("/")
    except Exception:
        return False


def mount_card(path=DEFAULT_MOUNT, high_speed=True):
    """Mount the eMMC read-only at `path` and return the `sp1emmc.EMMC`.

    Read-only, and that is now a choice rather than a constraint. It used to
    be forced: W3 refused `write_enabled=True` together with
    `high_speed=True`, and playback wants the 32 MHz. 7.2.w.g lifted that, so
    the pairing is available -- and a player still has no business holding a
    writable card, so this stays read-only and the rule is simply better
    founded than it was. Read-only at the *FatFS* layer too (`readonly=True`),
    because a write that gets as far as the block layer comes back EIO rather
    than EROFS (7.3.a).

    Returns `None` when the supervisor already owns the card (7.3.f): there is
    nothing to construct, nothing to release, and `/sd` is already there to
    be read. Every caller of this function has always had to cope with a `None`
    device -- it is what `mount=False` gives them -- so this needed no other
    changes; the only thing that goes missing is the `BUS|` line, because the
    bus belongs to the supervisor and not to any Python object.
    """
    global _MOUNTED
    import storage
    import sp1emmc

    if _MOUNTED is not None:
        return _MOUNTED
    if card_is_automounted(path):
        return None
    # A previous run interrupted between mount and deinit leaves the mount
    # point occupied; REPL globals survive a soft reload.
    try:
        storage.umount(path)
    except Exception:
        pass
    emmc = sp1emmc.EMMC(high_speed=high_speed)
    try:
        vfs = storage.VfsFat(emmc)
        storage.mount(vfs, path, readonly=True)
    except Exception:
        emmc.deinit()
        raise
    _MOUNTED = emmc
    return emmc


def umount_card(path=DEFAULT_MOUNT):
    """Unmount and deinit, so the next constructor can have the card.

    A no-op against the supervisor's mount (7.3.f). Unmounting that one would
    splice a static `mp_vfs_mount_t` out of the VFS table, and what the user
    would see is the second USB drive vanishing until the next hard reset --
    for a demo that merely finished playing.
    """
    global _MOUNTED
    import storage

    if _MOUNTED is None and card_is_automounted(path):
        return
    try:
        storage.umount(path)
    except Exception:
        pass
    if _MOUNTED is not None:
        try:
            _MOUNTED.deinit()
        except Exception:
            pass
    _MOUNTED = None


def info(path=DEFAULT_SONG, mount=True, high_speed=True):
    """Print what is on the card: the song, its stems, their alignment."""
    dev = mount_card(high_speed=high_speed) if mount else None
    try:
        if dev is not None:
            print("BUS|%d|%d" % (dev.frequency, 1 if dev.high_speed else 0))
        song = open_song(path)
        print("SONG|%s|%d|%d|%.2f|%d|%d"
              % (song.path, song.nstems, song.blocks, song.seconds,
                 1 if song.aligned else 0, 1 if song.ragged else 0))
        for i in range(song.nstems):
            print("STEM|%d|%s|%d|%d" % (i, song.paths[i], song.starts[i],
                                        song.sizes[i]))
        if not song.aligned:
            print("  (a stem's `data` does not start on a 512 B boundary -- "
                  "every read will leave f_read's fast path; re-prepare it "
                  "with tools/sp1_wav_prep.py)")
        return song
    finally:
        if mount:
            umount_card()


def listen(seconds=30, at=0.0, path=DEFAULT_SONG, stems=None, stem=None,
           levels=None, output="headphones", volume=0.35, minus6=False,
           chunk_bytes=None, fade_ms=None, gc_every=16, high_speed=True,
           mount=True, audio=None, progress=5.0):
    """Play `seconds` of the song at `path`. The demo 7.3.d asks for.

    `at` is seconds in, `stems` which of them to hear (all, summed by the
    mixer, by default), `seconds=None` plays the song out. Anything not passed
    in is constructed here and cleaned up on the way out, Ctrl-C included.
    """
    own_audio = audio is None
    player = None
    gc.collect()
    dev = mount_card(high_speed=high_speed) if mount else None
    try:
        if dev is not None:
            print("BUS|%d|%d" % (dev.frequency, 1 if dev.high_speed else 0))
        song = open_song(path)
        print("SONG|%s|%d|%d|%.2f|%d|%d"
              % (song.path, song.nstems, song.blocks, song.seconds,
                 1 if song.aligned else 0, 1 if song.ragged else 0))
        if not song.aligned:
            print("  (unaligned stem data -- expect about half the read rate)")

        skip = int(at / BLOCK_SECONDS)
        if skip >= song.blocks:
            raise ValueError("%.1f s is past the end of a %.1f s song"
                             % (at, song.seconds))
        start = skip
        count = song.blocks - skip

        if own_audio:
            import sp1_audio
            audio = sp1_audio.Audio(output=output, volume=volume,
                                    minus6=minus6)
        player = Player(song, audio, stems=stems, stem=stem, levels=levels,
                        chunk_bytes=chunk_bytes, fade_ms=fade_ms,
                        gc_every=gc_every)
        played = ",".join([str(s) for s in player.stems])
        print("PLAY|%s|%d|%d|%d|%.3f|%d|%d|%.3f|%d|%.2f"
              % (played, start, count, player.chunk_bytes,
                 player.chunk_seconds, gc.mem_free(), player.fade_frames,
                 player.fill_ratio_predicted, player.mixer_buffer,
                 player.dead_air_ms))
        if player.chunk_shrunk:
            print("  (the heap only had room for %d B chunks -- %.0f ms, so a "
                  "boundary %.1f times a second)"
                  % (player.chunk_bytes, player.chunk_seconds * 1e3,
                     1.0 / player.chunk_seconds))

        state = [time.monotonic()]

        def tick(p, st):
            if progress and time.monotonic() - state[0] >= progress:
                state[0] = time.monotonic()
                print("POS|%.1f|%d|%.2f" % (st["blocks"] * BLOCK_SECONDS,
                                            st["underruns"], st["fill_ratio"]))

        audio.muted = False                    # Audio comes up muted, like Codecs
        st = player.play(start, count, seconds=seconds,
                         on_chunk=tick if progress else None)
        print("STATS|%d|%d|%d|%.3f|%.1f|%.2f|%.2f|%d|%d|%.3f"
              % (st["chunks"], st["blocks"], st["underruns"],
                 st["fill_ratio"], st["fill_ms_max"], st["audio_seconds"],
                 st["seconds"], gc.mem_free(), st["slips"],
                 st["fill_ratio_mean"]))
        print("  %s -- stem%s %s, %.1f s played in %.1f s, %d chunk(s) of "
              "%.0f ms, %d underrun(s), %d slip(s), worst fill %.0f%% of a chunk"
              % (song.path, "" if player.nstems == 1 else "s", played,
                 st["audio_seconds"], st["seconds"], st["chunks"],
                 player.chunk_seconds * 1e3, st["underruns"], st["slips"],
                 st["fill_ratio"] * 100))
        return st
    finally:
        # Mute over I2C before anything stops -- always, on the error path too.
        if audio is not None:
            audio.stop()
        if player is not None:
            player.deinit()
        if own_audio and audio is not None:
            audio.deinit()
        if mount:
            umount_card()
        gc.collect()
