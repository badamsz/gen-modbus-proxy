"""Tests for genmodbusproxy.

Unit tests cover CRC and RTU framing. The end-to-end test runs the proxy as a
subprocess against pseudo-terminals: a fake controller on one pty, a fake
cellular monitor on another, and a fake genmon over TCP, all at once.

Run with:  python3 -m unittest discover -s tests -v
Linux/macOS only (uses pty). Requires pyserial.
"""

import os
import pty
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tty
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import genmodbusproxy as gp  # noqa: E402

SLAVE = 0x9D


class CrcTests(unittest.TestCase):
    def test_known_vector(self):
        # Standard Modbus example: 01 03 00 00 00 0A -> CRC C5 CD
        self.assertEqual(gp.add_crc(bytes.fromhex("01030000000A"))[-2:], bytes.fromhex("C5CD"))

    def test_roundtrip(self):
        frame = gp.add_crc(bytes([SLAVE, 3, 0, 1, 0, 2]))
        self.assertTrue(gp.crc_ok(frame))
        self.assertFalse(gp.crc_ok(frame[:-1] + bytes([frame[-1] ^ 1])))

    def test_exception_response(self):
        req = gp.add_crc(bytes([SLAVE, 6, 0, 1, 0, 2]))
        resp = gp.exception_response(req, 1)
        self.assertEqual(resp[:3], bytes([SLAVE, 0x86, 1]))
        self.assertTrue(gp.crc_ok(resp))


class FramingTests(unittest.TestCase):
    def feed_all(self, reader, data, chunk=1):
        frames = []
        for i in range(0, len(data), chunk):
            reader.feed(data[i:i + chunk])
            frames += reader.frames()
        return frames

    def test_request_lengths(self):
        cases = [
            bytes([SLAVE, 3, 0, 1, 0, 4]),
            bytes([SLAVE, 6, 0, 1, 0, 4]),
            bytes([SLAVE, 0x10, 0, 1, 0, 2, 4, 0, 1, 0, 2]),
            bytes([SLAVE, 0x14, 7, 6, 0, 1, 0, 2, 0, 2]),
        ]
        for body in cases:
            frame = gp.add_crc(body)
            self.assertEqual(gp.request_length(frame), len(frame), frame.hex())

    def test_byte_by_byte_and_back_to_back(self):
        a = gp.add_crc(bytes([SLAVE, 3, 0, 1, 0, 4]))
        b = gp.add_crc(bytes([SLAVE, 0x10, 0, 1, 0, 1, 2, 0, 9]))
        frames = self.feed_all(gp.FrameReader(gp.request_length), a + b)
        self.assertEqual(frames, [a, b])

    def test_resync_after_garbage(self):
        a = gp.add_crc(bytes([SLAVE, 3, 0, 1, 0, 4]))
        r = gp.FrameReader(gp.request_length)
        frames = self.feed_all(r, b"\xff\x00\x13" + a, chunk=4)
        self.assertEqual(frames, [a])
        self.assertGreater(r.discarded, 0)

    def test_response_lengths(self):
        read = gp.add_crc(bytes([SLAVE, 3, 4, 0, 1, 0, 2]))
        write = gp.add_crc(bytes([SLAVE, 0x10, 0, 1, 0, 2]))
        exc = gp.add_crc(bytes([SLAVE, 0x83, 2]))
        for frame in (read, write, exc):
            self.assertEqual(gp.response_length(frame), len(frame))


