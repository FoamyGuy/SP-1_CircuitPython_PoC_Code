#!/usr/bin/env python3
"""SP-1 serial protocol, ported from solderless.engineering's WebSerial client.

Framing:  COBS( [0x51, seq, cmd, len, *payload, crc8] )  terminated by 0x00
Baud:     115200

Self-contained: pure stdlib apart from pyserial, which is imported lazily inside
SP1.__init__ so the framing helpers and the self-test below run anywhere.

The CRC8 table is lifted verbatim from the JS -- it is not a standard
polynomial preset, so it is reproduced rather than computed.
"""
import time

# ---------------------------------------------------------------- constants

MAGIC = 0x51
BAUD = 115200

FW_PAGE_SIZE = 4096
FW_CHUNK_SIZE = 240
FLASH_START = 0x20000
FLASH_END = 0xFF000
FIRST_PAGE = 0x20
LAST_PAGE = 0xFE

# Read-only / harmless commands.
CMD_SAFE = {
    "ECHO": 0x01,
    "GET_WRITE_COUNTER": 0x43,
    "GET_DEV_STATE": 0x52,
    "GET_DEV_ID": 0x54,
    "GET_ALBUM_TITLE": 0x58,
    "GET_BUTTONS": 0x5C,
    "GET_BATT_LEVEL": 0x60,
    "PING": 0x62,
    "GET_FADERS": 0x64,
    "VERIFY_DATA": 0x66,
    "GET_LADDERS": 0x74,
    "GET_CHARGE_STATE": 0x7A,
}

# State-changing. Kept separate so nothing here is ever sent by accident.
CMD_MUTATING = {
    "SET_LEDS": 0x5A,
    "SET_DEV_STATE": 0x70,
    "EXIT_BOOTLOADER": 0x50,
    "RESET": 0x51,
    "FREQ_SWEEP": 0x56,
}

# Destructive. Present for documentation only -- never sent by this module.
CMD_DESTRUCTIVE = {
    "CLEAR_FOR_WRITE": 0x37,
    "WRITE_ALBUM": 0x39,
    "FW_WRITE_CHUNK": 0x45,
    "FORMAT": 0x46,
    "FW_COMMIT": 0x48,
}

CRC8_TABLE = bytes([
    0xea,0xd4,0x96,0xa8,0x12,0x2c,0x6e,0x50,0x7f,0x41,0x03,0x3d,0x87,0xb9,0xfb,0xc5,
    0xa5,0x9b,0xd9,0xe7,0x5d,0x63,0x21,0x1f,0x30,0x0e,0x4c,0x72,0xc8,0xf6,0xb4,0x8a,
    0x74,0x4a,0x08,0x36,0x8c,0xb2,0xf0,0xce,0xe1,0xdf,0x9d,0xa3,0x19,0x27,0x65,0x5b,
    0x3b,0x05,0x47,0x79,0xc3,0xfd,0xbf,0x81,0xae,0x90,0xd2,0xec,0x56,0x68,0x2a,0x14,
    0xb3,0x8d,0xcf,0xf1,0x4b,0x75,0x37,0x09,0x26,0x18,0x5a,0x64,0xde,0xe0,0xa2,0x9c,
    0xfc,0xc2,0x80,0xbe,0x04,0x3a,0x78,0x46,0x69,0x57,0x15,0x2b,0x91,0xaf,0xed,0xd3,
    0x2d,0x13,0x51,0x6f,0xd5,0xeb,0xa9,0x97,0xb8,0x86,0xc4,0xfa,0x40,0x7e,0x3c,0x02,
    0x62,0x5c,0x1e,0x20,0x9a,0xa4,0xe6,0xd8,0xf7,0xc9,0x8b,0xb5,0x0f,0x31,0x73,0x4d,
    0x58,0x66,0x24,0x1a,0xa0,0x9e,0xdc,0xe2,0xcd,0xf3,0xb1,0x8f,0x35,0x0b,0x49,0x77,
    0x17,0x29,0x6b,0x55,0xef,0xd1,0x93,0xad,0x82,0xbc,0xfe,0xc0,0x7a,0x44,0x06,0x38,
    0xc6,0xf8,0xba,0x84,0x3e,0x00,0x42,0x7c,0x53,0x6d,0x2f,0x11,0xab,0x95,0xd7,0xe9,
    0x89,0xb7,0xf5,0xcb,0x71,0x4f,0x0d,0x33,0x1c,0x22,0x60,0x5e,0xe4,0xda,0x98,0xa6,
    0x01,0x3f,0x7d,0x43,0xf9,0xc7,0x85,0xbb,0x94,0xaa,0xe8,0xd6,0x6c,0x52,0x10,0x2e,
    0x4e,0x70,0x32,0x0c,0xb6,0x88,0xca,0xf4,0xdb,0xe5,0xa7,0x99,0x23,0x1d,0x5f,0x61,
    0x9f,0xa1,0xe3,0xdd,0x67,0x59,0x1b,0x25,0x0a,0x34,0x76,0x48,0xf2,0xcc,0x8e,0xb0,
    0xd0,0xee,0xac,0x92,0x28,0x16,0x54,0x6a,0x45,0x7b,0x39,0x07,0xbd,0x83,0xc1,0xff,
])


