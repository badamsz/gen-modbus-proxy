#!/usr/bin/env python3
# -------------------------------------------------------------------------------
#    FILE: genmodbusproxy.py
# PURPOSE: genmon add-on that lets genmon and a Generac cellular (Mobile Link)
#          monitor share the controller's single Modbus RTU serial port.
#
#   genmon ----- Serial over TCP (127.0.0.1:8899) ---+
#                                                     +--> proxy --> controller
#   cellular monitor --- USB/RS-422 (/dev/ttyUSB0) ---+     (/dev/serial0)
#
#   Both devices are Modbus masters. This program owns the controller port and
#   runs their requests one at a time (first come, first served), returning
#   each response to whichever master asked. Frames are passed through byte for
#   byte, so every function code works, including Generac's file-record reads
#   (0x14) and writes from the cellular app (remote start, exercise, time).
# -------------------------------------------------------------------------------

import argparse
import configparser
import logging
import logging.handlers
import os
import select
import signal
import socket
import sys
import threading
import time

if sys.version_info < (3, 10):
    sys.stderr.write("genmodbusproxy requires Python 3.10 or newer (found %s). "
                     "Raspberry Pi OS bookworm or newer ships a supported version.\n"
                     % sys.version.split()[0])
    sys.exit(2)

try:
    import serial
except ImportError:
    sys.stderr.write("pyserial is required: sudo pip3 install pyserial\n")
    sys.exit(2)

PROGRAM = "genmodbusproxy"
VERSION = "1.0.0"

WRITE_FUNCTIONS = {0x05, 0x06, 0x0F, 0x10, 0x15, 0x16, 0x17}

DEFAULTS = {
    "controller_port": "/dev/serial0",
    "controller_baud": "9600",
    "controller_parity": "N",
    "controller_stopbits": "1",
    "controller_timeout": "0.5",
    "turnaround_delay": "0.02",
    "listen_address": "127.0.0.1",
    "listen_port": "8899",
    "cellular_enabled": "True",
    "cellular_port": "/dev/ttyUSB0",
    "cellular_baud": "9600",
    "cellular_parity": "N",
    "cellular_stopbits": "1",
    "slave_address": "9d",
    "cellular_allow_writes": "True",
    "cellular_discard_echo": "False",
    "debug_frames": "False",
    "stats_interval": "600",
}

PARITY = {"N": serial.PARITY_NONE, "E": serial.PARITY_EVEN, "O": serial.PARITY_ODD}

log = logging.getLogger(PROGRAM)


# ------------------------------------------------------------------ Modbus RTU
def crc16(data):
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def crc_ok(frame):
    return len(frame) >= 4 and crc16(frame[:-2]) == (frame[-2] | (frame[-1] << 8))


def add_crc(body):
    crc = crc16(body)
    return bytes(body) + bytes((crc & 0xFF, crc >> 8))


def exception_response(request, code):
    return add_crc(bytes((request[0], request[1] | 0x80, code)))


def hexs(data):
    return " ".join("%02X" % b for b in data)


def request_length(buf):
    """Expected length of the RTU request starting at buf[0].
    None = need more bytes; -1 = unknown function code (use silence framing)."""
    if len(buf) < 2:
        return None
    fc = buf[1]
    if fc in (0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x08):
        return 8
    if fc in (0x07, 0x0B, 0x0C, 0x11):
        return 4
    if fc in (0x0F, 0x10):
        return None if len(buf) < 7 else 9 + buf[6]
    if fc in (0x14, 0x15):
        return None if len(buf) < 3 else 5 + buf[2]
    if fc == 0x16:
        return 10
    if fc == 0x17:
        return None if len(buf) < 11 else 13 + buf[10]
    return -1


def response_length(buf):
    """Expected length of the RTU response starting at buf[0]."""
    if len(buf) < 2:
        return None
    fc = buf[1]
    if fc & 0x80:
        return 5
    if fc in (0x01, 0x02, 0x03, 0x04, 0x0C, 0x11, 0x14, 0x15, 0x17):
        return None if len(buf) < 3 else 5 + buf[2]
    if fc in (0x05, 0x06, 0x08, 0x0B, 0x0F, 0x10):
        return 8
    if fc == 0x07:
        return 5
    if fc == 0x16:
        return 10
    return -1


