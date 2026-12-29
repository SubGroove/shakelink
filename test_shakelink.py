# Copyright 2026 Chad Trabant (https://orcid.org/0000-0002-6184-3568)
# SPDX-License-Identifier: Apache-2.0
"""Tests for shakelink. Run with: python3 -m unittest -v"""
import json
import logging
import os
import queue
import random
import socket
import struct
import tempfile
import threading
import time
import unittest

import shakelink as sl

STATION = "AM_R1234"
T0 = 1700000000                 # 2023-11-14T22:13:20Z


def datagram(i, chan="EHZ", count=25, interval=0.25):
    samples = ", ".join(str(i * 100 + j) for j in range(count))
    return "{{'{}', {:.3f}, {}}}".format(
        chan, T0 + i * interval, samples).encode()


def records(n, chan="EHZ"):
    converter = sl.Converter(STATION, "00")
    out = []
    for i in range(n):
        out += converter.convert(datagram(i, chan))
    return out


def unsteim2(data, count):
    """Independent Steim2 decoder, which also checks the last sample."""
    layouts = {(1, None): (4, 8), (2, 1): (1, 30), (2, 2): (2, 15),
               (2, 3): (3, 10), (3, 0): (5, 6), (3, 1): (6, 5), (3, 2): (7, 4)}
    words, diffs = [], []
    for start in range(0, len(data), 64):
        frame = struct.unpack(">16I", data[start:start + 64])
        words += [(frame[0] >> (30 - 2 * j) & 3, frame[j])
                  for j in range(1, 16)]
    first, last = (w - 2**32 if w >> 31 else w for _, w in words[:2])
    for code, word in words[2:]:
        if code:
            n, bits = layouts[code, None if code == 1 else word >> 30]
            for k in reversed(range(n)):
                d = word >> (k * bits) & ((1 << bits) - 1)
                diffs.append(d - (1 << bits) if d >> (bits - 1) else d)
    assert len(diffs) == count
    out = [first]
    for d in diffs[1:]:
        out.append(out[-1] + d)
    assert out[-1] == last
    return out


class CodecTest(unittest.TestCase):
    def test_crc32c(self):
        self.assertEqual(sl.crc32c(b"123456789"), 0xE3069283)

    def test_steim2_round_trip(self):
        rng = random.Random(1)
        for _ in range(3000):
            top = 2 ** rng.randint(0, 28)
            x = [rng.randint(-top, top) for _ in range(rng.randint(1, 120))]
            self.assertEqual(unsteim2(sl.steim2(x), len(x)), x)

    def test_steim2_limits(self):
        for ok in ([2**31 - 1], [-2**31], [0, 2**29 - 1], [0, -2**29]):
            self.assertEqual(unsteim2(sl.steim2(ok), len(ok)), ok)
        for bad in ([2**31], [-2**31 - 1], [0, 2**29], [0, -2**29 - 1]):
            with self.assertRaises(ValueError):
                sl.steim2(bad)

    def test_record(self):
        data = sl.steim2([1, 2, 3])
        rec = sl.mseed3("FDSN:AM_R1234_00_E_H_Z", T0, 292000000, 100, 3, data)
        h = sl.HEADER.unpack_from(rec)
        self.assertEqual(h[:12], (b"MS", 3, 0, 292000000, 2023, 318, 22, 13,
                                  20, 11, 100.0, 3))
        self.assertEqual(h[13:], (1, 22, 0, len(data)))
        self.assertEqual(rec[40:], b"FDSN:AM_R1234_00_E_H_Z" + data)
        self.assertEqual(h[12], sl.crc32c(rec[:28] + bytes(4) + rec[32:]))
        sid, start, end = sl.describe(rec)
        self.assertEqual(sid, "00_E_H_Z")
        self.assertAlmostEqual(start, T0 + 0.292, 5)
        self.assertAlmostEqual(end, T0 + 0.322, 5)


class ConverterTest(unittest.TestCase):
    def rates(self, converter, packets):
        return [sl.HEADER.unpack_from(r)[10]
                for p in packets for r in converter.convert(p)]

    def test_rates(self):
        for rate, interval in ((100, 0.25), (50, 0.5)):
            c = sl.Converter(STATION, "00")
            for i in range(3):
                self.assertEqual(
                    c.convert(datagram(i, interval=interval)), [])
            # Held packets are released, none are lost.
            self.assertEqual(self.rates(c, [datagram(3, interval=interval)]),
                             [rate] * 4)

    def test_lost_packet(self):
        c = sl.Converter(STATION, "00")
        got = self.rates(c, [datagram(i) for i in range(30) if i != 10])
        self.assertEqual(got, [100] * 29)

    def test_malformed(self):
        c = sl.Converter(STATION, "00")
        for bad in (b"", b"hello", b"{'EHZ', 1.0}", b"{'EHZ', 1.0, x}",
                    b"{'EHZ', 1.0, 1.5}", b"{'ehz', 1.0, 1}",
                    b"{'EHZ', 1.0, 99999999999}"):
            with self.assertRaises(ValueError):
                c.convert(bad)


