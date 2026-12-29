#!/usr/bin/env python3
# Copyright 2026 Chad Trabant (https://orcid.org/0000-0002-6184-3568)
# SPDX-License-Identifier: Apache-2.0
"""shakelink - minimal SeedLink v4 server for Raspberry Shake datacast.

Runs on the Shake. Standard library only, Python 3.5+.

Each datacast UDP packet is converted to one miniSEED 3 record with Steim2
compression, stored in a size-limited SQLite FIFO, and served to SeedLink v4
clients as format 3, subformat D. Clients resume by sequence number.

The network, station and location codes are options, the channel comes from the
datacast. With --station R1234, channel EHZ becomes FDSN:AM_R1234_00_E_H_Z,
which is station ID AM_R1234 and stream ID 00_E_H_Z in SeedLink.

Datacast has no sample rate, so it is measured from the packet times. The first
few packets are held until the rate is known, see Converter.

Sequence numbers start at the current time in milliseconds when the database is
created, then increase by one per packet. They skip ahead after an unclean stop.

Datacast is dropped while the clock is not synchronized to a remote NTP source,
see NTPMonitor. Use --no-ntp-check to keep it regardless.

Implements all mandatory v4 commands. Not implemented: TIME, AUTH, SELECT
filters other than "native" and "3", TLS, WebSocket, SeedLink v3.
"""
import argparse
import calendar
import ctypes
import json
import logging
import os
import queue
import re
import select
import signal
import socket
import sqlite3
import struct
import threading
import time

VERSION = "1.0"
SOFTWARE = ("SeedLink v4.0 (shakelink/" + VERSION +
            ") :: SLPROTO:4.0 SEQWILDCARD")
FORMATS = {
    "3": {"mimetype": "application/vnd.fdsn.mseed3",
          "subformat": {"D": "data"}},
    "J": {"mimetype": "application/json",
          "subformat": {"I": "seedlink-info", "E": "seedlink-error"}},
}
FILTERS = {"native": "miniSEED 3, as stored", "3": "miniSEED 3, as stored"}
SEQ_BLOCK = 10000
WAL_BYTES = 4 << 20                  # allowance for the write-ahead log
MIN_MB = 16
MAX_SELECTS = 64
MAX_LINE = 255
BAD_LOG_INTERVAL = 60                # seconds between ignored datagram messages
log = logging.getLogger("shakelink")

DATACAST = re.compile(
    rb"^\{\s*'([A-Z0-9]{3})'\s*,\s*(\d{1,10})(?:\.(\d+))?\s*"
    rb"((?:,\s*-?\d+\s*)+)\}$")


# Fixed part of a miniSEED 3 header: indicator, version, flags, nanosecond,
# year, day of year, hour, minute, second, encoding, sample rate, samples,
# CRC, publication version, and lengths of source ID, extra headers and data.
HEADER = struct.Struct("<2sBBIHHBBBBdIIBBHI")
CRC_OFFSET = 28
STEIM2 = 11
# Steim2 packings, densest first: number of differences, bits for each, code for
# the word in the frame's first word, and code in the top bits of the word.
PACKINGS = ((7, 4, 3, 2), (6, 5, 3, 1), (5, 6, 3, 0), (4, 8, 1, 0),
            (3, 10, 2, 3), (2, 15, 2, 2), (1, 30, 2, 1))


def parse(datagram):
    """Return (channel, seconds, nanoseconds, samples), or raise ValueError."""
    m = DATACAST.match(datagram.strip())
    if not m:
        raise ValueError("not a datacast packet")
    chan, sec, frac, samples = m.groups()
    # Not converted through a float, which would alter the time slightly.
    nsec = int((frac or b"")[:9].ljust(9, b"0"))
    return (chan.decode("ascii"), int(sec), nsec,
            [int(x) for x in samples.split(b",")[1:]])


