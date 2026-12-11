#!/usr/bin/env python3
"""
grblHAL Sim - canli 3D yol gorsellestirici sunucusu.

Kopruunun salt-okunur tap cikisina baglanir, trafigi cozumler ve
tarayiciya JSON olarak servis eder. Hicbir sey yazmaz; grblHAL'in
tek-master kurali bozulmaz.

Bagimlilik yok (sadece Python standart kutuphanesi).

    python viz-server.py --tap 8010 --http 8080
"""

import argparse
import json
import math
import os
import re
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
WEBROOT = os.path.join(HERE, "viz")

# ----------------------------------------------------------------------------
# Paylasilan durum
# ----------------------------------------------------------------------------

class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.segments = []      # [x0,y0,z0,x1,y1,z1,rapid] - planlanan yol
        self.trail = []         # [x,y,z] - MPos orneklerinden gercek iz
        self.pos = [0.0, 0.0, 0.0]
        self.machine_state = "-"
        self.feed = 0.0
        self.spindle = 0.0
        self.connected = False
        self.saw_status = False     # program '?' sorgusu yapiyor mu
        self.last_status_ts = 0.0
        self.lines_seen = 0
        self.errors = []            # son hata yanitlari
        self.started = time.time()

    def snapshot(self, since):
        with self.lock:
            total = len(self.segments)
            since = max(0, min(since, total))
            return {
                "segments": self.segments[since:],
                "segTotal": total,
                "trail": self.trail[-4000:],
                "pos": list(self.pos),
                "state": self.machine_state,
                "feed": self.feed,
                "spindle": self.spindle,
                "connected": self.connected,
                "sawStatus": self.saw_status,
                "statusAge": (time.time() - self.last_status_ts) if self.saw_status else None,
                "linesSeen": self.lines_seen,
                "errors": self.errors[-5:],
                "uptime": time.time() - self.started,
            }

    def reset_path(self):
        with self.lock:
            self.segments = []
            self.trail = []
            self.lines_seen = 0
            self.errors = []


STATE = State()

# ----------------------------------------------------------------------------
# G-code cozumleyici (gonderilen satirlardan planlanan yolu cikarir)
# ----------------------------------------------------------------------------

WORD_RE = re.compile(r"([A-Za-z])\s*([-+]?[0-9]*\.?[0-9]+)")
COMMENT_PAREN_RE = re.compile(r"\([^)]*\)")