class FrameReader(object):
    """Splits a byte stream into CRC-valid RTU frames, resyncing on garbage.
    frames() must be called periodically even when no data arrives."""

    def __init__(self, length_fn, gap=0.05, stale=0.5):
        self.length_fn = length_fn
        self.gap = gap      # silence that ends a frame of unknown length
        self.stale = stale  # silence after which a partial frame is abandoned
        self.buf = bytearray()
        self.last_rx = time.monotonic()
        self.crc_errors = 0
        self.discarded = 0

    def reset(self):
        self.buf.clear()

    def feed(self, data):
        if data:
            self.buf.extend(data)
            self.last_rx = time.monotonic()

    def frames(self):
        out = []
        while self.buf:
            idle = time.monotonic() - self.last_rx
            n = self.length_fn(self.buf)
            if n == -1:
                skip = self._resync_offset()
                if skip:
                    self._drop(skip)
                    continue
                if idle < self.gap:
                    break
                if crc_ok(self.buf):
                    out.append(bytes(self.buf))
                    self.buf.clear()
                    break
                self._drop(1)
                continue
            if n is None or len(self.buf) < n:
                if idle >= self.stale:
                    self._drop(1)
                    continue
                break
            frame = bytes(self.buf[:n])
            if crc_ok(frame):
                out.append(frame)
                del self.buf[:n]
            else:
                self.crc_errors += 1
                self._drop(1)
        return out

    def _resync_offset(self):
        """Offset of the first later byte that starts a complete, CRC-valid
        frame of known length, or 0. Lets garbage with an unknown function code
        be skipped without waiting for line silence."""
        for k in range(1, len(self.buf) - 3):
            n = self.length_fn(self.buf[k:])
            if n is not None and n > 0 and len(self.buf) - k >= n and crc_ok(self.buf[k:k + n]):
                return k
        return 0

    def _drop(self, count):
        self.discarded += count
        del self.buf[:count]


class FairLock(object):
    """FIFO lock so neither master can starve the other."""

    def __init__(self):
        self._cv = threading.Condition()
        self._next = 0
        self._serving = 0

    def __enter__(self):
        with self._cv:
            ticket = self._next
            self._next += 1
            while ticket != self._serving:
                self._cv.wait()

    def __exit__(self, *exc):
        with self._cv:
            self._serving += 1
            self._cv.notify_all()


# ------------------------------------------------------------ controller side
class ControllerLink(object):
    def __init__(self, port, baud, parity, stopbits, timeout, turnaround, debug):
        self.port = port
        self.baud = baud
        self.parity = parity
        self.stopbits = stopbits
        self.timeout = timeout
        self.turnaround = turnaround
        self.debug = debug
        self.ser = None
        self.lock = FairLock()
        self.last_done = 0.0
        self.stats = {}  # origin -> [requests, timeouts]
        self.port_errors = 0

    def _open(self):
        if self.ser is None:
            self.ser = serial.Serial(
                self.port, self.baud, bytesize=8, parity=self.parity,
                stopbits=self.stopbits, timeout=0.02, write_timeout=1.0)
            log.info("controller port %s open at %d baud", self.port, self.baud)
        return self.ser

    def close(self):
        if self.ser is not None:
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None

    def transact(self, request, origin):
        """Send one request to the controller; return the response or None."""
        with self.lock:
            try:
                return self._transact(request, origin)
            except (serial.SerialException, OSError) as e:
                self.port_errors += 1
                log.error("controller port error (%s request): %s", origin, e)
                self.close()
                time.sleep(1.0)
                return None
            finally:
                self.last_done = time.monotonic()

    def _transact(self, request, origin):
        ser = self._open()
        stat = self.stats.setdefault(origin, [0, 0])
        wait = self.turnaround - (time.monotonic() - self.last_done)
        if wait > 0:
            time.sleep(wait)
        ser.reset_input_buffer()
        stat[0] += 1
        if self.debug:
            log.debug("%-8s -> ctrl  %s", origin, hexs(request))
        ser.write(request)
        ser.flush()
        if request[0] == 0:  # broadcast: no reply expected
            return None
        reader = FrameReader(response_length, gap=0.05, stale=self.timeout)
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            reader.feed(ser.read(ser.in_waiting or 1))
            for frame in reader.frames():
                if frame[0] == request[0] and (frame[1] & 0x7F) == request[1]:
                    if self.debug:
                        log.debug("ctrl     -> %-8s %s", origin, hexs(frame))
                    return frame
                log.warning("ignoring unexpected controller frame %s", hexs(frame))
        stat[1] += 1
        log.warning("controller timeout on %s request %s", origin, hexs(request[:8]))
        return None