def steim2(samples):
    """Compress integers to Steim2 frames, or raise ValueError."""
    if min(samples) < -2**31 or max(samples) >= 2**31:
        raise ValueError("sample does not fit in 32 bits")
    # The first difference is to the previous record. Decoders do not need it.
    diffs = [0] + [b - a for a, b in zip(samples, samples[1:])]
    words, codes = [], []
    i = 0
    while i < len(diffs):
        for count, bits, code, subcode in PACKINGS:
            group = diffs[i:i + count]
            half = 1 << (bits - 1)
            if len(group) == count and -half <= min(group) and \
                    max(group) < half:
                break
        else:
            raise ValueError("difference does not fit in 30 bits")
        word = 0
        for d in group:
            word = word << bits | d & ((1 << bits) - 1)
        words.append(word | subcode << 30)
        codes.append(code)
        i += count
    # The first frame also holds the first and the last sample.
    words[:0] = [samples[0] & 0xffffffff, samples[-1] & 0xffffffff]
    codes[:0] = [0, 0]
    out = []
    for i in range(0, len(words), 15):
        control = 0
        for j, code in enumerate(codes[i:i + 15]):
            control |= code << (28 - 2 * j)
        frame = [control] + words[i:i + 15]
        out.append(struct.pack(">16I", *frame + [0] * (16 - len(frame))))
    return b"".join(out)


def crc_table():
    for n in range(256):
        for _ in range(8):
            n = n >> 1 ^ (0x82F63B78 if n & 1 else 0)
        yield n


CRC_TABLE = tuple(crc_table())


def crc32c(data):
    crc = 0xffffffff
    for b in data:
        crc = CRC_TABLE[(crc ^ b) & 0xff] ^ crc >> 8
    return crc ^ 0xffffffff


def mseed3(sid, sec, nsec, rate, count, data):
    """Return a miniSEED 3 record for Steim2 data."""
    t = time.gmtime(sec)
    sid = sid.encode("ascii")
    rec = bytearray(HEADER.pack(
        b"MS", 3, 0, nsec, t.tm_year, t.tm_yday, t.tm_hour, t.tm_min, t.tm_sec,
        STEIM2, rate, count, 0, 1, len(sid), 0, len(data)) + sid + data)
    struct.pack_into("<I", rec, CRC_OFFSET, crc32c(rec))
    return bytes(rec)


class Converter:
    """Convert datagrams to miniSEED 3 records.

    The sample rate is the number of samples in a packet divided by the time to
    the next one. A lost packet can make 100 Hz look like 50 Hz, so a rate needs
    several intervals in a row to agree. Packets are held until then. Replacing
    a known rate needs many more, because losing every other packet for a while
    looks the same as half the rate.
    """
    RATES = (50, 100)
    TOLERANCE = 0.05
    AGREE = 3                   # intervals, for the first rate
    CHANGE = 20                 # intervals, to replace a known rate
    MAX_HELD = 100              # packets per channel

    def __init__(self, station, location):
        self.prefix = "FDSN:{}_{}_".format(station, location)
        self.channels = {}

    def convert(self, datagram):
        """Return the records that are ready, or raise ValueError."""
        chan, sec, nsec, samples = parse(datagram)
        packet = (sec, nsec, len(samples), steim2(samples))
        c = self.channels.setdefault(chan, {
            "rate": None, "last": None, "seen": None, "agree": 0, "held": [],
            "dropped": 0})
        self.measure(chan, c, packet)
        c["held"].append(packet)
        if not c["rate"]:
            if len(c["held"]) > self.MAX_HELD:
                del c["held"][0]
                if c["dropped"] % self.MAX_HELD == 0:
                    log.warning("%s: dropping packets, the sample rate is not "
                                "a steady %s Hz", chan,
                                " or ".join(map(str, self.RATES)))
                c["dropped"] += 1
            return []
        held, c["held"] = c["held"], []
        sid = self.prefix + "_".join(chan)
        return [mseed3(sid, s, ns, c["rate"], n, data)
                for s, ns, n, data in held]

    def measure(self, chan, c, packet):
        last, c["last"] = c["last"], packet
        if not last:
            return
        dt = packet[0] - last[0] + (packet[1] - last[1]) / 1e9
        rate = None
        for r in self.RATES:
            if abs(dt * r - last[2]) <= self.TOLERANCE * last[2]:
                rate = r
        c["agree"] = c["agree"] + 1 if rate == c["seen"] else 1
        c["seen"] = rate
        needed = self.CHANGE if c["rate"] else self.AGREE
        if rate and rate != c["rate"] and c["agree"] >= needed:
            log.log(logging.WARNING if c["rate"] else logging.INFO,
                    "%s: sample rate is %d Hz", chan, rate)
            c["rate"] = rate