class GCodeParser:
    """G0/G1/G2/G3 hareketlerini takip eder; yaylari kucuk parcalara boler."""

    def __init__(self):
        self.pos = [0.0, 0.0, 0.0]
        self.motion = 0          # 0=G0, 1=G1, 2=G2(CW), 3=G3(CCW)
        self.absolute = True     # G90
        self.metric = True       # G21
        self.plane = 17          # G17=XY, G18=ZX, G19=YZ
        self.arc_absolute = False  # G90.1 -> I/J/K mutlak

    def _scale(self, v):
        return v if self.metric else v * 25.4

    def feed_line(self, raw):
        line = COMMENT_PAREN_RE.sub(" ", raw)
        if ";" in line:
            line = line.split(";", 1)[0]
        line = line.strip()
        if not line:
            return []
        # $ komutlari, gercek zamanli karakterler vs. hareket uretmez
        if line[0] in "$?!~":
            return []

        words = WORD_RE.findall(line)
        if not words:
            return []

        params = {}
        saw_motion = False
        for letter, num in words:
            L = letter.upper()
            try:
                val = float(num)
            except ValueError:
                continue
            if L == "G":
                g = val
                if g in (0.0, 1.0, 2.0, 3.0):
                    self.motion = int(g)
                    saw_motion = True
                elif g == 20.0:
                    self.metric = False
                elif g == 21.0:
                    self.metric = True
                elif g == 90.0:
                    self.absolute = True
                elif g == 91.0:
                    self.absolute = False
                elif g == 90.1:
                    self.arc_absolute = True
                elif g == 91.1:
                    self.arc_absolute = False
                elif g in (17.0, 18.0, 19.0):
                    self.plane = int(g)
            elif L in "XYZIJKR":
                params.setdefault(L, val)

        has_axis = any(k in params for k in "XYZ")
        if not has_axis and not (saw_motion and any(k in params for k in "IJKR")):
            return []

        start = list(self.pos)
        target = list(self.pos)
        for idx, ax in enumerate("XYZ"):
            if ax in params:
                v = self._scale(params[ax])
                target[idx] = v if self.absolute else self.pos[idx] + v

        if self.motion in (0, 1):
            self.pos = target
            if start == target:
                return []
            return [start + target + [1 if self.motion == 0 else 0]]

        # Yay: duzlemdeki iki ekseni sec
        segs = self._arc(start, target, params)
        self.pos = target
        return segs

    def _arc(self, start, end, params):
        if self.plane == 17:
            a, b, n = 0, 1, 2       # XY duzlemi, normal Z
            off = ("I", "J")
        elif self.plane == 18:
            a, b, n = 2, 0, 1       # ZX duzlemi
            off = ("K", "I")
        else:
            a, b, n = 1, 2, 0       # YZ duzlemi
            off = ("J", "K")

        if "R" in params:
            r = self._scale(params["R"])
            da = end[a] - start[a]
            db = end[b] - start[b]
            chord = math.hypot(da, db)
            if chord < 1e-9 or abs(r) < 1e-9:
                return [start + end + [0]]
            h2 = r * r - (chord / 2.0) ** 2
            if h2 < 0:
                h2 = 0.0
            h = math.sqrt(h2)
            mx = (start[a] + end[a]) / 2.0
            my = (start[b] + end[b]) / 2.0
            ux, uy = -db / chord, da / chord
            sign = 1.0 if ((self.motion == 2) == (r < 0)) else -1.0
            ca = mx + sign * h * ux
            cb = my + sign * h * uy
        else:
            ia = params.get(off[0], 0.0)
            ib = params.get(off[1], 0.0)
            if self.arc_absolute:
                ca = self._scale(ia)
                cb = self._scale(ib)
            else:
                ca = start[a] + self._scale(ia)
                cb = start[b] + self._scale(ib)

        r_start = math.hypot(start[a] - ca, start[b] - cb)
        if r_start < 1e-9:
            return [start + end + [0]]

        th0 = math.atan2(start[b] - cb, start[a] - ca)
        th1 = math.atan2(end[b] - cb, end[a] - ca)
        if self.motion == 2:    # CW
            while th1 >= th0:
                th1 -= 2 * math.pi
        else:                   # CCW
            while th1 <= th0:
                th1 += 2 * math.pi
        # Tam daire: baslangic == bitis
        if abs(start[a] - end[a]) < 1e-9 and abs(start[b] - end[b]) < 1e-9:
            th1 = th0 - 2 * math.pi if self.motion == 2 else th0 + 2 * math.pi

        sweep = abs(th1 - th0)
        steps = max(6, min(400, int(sweep * r_start / 0.4) + 6))
        segs = []
        prev = list(start)
        for i in range(1, steps + 1):
            t = i / steps
            th = th0 + (th1 - th0) * t
            pt = [0.0, 0.0, 0.0]
            pt[a] = ca + r_start * math.cos(th)
            pt[b] = cb + r_start * math.sin(th)
            pt[n] = start[n] + (end[n] - start[n]) * t
            segs.append(prev + pt + [0])
            prev = pt
        return segs


# ----------------------------------------------------------------------------
# Tap istemcisi
# ----------------------------------------------------------------------------

STATUS_RE = re.compile(r"<([^>]*)>")
# grblHAL gercek zamanli komutlari tek bayttir ve satir sonu beklemeden, bir G-code
# satirinin ortasina bile girebilir: ? (durum), ! (bekle), ~ (devam), 0x18 (soft reset)
# ve 0x80-0xFF araligindaki genisletilmis override komutlari. Satirlara karistirmadan
# once temizlenmeliler; yoksa "?G1 X10" gibi birlesip satir kaybedilir.
REALTIME_BYTES_RE = re.compile(rb"[\x3f\x21\x7e\x18\x80-\xff]")
MPOS_RE = re.compile(r"MPos:(-?[\d.]+),(-?[\d.]+),(-?[\d.]+)")
WPOS_RE = re.compile(r"WPos:(-?[\d.]+),(-?[\d.]+),(-?[\d.]+)")
FS_RE = re.compile(r"FS:(-?[\d.]+),(-?[\d.]+)")


def tap_reader(host, port):
    parser = GCodeParser()
    tx_buf = ""       # programdan simulatore giden metin
    rx_buf = ""       # simulatordan programa gelen metin

    while True:
        try:
            sock = socket.create_connection((host, port), timeout=5)
        except OSError:
            with STATE.lock:
                STATE.connected = False
            time.sleep(1.0)
            continue

        sock.settimeout(1.0)
        with STATE.lock:
            STATE.connected = True
        print("[viz] tap baglandi -> %s:%d" % (host, port), flush=True)

        # Yeni oturum: yolu sifirla, cozumleyiciyi tazele
        STATE.reset_path()
        parser = GCodeParser()
        tx_buf = rx_buf = ""

        try:
            while True:
                header = recv_exact(sock, 5)
                if header is None:
                    break
                direction = header[0]
                (length,) = struct.unpack(">I", header[1:5])
                if length == 0:
                    continue
                if length > 1 << 22:
                    raise ValueError("gecersiz cerceve uzunlugu %d" % length)
                payload = recv_exact(sock, length)
                if payload is None:
                    break

                if direction == 62:      # '>' programdan simulatore
                    text = REALTIME_BYTES_RE.sub(b"", payload).decode("ascii", errors="replace")
                    tx_buf += text
                    while "\n" in tx_buf:
                        line, tx_buf = tx_buf.split("\n", 1)
                        handle_tx_line(parser, line)
                    if len(tx_buf) > 4096:
                        tx_buf = tx_buf[-1024:]
                else:                    # '<' simulatordan programa
                    rx_buf += payload.decode("ascii", errors="replace")
                    rx_buf = handle_rx(rx_buf)
        except (OSError, ValueError) as exc:
            print("[viz] tap hatasi: %s" % exc, flush=True)
        finally:
            try:
                sock.close()
            except OSError:
                pass
            with STATE.lock:
                STATE.connected = False
            print("[viz] tap kapandi, yeniden denenecek", flush=True)
            time.sleep(1.0)