class GlobTest(unittest.TestCase):
    def test_match(self):
        for pattern, text, expected in (
                ("AM_R1234", "AM_R1234", True), ("AM_R123", "AM_R1234", False),
                ("AM_R12345", "AM_R1234", False), ("*", "", True),
                ("", "", True), ("", "A", False), ("?", "", False),
                ("AM_*", "AM_R1234", True), ("*4", "AM_R1234", True),
                ("*_?_H_*", "00_E_H_Z", True), ("*_E_N_*", "00_E_H_Z", False),
                ("*AB", "AAB", True), ("*A*B", "ABAC", False),
                ("A.C", "ABC", False), ("[A]", "A", False),
                ("AM_R1234?", "AM_R1234", False)):
            self.assertIs(sl.glob(pattern)(text), expected, (pattern, text))

    def test_prefix(self):
        for pattern, expected in (("", True), ("3", True), ("3D", True),
                                  ("?D", True), ("D", False), ("3DX", False)):
            self.assertIs(sl.glob(pattern, True)("3D"), expected, pattern)

    def test_many_stars_are_fast(self):
        start = time.monotonic()
        self.assertFalse(sl.glob("*" * 250 + "x")(STATION))
        self.assertFalse(sl.glob("*?" * 125 + "x")(STATION))
        self.assertLess(time.monotonic() - start, 1)


class StoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "test.db")

    def open(self, pages=1000):
        store = sl.Store(self.path, sl.WAL_BYTES + pages * 4096)
        self.addCleanup(store.db.close)
        return store

    def test_eviction(self):
        store = self.open(100)
        first = store.next_seq
        for _ in range(50):
            store.append([b"x" * 200] * 100)
        lo, nxt = store.range()
        self.assertGreater(lo, first)
        self.assertLessEqual(store._pragma("page_count"), 110)
        self.assertEqual([s for s, _ in store.read(lo, 10000)],
                         list(range(lo, nxt)))

    def test_lowered_limit(self):
        store = self.open()
        store.append([b"x" * 200] * 10000)
        nxt = store.next_seq
        store.close()
        store = self.open(100)
        self.assertLessEqual(store._pragma("page_count"), 100)
        self.assertEqual(store.range()[1], nxt)

    def test_clean_restart(self):
        store = self.open()
        store.append([b"a", b"b"])
        expected = store.range()
        store.close()
        self.assertEqual(self.open().range(), expected)

    def test_unclean_stop(self):
        store = self.open()
        store.append([b"a"] * (sl.SEQ_BLOCK + 5))
        nxt = store.next_seq
        store.db.close()                # without Store.close
        self.assertGreater(self.open().next_seq, nxt)