def describe(payload):
    """Return (stream ID, start time, end time) of a record."""
    h = HEADER.unpack_from(payload)
    start = calendar.timegm((h[4], 1, h[5]) + h[6:9]) + h[3] / 1e9
    return stream_id(payload), start, start + h[11] / h[10]


def stream_id(payload):
    sid = payload[HEADER.size:HEADER.size + payload[33]].decode("ascii")
    return sid.split("_", 2)[2]         # after FDSN:NET_STA_


def glob(pattern, prefix=False):
    """Return a matcher for a SeedLink pattern, where * and ? are special.

    Not a regular expression: those can take exponential time on patterns with
    many stars, and would block every thread meanwhile. Here only the last star
    is ever retried.
    """
    if prefix:
        pattern += "*"

    def match(text):
        p = t = 0
        star = None             # position after the last star
        while t < len(text):
            if p < len(pattern) and pattern[p] == "*":
                p += 1
                star, retry = p, t
            elif p < len(pattern) and pattern[p] in ("?", text[t]):
                p += 1
                t += 1
            elif star is not None:
                retry += 1      # let the star take one more character
                p, t = star, retry
            else:
                return False
        return not pattern[p:].strip("*")
    return match


class Store:
    """Size-limited FIFO. One connection, serialized by a lock."""

    def __init__(self, path, max_bytes):
        self.lock = threading.Lock()
        self.db = db = sqlite3.connect(path, check_same_thread=False,
                                       isolation_level=None)
        db.execute("PRAGMA auto_vacuum=INCREMENTAL")    # new databases only
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA wal_autocheckpoint=250")
        db.execute("PRAGMA journal_size_limit=%d" % WAL_BYTES)
        db.execute("CREATE TABLE IF NOT EXISTS packet"
                   "(seq INTEGER PRIMARY KEY, data BLOB NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS meta(reserved INTEGER NOT NULL)")
        self.max_pages = (max_bytes - WAL_BYTES) // self._pragma("page_size")
        row = db.execute("SELECT reserved FROM meta").fetchone()
        if row is None:
            # Time-based, so that replacing a lost database does not reuse
            # sequence numbers that clients have already seen.
            row = (int(time.time() * 1000),)
            db.execute("INSERT INTO meta VALUES(?)", row)
        self.next_seq = row[0] + 1
        self.empty = not db.execute("SELECT 1 FROM packet LIMIT 1").fetchone()
        self.origin = None      # first number stored, if it was empty
        self._reserve(self.next_seq + SEQ_BLOCK)
        self._shrink()
        log.info("database holds %d-%d", *self.range())

    def _pragma(self, name):
        return self.db.execute("PRAGMA " + name).fetchone()[0]

    def _reserve(self, limit):
        # Ordinary commits are not fsynced, so a power cut can roll back
        # packets that clients already have. Reusing those numbers would make
        # clients skip new data. Reserve numbers in fsynced blocks instead.
        self.limit = limit
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("UPDATE meta SET reserved=?", (limit,))
        self.db.execute("PRAGMA synchronous=NORMAL")

    def _evict(self):
        """Delete the oldest packets until the used pages fit the limit."""
        while (self._pragma("page_count") - self._pragma("freelist_count")
               > self.max_pages):
            self.db.execute("DELETE FROM packet WHERE seq IN "
                            "(SELECT seq FROM packet ORDER BY seq LIMIT 200)")

    def _shrink(self):
        """Apply a lowered size limit to an existing database file."""
        if self._pragma("page_count") <= self.max_pages:
            return
        self._evict()
        while (self._pragma("page_count") > self.max_pages and
               self._pragma("freelist_count")):
            before = self._pragma("page_count")
            self.db.execute("PRAGMA incremental_vacuum(1000)").fetchall()
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            if self._pragma("page_count") == before:
                break

    def append(self, payloads):
        with self.lock:
            if self.empty:
                # The clock may have been wrong when the database was created.
                self.next_seq = max(self.next_seq, int(time.time() * 1000))
                self.origin = self.next_seq
                self.empty = False
            if self.next_seq + len(payloads) > self.limit:
                self._reserve(self.next_seq + len(payloads) + SEQ_BLOCK)
            self.db.execute("BEGIN")
            # Evicting first lets the inserts reuse the freed pages.
            self._evict()
            self.db.executemany(
                "INSERT INTO packet VALUES(?,?)",
                [(self.next_seq + i, p) for i, p in enumerate(payloads)])
            self.db.execute("COMMIT")
            self.next_seq += len(payloads)      # makes them visible to clients

    def read(self, start, n):
        with self.lock:
            return self.db.execute(
                "SELECT seq, data FROM packet WHERE seq>=? ORDER BY seq "
                "LIMIT ?", (start, n)).fetchall()

    def range(self):
        """First available and next sequence number."""
        with self.lock:
            first = self.db.execute("SELECT MIN(seq) FROM packet").fetchone()[0]
            return first or self.next_seq, self.next_seq

    def ends(self, n):
        """The oldest and the newest n payloads, each in order."""
        with self.lock:
            sql = "SELECT data FROM packet ORDER BY seq {} LIMIT ?"
            head = self.db.execute(sql.format("ASC"), (n,)).fetchall()
            tail = self.db.execute(sql.format("DESC"), (n,)).fetchall()
        return [r[0] for r in head], [r[0] for r in reversed(tail)]

    def close(self):
        with self.lock:
            self._reserve(self.next_seq - 1)    # clean stop: skip no numbers
            self.db.close()