def recv_exact(sock, n):
    chunks = []
    got = 0
    while got < n:
        try:
            b = sock.recv(n - got)
        except socket.timeout:
            continue
        if not b:
            return None
        chunks.append(b)
        got += len(b)
    return b"".join(chunks)


def handle_tx_line(parser, line):
    line = line.replace("\r", "")
    stripped = line.strip()
    if not stripped:
        return
    try:
        segs = parser.feed_line(stripped)
    except Exception as exc:               # cozumleyici asla akisi durdurmasin
        print("[viz] satir cozumlenemedi %r: %s" % (stripped, exc), flush=True)
        return
    with STATE.lock:
        if stripped[0] not in "$?!~":
            STATE.lines_seen += 1
        if segs:
            STATE.segments.extend(segs)
            # Bellek siniri: cok uzun programlarda en eskiyi at
            if len(STATE.segments) > 200000:
                del STATE.segments[: len(STATE.segments) - 200000]


def handle_rx(buf):
    """Simulator ciktisini isler; tamamlanmamis kuyrugu geri dondurur."""
    # Durum raporlari <...>
    while True:
        m = STATUS_RE.search(buf)
        if not m:
            break
        body = m.group(1)
        buf = buf[m.end():]
        apply_status(body)

    # Hata satirlari
    while "\n" in buf:
        line, buf = buf.split("\n", 1)
        s = line.strip()
        if s.lower().startswith("error:") or s.lower().startswith("alarm:"):
            with STATE.lock:
                STATE.errors.append(s)
    if len(buf) > 4096:
        buf = buf[-1024:]
    return buf


def apply_status(body):
    parts = body.split("|")
    st = parts[0] if parts else "-"
    m = MPOS_RE.search(body) or WPOS_RE.search(body)
    fs = FS_RE.search(body)
    with STATE.lock:
        STATE.machine_state = st
        STATE.saw_status = True
        STATE.last_status_ts = time.time()
        if fs:
            STATE.feed = float(fs.group(1))
            STATE.spindle = float(fs.group(2))
        if m:
            p = [float(m.group(1)), float(m.group(2)), float(m.group(3))]
            STATE.pos = p
            if not STATE.trail:
                STATE.trail.append(p)
            else:
                last = STATE.trail[-1]
                d = max(abs(p[0] - last[0]), abs(p[1] - last[1]), abs(p[2] - last[2]))
                if d > 0.02:
                    STATE.trail.append(p)
                    if len(STATE.trail) > 20000:
                        del STATE.trail[: len(STATE.trail) - 20000]


# ----------------------------------------------------------------------------
# HTTP sunucusu
# ----------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass  # konsolu kirletme

    def _send(self, code, body, ctype):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        query = self.path.split("?", 1)[1] if "?" in self.path else ""

        if path == "/state":
            since = 0
            for kv in query.split("&"):
                if kv.startswith("since="):
                    try:
                        since = int(kv[6:])
                    except ValueError:
                        since = 0
            self._send(200, json.dumps(STATE.snapshot(since)), "application/json")
            return

        if path == "/reset":
            STATE.reset_path()
            self._send(200, '{"ok":true}', "application/json")
            return

        if path in ("/", "/index.html"):
            fn = os.path.join(WEBROOT, "index.html")
            try:
                with open(fn, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                self._send(500, "index.html bulunamadi: %s" % fn, "text/plain; charset=utf-8")
            return

        self._send(404, "yok", "text/plain; charset=utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tap", type=int, default=8010, help="koprunun tap portu")
    ap.add_argument("--tap-host", default="127.0.0.1")
    ap.add_argument("--http", type=int, default=8080, help="tarayici portu")
    args = ap.parse_args()

    t = threading.Thread(target=tap_reader, args=(args.tap_host, args.tap), daemon=True)
    t.start()

    srv = ThreadingHTTPServer(("127.0.0.1", args.http), Handler)
    srv.daemon_threads = True
    print("[viz] tarayicida acin: http://localhost:%d" % args.http, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