class ProtocolTest(unittest.TestCase):
    N = 40

    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.store = sl.Store(":memory:", 20 * 10**6)
        self.store.append(records(self.N))
        self.first, self.next = self.store.range()
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        self.address = listener.getsockname()
        self.server = sl.Server(self.store, STATION, "Test org", 10)
        # The thread and its socket last until the tests end.
        threading.Thread(target=self.server.serve, args=(listener,),
                         daemon=True).start()

    def connect(self):
        sock = socket.create_connection(self.address, timeout=10)
        self.addCleanup(sock.close)
        f = sock.makefile("rwb")
        self.addCleanup(f.close)
        return f

    def ask(self, f, *commands):
        """Send commands that have one-line replies; return the replies."""
        out = []
        for c in commands:
            f.write(c.encode() + b"\r\n")
            f.flush()
            out.append(f.readline().decode().strip())
        return out

    def packet(self, f):
        """Return (code, seq, station, payload), or None at END."""
        head = f.read(3)
        if head == b"END":
            return None
        head += f.read(14)
        sig, code, size, seq, n = struct.unpack("<2s2sIQB", head)
        self.assertEqual(sig, b"SE")
        return code, seq, f.read(n).decode(), f.read(size)

    def info(self, f, item):
        f.write(b"INFO " + item.encode() + b"\r\n")
        f.flush()
        code, _, _, payload = self.packet(f)
        return code, json.loads(payload.decode())

    def fetch(self, *commands):
        """Return the sequence numbers received for a handshake."""
        f = self.connect()
        replies = self.ask(f, "SLPROTO 4.0", *commands)
        self.assertEqual(set(replies), {"OK"})
        f.write(b"ENDFETCH\r\n")
        f.flush()
        seqs = []
        while True:
            p = self.packet(f)
            if p is None:
                return seqs
            self.assertEqual((p[0], p[2]), (b"3D", STATION))
            seqs.append(p[1])

    def test_handshake(self):
        f = self.connect()
        first, = self.ask(f, "HELLO")
        self.assertTrue(first.startswith("SeedLink v4.0 (shakelink/"))
        self.assertEqual(f.readline(), b"Test org\r\n")
        for command, reply in (
                ("STATION *", "ERROR UNEXPECTED"),
                ("SLPROTO 3.1", "ERROR UNSUPPORTED"), ("SLPROTO 4.0", "OK"),
                ("SLPROTO 4.0", "ERROR UNEXPECTED"),
                ("DATA", "ERROR UNEXPECTED"), ("BOGUS", "ERROR UNSUPPORTED"),
                ("AUTH USERPASS a b", "ERROR UNSUPPORTED"),
                ("USERAGENT test/1", "OK"), ("STATION", "ERROR ARGUMENTS"),
                ("STATION " + STATION, "OK"), ("SELECT", "ERROR ARGUMENTS"),
                ("SELECT *:other", "ERROR UNSUPPORTED"),
                ("DATA x", "ERROR ARGUMENTS")):
            self.assertTrue(self.ask(f, command)[0].startswith(reply), command)

    def test_info(self):
        f = self.connect()
        self.assertEqual(self.info(f, "ID")[0], b"JE")      # before SLPROTO
        self.ask(f, "SLPROTO 4.0")
        for item in ("ID", "FORMATS", "CAPABILITIES", "CONNECTIONS"):
            code, doc = self.info(f, item)
            self.assertEqual(code, b"JI")
            self.assertEqual(doc["organization"], "Test org")
        self.assertEqual(self.info(f, "BOGUS")[0], b"JE")
        station, = self.info(f, "STREAMS")[1]["station"]
        self.assertEqual((station["start_seq"], station["end_seq"]),
                         (self.first, self.next))
        self.assertEqual(station["stream"], [{
            "id": "00_E_H_Z", "format": "3", "subformat": "D",
            "origin": "native", "start_time": "2023-11-14T22:13:20.000Z",
            "end_time": "2023-11-14T22:13:30.000Z"}])
        self.assertEqual(self.info(f, "STATIONS XX_*")[1]["station"], [])

    def test_data(self):
        everything = list(range(self.first, self.next))
        sta = "STATION " + STATION
        self.assertEqual(self.fetch(sta, "DATA ALL"), everything)
        self.assertEqual(self.fetch(sta, "DATA 0"), everything)
        self.assertEqual(self.fetch(sta, "DATA %d" % (self.first + 30)),
                         everything[30:])
        self.assertEqual(self.fetch(sta, "DATA"), [])
        self.assertEqual(self.fetch("STATION XX_*", "DATA ALL"), [])

    def test_select(self):
        self.store.append(records(10, "ENZ"))
        ehz = list(range(self.first, self.next))
        enz = list(range(self.next, self.next + 10))
        for select, expected in (
                ("*", ehz + enz), ("*_E_H_?", ehz), ("*_N_*.3D", enz),
                ("!*_N_*", ehz), ("* !*_E_H_Z", enz), ("*.2D", []),
                ("*_H_Z:native", ehz)):
            self.assertEqual(self.fetch("STATION *", "SELECT " + select,
                                        "DATA ALL"), expected, select)

    def test_live(self):
        f = self.connect()
        self.ask(f, "SLPROTO 4.0", "STATION *", "DATA")
        f.write(b"END\r\n")
        f.flush()
        self.store.append(records(4))
        self.assertEqual([self.packet(f)[1] for _ in range(4)],
                         list(range(self.next, self.next + 4)))

    def test_control_characters(self):
        f = self.connect()
        self.assertEqual(self.ask(f, "\x1c\r\n \r\n\x1f\r\nSLPROTO 4.0"),
                         ["OK"])

    def test_long_line(self):
        f = self.connect()
        self.assertEqual(self.ask(f, "X" * 300),
                         ["ERROR LIMIT command line too long"])
        self.assertEqual(f.read(), b"")


class UDPReaderTest(unittest.TestCase):
    def test_bad_datagrams_are_logged_once(self):
        class Socket:
            packets = [b"junk"] * 500 + [datagram(i) for i in range(4)]

            def recv(self, size):
                if not self.packets:
                    raise EOFError
                return self.packets.pop(0)

        q = queue.Queue()
        with self.assertLogs("shakelink", "WARNING") as logs:
            with self.assertRaises(EOFError):
                sl.udp_reader(Socket(), q, None, sl.Converter(STATION, "00"))
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(q.qsize(), 4)


if __name__ == "__main__":
    unittest.main()