def crc8(data):
    crc = 0
    for b in data:
        crc = CRC8_TABLE[crc ^ b]
    return crc


def cobs_encode(data):
    """Faithful port of the site's encoder.

    Note it has no 254-byte block handling: a run of >254 non-zero bytes would
    overflow the code byte. That never happens in practice because the largest
    body is 4 + 240 + 1 = 245, but assert it rather than emit a silent
    corruption.
    """
    out = bytearray()
    idx = 0
    while idx <= len(data):
        end = idx
        while end < len(data) and data[end] != 0:
            end += 1
        code = end - idx + 1
        assert code <= 0xFF, f"COBS run too long ({code}); framing would corrupt"
        out.append(code)
        out.extend(data[idx:end])
        if end < len(data):
            idx = end + 1
        else:
            break
    out.append(0x00)
    return bytes(out)


def cobs_decode(raw):
    data = raw[:-1] if raw and raw[-1] == 0 else raw
    out = bytearray()
    idx = 0
    while idx < len(data):
        code = data[idx]
        idx += 1
        if code == 0:
            break
        for _ in range(code - 1):
            if idx < len(data):
                out.append(data[idx])
                idx += 1
        if code < 0xFF and idx < len(data):
            out.append(0)
    return bytes(out)


def build_packet(cmd, payload=b"", seq=1):
    body = bytes([MAGIC, seq & 0xFF, cmd, len(payload)]) + bytes(payload)
    return cobs_encode(body + bytes([crc8(body)]))


def parse_response(raw):
    if not raw or len(raw) < 3:
        return None
    d = cobs_decode(raw)
    if len(d) < 5:
        return None
    seq, cmd, plen = d[1], d[2], d[3]
    if len(d) < 5 + plen:
        return None
    payload = d[4:4 + plen]
    return {
        "cmd": cmd,
        "seq": seq,
        "payload": payload,
        "crc_ok": d[4 + plen] == crc8(d[:4 + plen]),
        "raw": d,
    }


# ------------------------------------------------------------------- client

class SP1:
    def __init__(self, port_path, timeout=0.2):
        import serial
        self.s = serial.Serial(port_path, BAUD, timeout=timeout,
                               dsrdtr=False, rtscts=False, write_timeout=2)
        self.seq = 1

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass

    def _read_until_zero(self, timeout_ms=3000):
        """Accumulate until the 0x00 COBS delimiter."""
        buf = bytearray()
        deadline = time.time() + timeout_ms / 1000.0
        while time.time() < deadline:
            chunk = self.s.read(256)
            if chunk:
                buf.extend(chunk)
                z = buf.find(0x00)
                if z >= 0:
                    return bytes(buf[:z + 1])
        return bytes(buf) if buf else None

    def send(self, cmd, payload=b"", timeout_ms=3000, expect_reply=True):
        self.s.reset_input_buffer()
        pkt = build_packet(cmd, payload, self.seq)
        self.seq = (self.seq + 1) & 0xFF
        self.s.write(pkt)
        self.s.flush()
        if not expect_reply:
            return None
        raw = self._read_until_zero(timeout_ms)
        return parse_response(raw) if raw else None


# -------------------------------------------------------------- self-test

if __name__ == "__main__":
    # Round-trip the framing against itself, and show a couple of real frames.
    for cmd, pl in ((0x52, b""), (0x62, b""), (0x45, bytes(range(240)))):
        pkt = build_packet(cmd, pl, seq=1)
        body = bytes([MAGIC, 1, cmd, len(pl)]) + pl
        assert cobs_decode(pkt) == body + bytes([crc8(body)]), "round-trip failed"
        assert pkt[-1] == 0 and 0 not in pkt[:-1], "delimiter invariant violated"
        print(f"cmd 0x{cmd:02x} payload={len(pl):3d} -> {len(pkt):3d} bytes  "
              f"{pkt[:16].hex(' ')}{' ...' if len(pkt) > 16 else ''}")
    print("framing self-test OK")