def isotime(t):
    ms = int(round(t * 1000))
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms // 1000)) + \
        ".%03dZ" % (ms % 1000)


def stream_info(store):
    """Describe streams from the packets at each end of the FIFO."""
    head, tail = store.ends(1000)
    info = {}
    for payload in head + tail:
        sid, start, end = describe(payload)
        info.setdefault(sid, [start, end])[1] = end
    return [{"id": k, "format": "3", "subformat": "D", "origin": "native",
             "start_time": isotime(start), "end_time": isotime(end)}
            for k, (start, end) in sorted(info.items())]


class ProtocolError(Exception):
    pass


class Client:
    def __init__(self, server, sock, peer):
        self.server = server
        self.sock = sock
        self.peer = peer
        self.agent = ""
        self.buf = b""
        self.negotiated = False
        self.station = None     # None: no STATION yet; else: does it match us?
        self.claimed = False    # an earlier STATION already matched us
        self.selects = []       # (exclude, stream matcher, format matcher)
        self.start = None       # next sequence number to send
        self.mode = None        # None while handshaking, then END or ENDFETCH

    # --- input -----------------------------------------------------------
    def lines(self, timeout):
        """Return complete command lines received within timeout."""
        if not select.select([self.sock], [], [], timeout)[0]:
            return []
        chunk = self.sock.recv(4096)
        if not chunk:
            raise EOFError
        *lines, self.buf = re.split(rb"[\r\n]", self.buf + chunk)
        if max(map(len, lines + [self.buf])) > MAX_LINE:
            self.sock.sendall(b"ERROR LIMIT command line too long\r\n")
            raise EOFError
        # Test the decoded text: bytes and str differ on what is whitespace.
        lines = [l.decode("ascii", "replace") for l in lines]
        return [l for l in lines if l.split()]

    # --- output ----------------------------------------------------------
    def packet(self, code, seq, station, payload):
        station = station.encode("ascii")
        return struct.pack("<2s2sIQB", b"SE", code, len(payload), seq,
                           len(station)) + station + payload

    def info(self, args):
        item = args[0].upper() if args else ""
        sta = args[1] if len(args) > 1 else "*"
        streams, _, fmt = (args[2] if len(args) > 2 else "*").partition(".")
        doc = {"software": SOFTWARE, "organization": self.server.org}
        code = b"JI"
        if not self.negotiated:
            code, doc["error"] = b"JE", {"code": "UNEXPECTED",
                                         "message": "SLPROTO required first"}
        elif item == "ID":
            pass
        elif item == "FORMATS":
            doc["format"] = FORMATS
            doc["filter"] = FILTERS
        elif item == "CAPABILITIES":
            doc["capability"] = ["SLPROTO:4.0", "SEQWILDCARD"]
        elif item in ("STATIONS", "STREAMS"):
            doc["station"] = []
            if glob(sta)(self.server.station):
                first, nxt = self.server.store.range()
                entry = {"id": self.server.station,
                         "description": self.server.org,
                         "start_seq": first, "end_seq": nxt}
                if item == "STREAMS":
                    entry["stream"] = [
                        s for s in stream_info(self.server.store)
                        if glob(streams)(s["id"]) and glob(fmt, True)("3D")]
                doc["station"].append(entry)
        elif item == "CONNECTIONS":
            doc["connections"] = {"client": [
                {"address": c.peer, "useragent": c.agent, "next_seq": c.start}
                for c in list(self.server.clients)]}
        else:
            code, doc["error"] = b"JE", {
                "code": "UNSUPPORTED" if item else "ARGUMENTS",
                "message": "unknown or missing INFO item"}
        self.sock.sendall(self.packet(code, 0, "", json.dumps(doc).encode()))

    # --- handshaking -----------------------------------------------------
    def command(self, line):
        cmd, *args = line.split()
        cmd = cmd.upper()
        if cmd == "BYE":
            raise EOFError
        if cmd == "INFO":
            return self.info(args)
        if self.mode:
            return None                 # only INFO and BYE after handshaking
        if cmd == "HELLO":
            reply = SOFTWARE + "\r\n" + self.server.org + "\r\n"
            return self.sock.sendall(reply.encode())
        ending = cmd in ("END", "ENDFETCH")
        if ending and self.negotiated:
            self.mode = cmd
            return None
        try:
            handler = getattr(self, "do_" + cmd.lower(), None)
            if not handler and not ending:
                raise ProtocolError("UNSUPPORTED command")
            if cmd != "SLPROTO" and not self.negotiated:
                raise ProtocolError("UNEXPECTED SLPROTO required first")
            handler(args)
            reply = "OK\r\n"
        except ProtocolError as e:
            reply = "ERROR {}\r\n".format(e)
        self.sock.sendall(reply.encode())

    def do_slproto(self, args):
        if self.negotiated:
            raise ProtocolError("UNEXPECTED SLPROTO already used")
        if args != ["4.0"]:
            raise ProtocolError("UNSUPPORTED only version 4.0")
        self.negotiated = True

    def do_useragent(self, args):
        self.agent = " ".join(args)

    def do_auth(self, args):
        raise ProtocolError("UNSUPPORTED authentication")

    def do_station(self, args):
        if len(args) != 1:
            raise ProtocolError("ARGUMENTS expected one station pattern")
        match = bool(glob(args[0])(self.server.station))
        self.station = match and not self.claimed
        self.claimed = self.claimed or match

    def do_select(self, args):
        if self.station is None:
            raise ProtocolError("UNEXPECTED STATION required first")
        if not args:
            raise ProtocolError("ARGUMENTS empty SELECT")
        new = []
        for arg in args:
            exclude = arg.startswith("!")
            pattern, colon, filt = arg.lstrip("!").partition(":")
            if colon and (exclude or filt not in FILTERS):
                raise ProtocolError("UNSUPPORTED filter")
            streams, _, fmt = pattern.partition(".")
            if not streams:
                raise ProtocolError("ARGUMENTS missing stream pattern")
            new.append((exclude, glob(streams), glob(fmt, True)))
        if self.station:
            if len(self.selects) + len(new) > MAX_SELECTS:
                raise ProtocolError("LIMIT too many selectors")
            self.selects += new

    def do_data(self, args):
        if self.station is None:
            raise ProtocolError("UNEXPECTED STATION required first")
        if len(args) > 1:
            raise ProtocolError("UNSUPPORTED time windows")
        first, nxt = self.server.store.range()
        if not args:
            seq = nxt
        elif args[0].upper() == "ALL":
            seq = first
        elif re.match(r"[0-9]{1,20}\Z", args[0]):
            seq = int(args[0])
            if self.station and seq < first:
                log.warning("%s asked for %d but the oldest is %d: "
                            "packets may be lost", self.peer, seq, first)
            if self.station and seq > nxt:
                log.warning("%s asked for %d, which is in the future; "
                            "sending new data", self.peer, seq)
            seq = min(max(seq, first), nxt)
        else:
            raise ProtocolError("ARGUMENTS invalid sequence number")
        if self.station:
            self.start = seq

    # --- data transfer ---------------------------------------------------
    def selected(self, payload):
        sid = stream_id(payload)
        hits = [x for x, s, f in self.selects if s(sid) and f("3D")]
        if any(hits):
            return False
        return bool(hits) or all(x for x, _, _ in self.selects)

    def send_batch(self):
        """Send some packets. Return False when the client is up to date."""
        store = self.server.store
        if self.start is None or self.start >= store.next_seq:
            return False
        rows = store.read(self.start, 200)
        if not rows:
            return False
        first = store.range()[0]
        # Before the origin there is nothing to lose, only skipped numbers.
        if self.start < first != store.origin:
            log.warning("%s fell behind the FIFO: packets may be lost",
                        self.peer)
        out = [self.packet(b"3D", seq, self.server.station, bytes(data))
               for seq, data in rows if self.selected(bytes(data))]
        if out:
            self.sock.sendall(b"".join(out))
        self.start = rows[-1][0] + 1
        return True

    def run(self):
        idle = time.monotonic() + 60        # limit for a stalled handshake
        while True:
            busy = self.mode in ("END", "ENDFETCH") and self.send_batch()
            if self.mode == "ENDFETCH" and not busy:
                self.sock.sendall(b"END")
                self.mode, idle = "DONE", time.monotonic() + 10
            for line in self.lines(0 if busy else 0.1):
                if self.mode != "DONE" or line.strip().upper() == "BYE":
                    self.command(line)
                if self.mode is None:
                    idle = time.monotonic() + 60
            if self.mode in (None, "DONE") and time.monotonic() > idle:
                return