class LogLocationTests(unittest.TestCase):
    def test_reads_genmon_conf(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "genmon.conf"), "w") as f:
                f.write("[GenMon]\nsitename = Home\nloglocation = /var/log/genmon/\n")
            self.assertEqual(gp.genmon_log_location(d), "/var/log/genmon/")

    def test_default_without_genmon_conf(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(gp.genmon_log_location(d), "/var/log/")


def raw_pty():
    master, slave = pty.openpty()
    tty.setraw(master)
    tty.setraw(slave)
    return master, os.ttyname(slave), slave


class FakeController(threading.Thread):
    """Answers 0x03 with register address as value, echoes 0x06/0x10 acks,
    returns a small file record for 0x14, exception for anything else."""

    def __init__(self, fd):
        super().__init__(daemon=True)
        self.fd = fd
        self.requests = []
        self.stop = False

    def run(self):
        r = gp.FrameReader(gp.request_length)
        while not self.stop:
            if select.select([self.fd], [], [], 0.02)[0]:
                r.feed(os.read(self.fd, 256))
            for f in r.frames():
                self.requests.append(f)
                fc = f[1]
                if fc == 3:
                    reg, cnt = f[2] << 8 | f[3], f[4] << 8 | f[5]
                    data = b"".join(((reg + i) & 0xFFFF).to_bytes(2, "big") for i in range(cnt))
                    resp = gp.add_crc(bytes([f[0], 3, len(data)]) + data)
                elif fc in (6, 0x10):
                    resp = gp.add_crc(f[:6])
                elif fc == 0x14:
                    resp = gp.add_crc(bytes([f[0], 0x14, 6, 5, 6]) + b"ABCD")
                else:
                    resp = gp.add_crc(bytes([f[0], fc | 0x80, 1]))
                time.sleep(0.01)
                os.write(self.fd, resp)


def read_exact(fd, n, timeout=1.5):
    buf = b""
    end = time.monotonic() + timeout
    while len(buf) < n and time.monotonic() < end:
        if select.select([fd], [], [], 0.05)[0]:
            buf += os.read(fd, 256)
    return buf


@unittest.skipUnless(sys.platform != "win32", "needs pty")
class EndToEndTests(unittest.TestCase):
    def start_proxy(self, extra=""):
        self.tmp = tempfile.TemporaryDirectory()
        self.ctrl_fd, ctrl_path, self._cs = raw_pty()
        self.cell_fd, cell_path, self._es = raw_pty()
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.close()
        with open(os.path.join(self.tmp.name, "genmodbusproxy.conf"), "w") as f:
            f.write("[genmodbusproxy]\ncontroller_port = %s\ncellular_port = %s\n"
                    "listen_port = %d\nstats_interval = 0\n%s"
                    % (ctrl_path, cell_path, self.port, extra))
        self.controller = FakeController(self.ctrl_fd)
        self.controller.start()
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "genmodbusproxy.py"),
             "-c", self.tmp.name, "-l", self.tmp.name])
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        time.sleep(0.3)  # let the cellular port open

    def tearDown(self):
        if getattr(self, "proc", None):
            self.proc.terminate()
            self.proc.wait(5)
            self.controller.stop = True
            for fd in (self.ctrl_fd, self.cell_fd, self._cs, self._es):
                os.close(fd)
            self.tmp.cleanup()

    def cell_request(self, body):
        req = gp.add_crc(body)
        os.write(self.cell_fd, req)
        return req

    def test_concurrent_genmon_and_cellular(self):
        self.start_proxy()
        results = {"genmon": 0, "cellular": 0}
        errors = []

        def genmon():
            s = socket.create_connection(("127.0.0.1", self.port))
            s.settimeout(2)
            for i in range(50):
                reg = 0x100 + i
                req = gp.add_crc(bytes([SLAVE, 3, reg >> 8, reg & 0xFF, 0, 4]))
                s.sendall(req[:3])  # split across TCP segments
                time.sleep(0.005)
                s.sendall(req[3:])
                buf = b""
                while len(buf) < 13:
                    buf += s.recv(64)
                if gp.crc_ok(buf) and buf[3:5] == reg.to_bytes(2, "big"):
                    results["genmon"] += 1
                else:
                    errors.append(("genmon", i, buf.hex()))
            s.close()

        def cellular():
            for i in range(30):
                if i % 10 == 3:
                    os.write(self.cell_fd, b"\xff")  # line noise
                if i % 10 == 5:
                    self.cell_request(bytes([SLAVE, 0x10, 0, 0x20, 0, 1, 2, 0, 1]))
                    n = 8
                elif i % 10 == 7:
                    self.cell_request(bytes([SLAVE, 0x14, 7, 6, 0, 1, 0, 2, 0, 2]))
                    n = 11
                else:
                    reg = 0x200 + i
                    self.cell_request(bytes([SLAVE, 3, reg >> 8, reg & 0xFF, 0, 2]))
                    n = 9
                buf = read_exact(self.cell_fd, n)
                if gp.crc_ok(buf) and len(buf) == n:
                    results["cellular"] += 1
                else:
                    errors.append(("cellular", i, buf.hex()))

        threads = [threading.Thread(target=genmon), threading.Thread(target=cellular)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(errors, [])
        self.assertEqual(results, {"genmon": 50, "cellular": 30})

    def test_wrong_address_ignored(self):
        self.start_proxy()
        self.cell_request(bytes([0x50, 3, 0, 0, 0, 1]))
        self.assertEqual(read_exact(self.cell_fd, 1, timeout=0.8), b"")
        self.assertFalse(any(f[0] == 0x50 for f in self.controller.requests))

    def test_cellular_writes_blocked(self):
        self.start_proxy("cellular_allow_writes = False\n")
        self.cell_request(bytes([SLAVE, 6, 0, 1, 0, 2]))
        resp = read_exact(self.cell_fd, 5)
        self.assertEqual(resp[:3], bytes([SLAVE, 0x86, 1]))
        self.assertFalse(any(f[1] == 6 for f in self.controller.requests))
        # reads still pass through
        self.cell_request(bytes([SLAVE, 3, 0, 7, 0, 1]))
        resp = read_exact(self.cell_fd, 7)
        self.assertTrue(gp.crc_ok(resp))
        self.assertEqual(resp[3:5], b"\x00\x07")


if __name__ == "__main__":
    unittest.main()