# ------------------------------------------------------------- genmon side
class GenmonTcpMaster(threading.Thread):
    """Accepts genmon's 'Serial over TCP/IP' connection (raw RTU frames)."""

    def __init__(self, controller, address, port, stop_event):
        super().__init__(name="genmon", daemon=True)
        self.controller = controller
        self.address = address
        self.port = port
        self.stop_event = stop_event

    def run(self):
        while not self.stop_event.is_set():
            try:
                self._serve()
            except Exception:
                log.exception("genmon listener failed, restarting in 5s")
                self.stop_event.wait(5)

    def _serve(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.address, self.port))
        srv.listen(2)
        log.info("listening for genmon on %s:%d", self.address, self.port)
        conn = None
        reader = FrameReader(request_length)
        try:
            while not self.stop_event.is_set():
                socks = [srv] if conn is None else [srv, conn]
                readable, _, _ = select.select(socks, [], [], 0.05)
                if srv in readable:
                    new_conn, addr = srv.accept()
                    if conn is not None:
                        log.info("new genmon connection replaces the old one")
                        conn.close()
                    conn = new_conn
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    reader.reset()
                    log.info("genmon connected from %s:%d", addr[0], addr[1])
                    continue
                if conn is None:
                    continue
                try:
                    if conn in readable:
                        data = conn.recv(512)
                        if not data:
                            raise ConnectionError("closed by genmon")
                        reader.feed(data)
                    for request in reader.frames():
                        response = self.controller.transact(request, "genmon")
                        if response:
                            conn.sendall(response)
                except OSError as e:
                    log.info("genmon disconnected (%s)", e)
                    conn.close()
                    conn = None
                    reader.reset()
        finally:
            if conn is not None:
                conn.close()
            srv.close()


# ------------------------------------------------------------ cellular side
class CellularMaster(threading.Thread):
    """Plays the controller's part toward the cellular monitor."""

    def __init__(self, controller, port, baud, parity, stopbits, slave_address,
                 allow_writes, discard_echo, stop_event, debug):
        super().__init__(name="cellular", daemon=True)
        self.controller = controller
        self.port = port
        self.baud = baud
        self.parity = parity
        self.stopbits = stopbits
        self.slave_address = slave_address
        self.allow_writes = allow_writes
        self.discard_echo = discard_echo
        self.stop_event = stop_event
        self.debug = debug
        self.reader = FrameReader(request_length)
        self.stats = {"requests": 0, "ignored": 0, "blocked": 0}

    def run(self):
        while not self.stop_event.is_set():
            try:
                with serial.Serial(self.port, self.baud, bytesize=8, parity=self.parity,
                                   stopbits=self.stopbits, timeout=0.02,
                                   write_timeout=1.0) as ser:
                    log.info("cellular port %s open at %d baud", self.port, self.baud)
                    self.reader.reset()
                    while not self.stop_event.is_set():
                        self.reader.feed(ser.read(ser.in_waiting or 1))
                        for request in self.reader.frames():
                            self._serve_request(ser, request)
            except (serial.SerialException, OSError) as e:
                log.error("cellular port %s: %s (retry in 5s)", self.port, e)
                self.stop_event.wait(5)

    def _serve_request(self, ser, request):
        self.stats["requests"] += 1
        if self.debug:
            log.debug("cellular -> proxy %s", hexs(request))
        if self.slave_address is not None and request[0] not in (self.slave_address, 0):
            self.stats["ignored"] += 1
            return
        if not self.allow_writes and request[1] in WRITE_FUNCTIONS:
            self.stats["blocked"] += 1
            log.info("blocked write from cellular monitor: %s", hexs(request))
            response = exception_response(request, 0x01)
        else:
            response = self.controller.transact(request, "cellular")
        if not response or request[0] == 0:
            return  # a real controller stays silent on timeout / broadcast
        ser.write(response)
        ser.flush()
        if self.discard_echo:  # 2-wire RS-485 adapters may hear themselves
            echo = bytearray()
            deadline = time.monotonic() + 0.1 + len(response) * 11.0 / self.baud
            while len(echo) < len(response) and time.monotonic() < deadline:
                echo.extend(ser.read(len(response) - len(echo)))
            if bytes(echo) != response:
                log.debug("echo mismatch: %s", hexs(echo))
                self.reader.feed(bytes(echo))