class Server:
    def __init__(self, store, station, org, max_clients):
        self.store = store
        self.station = station
        self.org = org
        self.max_clients = max_clients
        self.clients = set()

    def serve(self, sock):
        while True:
            try:
                conn, addr = sock.accept()
            except OSError as e:
                log.warning("cannot accept a connection: %s", e)
                time.sleep(1)
                continue
            client = Client(self, conn, "{}:{}".format(*addr[:2]))
            if len(self.clients) >= self.max_clients:
                log.warning("refused %s: too many clients", client.peer)
                conn.close()
                continue
            self.clients.add(client)
            threading.Thread(target=self.handle, args=(client,),
                             daemon=True).start()

    def handle(self, client):
        log.info("%s connected", client.peer)
        try:
            client.sock.settimeout(30)      # a stalled link ends the session
            client.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            # Notice clients that vanish while there is nothing to send them.
            client.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            for option, value in ((socket.TCP_KEEPIDLE, 60),
                                  (socket.TCP_KEEPINTVL, 15),
                                  (socket.TCP_KEEPCNT, 4)):
                client.sock.setsockopt(socket.IPPROTO_TCP, option, value)
            client.run()
            reason = "timeout"
        except EOFError:
            reason = "closed"
        except OSError as e:
            reason = str(e)
        except Exception:
            log.exception("%s failed", client.peer)
            reason = "internal error"
        finally:
            self.clients.discard(client)
            client.sock.close()
        log.info("%s disconnected: %s", client.peer, reason)


class NTPMonitor:
    """Decide whether the clock is synchronized to a remote time source.

    Asks the NTP daemon on this host, which answers for ntpd and for chronyd
    if it is configured to serve time. If nothing answers, uses the state that
    the daemon leaves in the kernel (chronyd, systemd-timesyncd).

    Losing the network does not make the clock wrong at once: the daemon keeps
    it steady for hours. The clock therefore counts as synchronized until
    holdover seconds after its last update.
    """
    ADDRESS = ("127.0.0.1", 123)
    INTERVAL = 10                               # seconds between checks

    def __init__(self, holdover, log_interval):
        self.holdover = holdover
        self.log_interval = log_interval
        self.lock = threading.Lock()
        self.problem = "not checked yet"        # None when synchronized
        self.dropped = self.reported = 0
        self.since = self.last_log = 0

    def query_daemon(self):
        """Return a problem or None. Raise OSError if there is no answer."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(2)
            s.connect(self.ADDRESS)
            token = os.urandom(8)               # echoed in the reply
            s.send(b"\x23" + bytes(39) + token)
            while True:
                r = s.recv(1024)
                if len(r) >= 48 and r[0] & 7 == 4 and r[24:32] == token:
                    break
        stratum, refid = r[1], r[12:16]
        if r[0] >> 6 == 3 or not 1 <= stratum <= 15:
            return "NTP daemon is not synchronized"
        # The undisciplined local clock, and ntpd orphan mode.
        if refid == b"LOCL" or refid[:3] == b"\x7f\x7f\x01" or \
                refid == b"\x7f\x00\x00\x01":
            return "NTP daemon is using the local clock as its source"
        updated, = struct.unpack(">Q", r[16:24])
        sent, = struct.unpack(">Q", r[40:48])
        return self.check_age(((sent - updated) % 2**64) / 2**32)

    def query_kernel(self):
        # struct timex: int modes; long offset, freq, maxerror, esterror;
        # int status; ... Modes 0 only reads, and needs no privileges.
        buf = (ctypes.c_long * 64)()
        state = ctypes.CDLL(None, use_errno=True).adjtimex(buf)
        if state < 0:
            return "cannot read the kernel clock state"
        status = ctypes.cast(ctypes.byref(buf, 5 * ctypes.sizeof(
            ctypes.c_long)), ctypes.POINTER(ctypes.c_int))[0]
        if state == 5 or status & 0x40:         # TIME_ERROR, STA_UNSYNC
            return "no NTP daemon answers and the kernel clock is unsynchronized"
        # The kernel grows maxerror by 500 us per second between updates.
        return self.check_age(buf[3] / 500.0)

    def check_age(self, age):
        if age > self.holdover:
            return "last NTP update was {:.1f} hours ago".format(age / 3600)
        return None

    def check(self):
        try:
            problem = self.query_daemon()
        except OSError:
            problem = self.query_kernel()
        now = time.monotonic()
        with self.lock:
            if problem and not self.since:
                log.warning("dropping datacast: %s", problem)
                self.since = self.last_log = now
            elif problem and now - self.last_log >= self.log_interval:
                log.warning("dropped %d packets in the last %.0f s, %d in "
                            "%.0f s: %s", self.dropped - self.reported,
                            now - self.last_log, self.dropped,
                            now - self.since, problem)
                self.reported, self.last_log = self.dropped, now
            elif not problem:
                if self.since:
                    log.warning("clock is synchronized: accepting datacast "
                                "after dropping %d packets in %.0f s",
                                self.dropped, now - self.since)
                self.dropped = self.reported = self.since = 0
            self.problem = problem

    def run(self):
        while True:
            time.sleep(self.INTERVAL)
            self.check()

    def accept(self):
        """Return True to keep a packet, or count it as dropped."""
        with self.lock:
            if self.problem:
                self.dropped += 1
            return not self.problem


def udp_reader(sock, q, monitor, converter):
    ignored, last_log = 0, None
    while True:
        datagram = sock.recv(65535)
        if monitor and not monitor.accept():
            continue
        try:
            records = converter.convert(datagram)
        except (ValueError, OverflowError) as e:    # Overflow: 32-bit time_t
            ignored += 1
            now = time.monotonic()
            if last_log is None or now - last_log >= BAD_LOG_INTERVAL:
                log.warning("ignored %d datagrams, the last one: %s: %r",
                            ignored, e, datagram[:60])
                ignored, last_log = 0, now
            continue
        for record in records:
            q.put(record)


def hostport(text):
    host, _, port = text.rpartition(":")
    if not re.match(r"[0-9]{1,5}\Z", port) or int(port) > 65535 or \
            ":" not in text:
        raise argparse.ArgumentTypeError(
            "expected ADDRESS:PORT, not {!r}".format(text))
    return host, int(port)


def main():
    ap = argparse.ArgumentParser(
        description="Minimal SeedLink v4 server for Raspberry Shake datacast")
    ap.add_argument("--version", action="version",
                    version="shakelink " + VERSION)
    ap.add_argument("--network", default="AM", metavar="NET",
                    help="FDSN network code (default: AM)")
    ap.add_argument("--station", required=True, metavar="STA",
                    help="station code, e.g. R1234")
    ap.add_argument("--location", default="00", metavar="LOC",
                    help='location code, "" for none (default: 00)')
    ap.add_argument("--db", default="shakelink.db",
                    help="database file; use a new one after changing the "
                    "network, station or location, because stored records keep "
                    "the old codes (default: shakelink.db)")
    ap.add_argument("--max-mb", type=float, default=500,
                    help="maximum database size on disk (minimum %d)" % MIN_MB)
    ap.add_argument("--udp", type=hostport, default="0.0.0.0:8889",
                    metavar="ADDRESS:PORT",
                    help="datacast listen address")
    ap.add_argument("--listen", type=hostport, default="0.0.0.0:18010",
                    metavar="ADDRESS:PORT",
                    help="SeedLink listen address")
    ap.add_argument("--org", default="Raspberry Shake datacast",
                    help="description reported to clients")
    ap.add_argument("--commit", type=float, default=0.25,
                    help="seconds between commits")
    ap.add_argument("--max-clients", type=int, default=10)
    ap.add_argument("--no-ntp-check", action="store_true",
                    help="keep datacast even when the clock is not "
                    "synchronized to a remote NTP source (default: drop it)")
    ap.add_argument("--ntp-holdover", type=float, default=4, metavar="HOURS",
                    help="trust the clock for this long after its last NTP "
                    "update (default: 4)")
    ap.add_argument("--ntp-log", type=float, default=300, metavar="SECONDS",
                    help="how often to log dropped packets (default: 300)")
    a = ap.parse_args()
    if not re.match(r"[A-Z0-9]{1,8}\Z", a.network):
        ap.error("--network must be 1-8 characters of A-Z and 0-9")
    if not re.match(r"[A-Z0-9-]{1,8}\Z", a.station):
        ap.error("--station must be 1-8 characters of A-Z, 0-9 and -")
    if not re.match(r"[A-Z0-9-]{0,8}\Z", a.location):
        ap.error("--location must be 0-8 characters of A-Z, 0-9 and -")
    station = a.network + "_" + a.station
    if a.max_mb < MIN_MB:
        ap.error("--max-mb must be at least %d" % MIN_MB)
    if not a.commit > 0:
        ap.error("--commit must be more than 0")
    if a.max_clients < 1:
        ap.error("--max-clients must be at least 1")
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
    udp.bind(a.udp)
    tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    tcp.bind(a.listen)
    tcp.listen(5)

    store = Store(a.db, int(a.max_mb * 1e6))
    server = Server(store, station, a.org, a.max_clients)
    q = queue.Queue()
    stop = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())

    def worker(target, *args):
        def run():
            try:
                target(*args)
            except Exception:
                log.exception("fatal")
            os._exit(1)                     # let systemd restart us
        threading.Thread(target=run, daemon=True).start()

    monitor = None
    if a.no_ntp_check:
        log.warning("NTP check disabled: datacast is kept regardless of clock")
    else:
        monitor = NTPMonitor(a.ntp_holdover * 3600, a.ntp_log)
        monitor.check()
        if not monitor.problem:
            log.info("clock is synchronized")
        worker(monitor.run)
    worker(udp_reader, udp, q, monitor, Converter(station, a.location))
    worker(server.serve, tcp)
    while True:
        done = stop.wait(a.commit)
        batch = []
        while not q.empty():
            batch.append(q.get())
        if batch:
            store.append(batch)
        if done:
            store.close()
            os._exit(0)


if __name__ == "__main__":
    main()