# --------------------------------------------------------------------- main
def load_config(path):
    cp = configparser.ConfigParser()
    cp.read_dict({PROGRAM: DEFAULTS})
    if os.path.isfile(path):
        cp.read(path)
    else:
        log.warning("%s not found, using defaults", path)
    return cp[PROGRAM]


def genmon_log_location(configdir):
    """Use genmon's log folder so our log sits with the others. genmon 2.0.4+
    defaults to /var/log/genmon/ and can run as a non-root 'genmon' user."""
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    try:
        cp.read(os.path.join(configdir, "genmon.conf"))
        loc = cp.get("GenMon", "loglocation", fallback="").strip()
    except configparser.Error:
        loc = ""
    return loc or "/var/log/"


def setup_logging(logdir, debug):
    handlers = []
    try:
        handlers.append(logging.handlers.RotatingFileHandler(
            os.path.join(logdir, PROGRAM + ".log"), maxBytes=1000000, backupCount=3))
    except OSError as e:
        sys.stderr.write("cannot open log in %s: %s\n" % (logdir, e))
    if not handlers or sys.stdout.isatty():
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO, handlers=handlers,
        format="%(asctime)s %(levelname)-7s [%(threadName)s] %(message)s")


def main():
    ap = argparse.ArgumentParser(description="Modbus proxy add-on for genmon")
    ap.add_argument("-c", dest="configdir", default="/etc/genmon", help="config folder")
    ap.add_argument("-l", dest="logdir", default=None,
                    help="log folder (default: loglocation from genmon.conf)")
    ap.add_argument("-d", "--debug", action="store_true", help="log every frame")
    args, _unknown = ap.parse_known_args()  # tolerate extra genloader args

    if args.logdir is None:
        args.logdir = genmon_log_location(args.configdir)
    conf = load_config(os.path.join(args.configdir, PROGRAM + ".conf"))
    debug = args.debug or conf.getboolean("debug_frames")
    setup_logging(args.logdir, debug)
    log.info("%s %s starting", PROGRAM, VERSION)

    stop = threading.Event()

    def on_signal(signum, _frame):
        log.info("signal %d received, stopping", signum)
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    controller = ControllerLink(
        conf.get("controller_port"), conf.getint("controller_baud"),
        PARITY[conf.get("controller_parity").upper()[:1]],
        conf.getint("controller_stopbits"), conf.getfloat("controller_timeout"),
        conf.getfloat("turnaround_delay"), debug)

    GenmonTcpMaster(controller, conf.get("listen_address"),
                    conf.getint("listen_port"), stop).start()

    cellular = None
    if conf.getboolean("cellular_enabled"):
        addr = conf.get("slave_address").strip()
        cellular = CellularMaster(
            controller, conf.get("cellular_port"), conf.getint("cellular_baud"),
            PARITY[conf.get("cellular_parity").upper()[:1]],
            conf.getint("cellular_stopbits"), int(addr, 16) if addr else None,
            conf.getboolean("cellular_allow_writes"),
            conf.getboolean("cellular_discard_echo"), stop, debug)
        cellular.start()

    interval = conf.getint("stats_interval")
    while not stop.wait(interval if interval > 0 else 1):
        if interval <= 0:
            continue
        parts = ["%s %d req/%d timeouts" % (k, v[0], v[1])
                 for k, v in sorted(controller.stats.items())]
        if cellular is not None:
            parts.append("cellular ignored %d, blocked %d, crc errors %d" % (
                cellular.stats["ignored"], cellular.stats["blocked"],
                cellular.reader.crc_errors))
        log.info("stats: %s", "; ".join(parts) or "no traffic yet")

    controller.close()
    log.info("stopped")


if __name__ == "__main__":
    main()
