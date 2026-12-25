#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GRBL-Plotter  ->  Zund (HP-GL) koprusu.

GRBL-Plotter'a sahte bir GRBL 1.1 denetleyicisi gibi gorunur, gelen G-code'u
HP-GL'e cevirip (1) her zaman bir .hpgl/.log dosyasina yazar ve (2) yalnizca
--live verilirse Zund'e (seri port veya TCP) gonderir.

VARSAYILAN KIP = KURU CALISTIRMA: makineye HICBIR SEY gonderilmez.

Kullanim:
  python zund_bridge.py                          # kuru calistirma, GRBL-Plotter 127.0.0.1:8100
  python zund_bridge.py --list-ports             # seri portlari listele
  python zund_bridge.py --live --zund-serial COM1 --baud 9600 --flow rtscts
  python zund_bridge.py --live --zund-tcp 192.168.1.50:9100
  python zund_bridge.py --live --zund-serial COM1 --send "IN;"   # tek komut deneme

GRBL-Plotter tarafi: Ethernet kullan, IP 127.0.0.1, port 8100 (varsayilan).
Ya da --front-com COM11 ile sanal port (com0com) kullanilabilir.

Bu betik protokolu TAHMIN ETMEZ: tum Zund'e ozgu degerler (port, baud, komut
dizileri, olcek, sinirlar) config dosyasindan/komut satirindan gelir.
"""

import argparse
import collections
import datetime
import json
import math
import os
import queue
import re
import socket
import sys
import threading
import time

DEFAULT_CFG = {
    "scale": 40.0,                  # HP-GL birimi / mm  (40 = 0.025 mm)
    "bounds": [0.0, 0.0, 500.0, 500.0],   # makine koordinati xmin,ymin,xmax,ymax (mm) - ZUND'E GORE AYARLAYIN
    "start_mpos": [0.0, 0.0, 5.0],  # acilista varsayilan konum (mm)
    "home_mpos": [0.0, 0.0, 5.0],   # $H sonrasi konum
    "park_mpos": [1400.0, None, None],  # park_cmd bossa G30'da gidilecek konum (None = eksen degismez)
    "park_cmd": "PK;",              # G30 / is bitiminde Zund yerel park komutu (bos = park_mpos'a PU ile git)
    "park_on_end": True,            # M2/M30 geldiginde G30 gelmediyse de park_cmd gonder
    "z_down_max": 0.0,              # is Z <= bu deger ise kalem/bicak ASAGI
    "pen_mode": "z",                # "z" = Z ekseninden, "m3" = M3/M4 asagi, M5 yukari
    "rapid_speed_mm_s": 100.0,      # G0 tahmini hizi (yalnizca Run/Idle tahmini icin)
    "jog_speed_mm_s": 150.0,        # Jog sirasinda Zund PU tahmini hizi (kuru kip icin)
    "max_jog_lead_s": 0.11,         # Kuru kip jog tampon siniri (sn)
    "jog_flush_cmd": "OA;",         # Canli kipte her jog PU arkasina gonderilen anlik yurutme/senkron komutu
    "jog_max_step_mm": 10.0,        # Normal jog kapali dongu tek adim tavan mesafesi (mm)
    "jog_boost_max_step_mm": 35.0,  # Shift (hizli) jog kapali dongu tek adim tavan mesafesi (mm)
    "max_speed_mm_s": 100.0,        # F ustu sinir (tahmin ve speed_cmd icin)
    "settle_ms": 300,               # hareket bittikten sonra Idle demeden once bekleme
    "oa_poll_s": 1.5,               # Idle iken Zund'den OA; ile gercek konum okuma araligi (0 = kapali)
    "arc_tolerance_mm": 0.02,       # yay -> dogru parcasi sapmasi
    "max_queue": 40,                # Zund'e giden bekleyen komut siniri (geri basinc)
    "max_cmd_chars": 100,           # tek PU/PD komutunun azami uzunlugu
    "eol": "\n",                    # her HP-GL komutundan sonra eklenen son
    "init_cmds": ["IN;", "SP1;"],   # baglantida bir kez gonderilir
    "end_cmds": ["PU;"],            # M2/M30'da gonderilir
    "abort_cmds": ["PU;"],          # soft-reset (0x18) sirasinda gonderilir
    "jog_cancel_cmds": [],          # 0x85 jog iptalinde gonderilecek ek komutlar (bos = sadece kuyruk temizle)
    "vacuum_on_cmds": ["VC1;"],     # M8 (vakum ac) geldiginde gonderilir
    "vacuum_off_cmds": ["VC0;"],    # M9 (vakum kapat) / is bitisi / reset'te gonderilir
    "speed_cmd": "",                # ornek "VS{speed};" ({speed} mm/s). Bos = gonderilmez
    "grbl_banner": "Grbl 1.1f ['$' for help]",
    "baud": 9600,
    "flow": "rtscts",               # rtscts | xonxoff | none
}

REALTIME = {0x3F: "status", 0x21: "hold", 0x7E: "resume", 0x18: "reset", 0x85: "jogcancel"}
WORD = re.compile(r"([A-Z])([-+]?(?:\d+\.?\d*|\.\d+))")
IGNORED_G = {17, 94, 40, 49, 61, 64, 80, 28, 30, 43, 93, 98, 99, 50, 51}
IGNORED_M = {0, 1, 6, 7, 48, 49, 56}


class GErr(Exception):
    def __init__(self, code):
        Exception.__init__(self, "error:%d" % code)
        self.code = code


# ----------------------------------------------------------------- loglama
class Logger(object):
    def __init__(self, outdir, on_log=None):
        os.makedirs(outdir, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        self.logf = open(os.path.join(outdir, "zund_bridge_%s.log" % stamp), "a", encoding="utf-8")
        self.hpglf = open(os.path.join(outdir, "zund_bridge_%s.hpgl" % stamp), "a", encoding="ascii")
        self.lock = threading.Lock()
        self.hpgl_path = self.hpglf.name
        self.on_log = on_log

    def log(self, tag, msg):
        line = "%s %-9s %s" % (datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3], tag, msg)
        with self.lock:
            if sys.stdout is not None:
                try:
                    print(line)
                except Exception:
                    pass
            try:
                self.logf.write(line + "\n")
                self.logf.flush()
            except Exception:
                pass
        if self.on_log is not None:
            try:
                self.on_log(line)
            except Exception:
                pass

    def hpgl(self, cmd):
        with self.lock:
            try:
                self.hpglf.write(cmd + "\n")
                self.hpglf.flush()
            except Exception:
                pass

    def close(self):
        with self.lock:
            for fh in (self.logf, self.hpglf):
                try:
                    fh.close()
                except Exception:
                    pass


# ---------------------------------------------------------- Zund arka yuzu
class NullBackend(object):
    live = False

    def write(self, text): pass
    def read_line(self, timeout=0.0): return None
    def clear_rx(self): pass
    def close(self): pass


class SerialBackend(object):
    live = True

    def __init__(self, port, baud, flow, logger):
        import serial  # pip install pyserial
        self.logger = logger
        self.ser = serial.Serial(
            port=port, baudrate=baud, bytesize=8, parity="N", stopbits=1, timeout=0.02,
            write_timeout=10, rtscts=(flow == "rtscts"), xonxoff=(flow == "xonxoff"))
        self._stop = False
        self._rx_buf = bytearray()
        self._rx_q = queue.Queue()
        self.quiet_rx = False
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        while not self._stop:
            try:
                waiting = self.ser.in_waiting
                data = self.ser.read(waiting if waiting > 0 else 1)
            except Exception as e:
                self.logger.log("ZUND-ERR", "okuma hatasi: %s" % e)
                return
            if data:
                if not self.quiet_rx:
                    self.logger.log("ZUND<-", repr(data))
                for b in data:
                    if b in (10, 13):
                        if self._rx_buf:
                            self._rx_q.put(self._rx_buf.decode("ascii", "ignore"))
                            self._rx_buf = bytearray()
                    else:
                        self._rx_buf.append(b)

    def clear_rx(self):
        try:
            while True:
                self._rx_q.get_nowait()
        except queue.Empty:
            pass

    def read_line(self, timeout=0.4):
        try:
            return self._rx_q.get(timeout=timeout)
        except queue.Empty:
            return None

    def write(self, text):
        self.ser.write(text.encode("ascii"))

    def close(self):
        self._stop = True
        try:
            self.ser.close()
        except Exception:
            pass


class TcpBackend(object):
    live = True

    def __init__(self, hostport, logger):
        host, port = hostport.rsplit(":", 1)
        self.logger = logger
        self.sock = socket.create_connection((host, int(port)), timeout=5)
        self.sock.settimeout(0.2)
        self._stop = False
        self._rx_buf = bytearray()
        self._rx_q = queue.Queue()
        self.quiet_rx = False
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        while not self._stop:
            try:
                data = self.sock.recv(256)
                if not data:
                    self.logger.log("ZUND-ERR", "Zund baglantiyi kapatti")
                    return
                if not self.quiet_rx:
                    self.logger.log("ZUND<-", repr(data))
                for b in data:
                    if b in (10, 13):
                        if self._rx_buf:
                            self._rx_q.put(self._rx_buf.decode("ascii", "ignore"))
                            self._rx_buf = bytearray()
                    else:
                        self._rx_buf.append(b)
            except socket.timeout:
                continue
            except Exception as e:
                self.logger.log("ZUND-ERR", "okuma hatasi: %s" % e)
                return

    def clear_rx(self):
        try:
            while True:
                self._rx_q.get_nowait()
        except queue.Empty:
            pass

    def read_line(self, timeout=0.4):
        try:
            return self._rx_q.get(timeout=timeout)
        except queue.Empty:
            return None

    def write(self, text):
        self.sock.sendall(text.encode("ascii"))

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except Exception:
            pass


# ------------------------------------------------------ GRBL-Plotter on yuzu
class TcpFront(object):
    def __init__(self, host, port):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind((host, port))
        self.srv.listen(1)
        self.srv.settimeout(0.25)
        self.conn = None

    def accept(self, stop_event=None):
        while True:
            if stop_event is not None and stop_event.is_set():
                return False
            try:
                self.conn, _ = self.srv.accept()
                try:
                    self.conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                self.conn.settimeout(0.01)
                return True
            except socket.timeout:
                continue
            except OSError:
                return False

    def recv(self):
        try:
            d = self.conn.recv(1024)
            return d if d else None
        except socket.timeout:
            return b""
        except OSError:
            return None

    def send(self, text):
        try:
            if self.conn is not None:
                self.conn.sendall(text.encode("ascii", "replace"))
        except OSError:
            pass

    def drop(self):
        try:
            if self.conn is not None:
                self.conn.close()
        except Exception:
            pass
        self.conn = None

    def close(self):
        self.drop()
        try:
            self.srv.close()
        except Exception:
            pass


class SerialFront(object):
    def __init__(self, port, baud):
        import serial
        self.ser = serial.Serial(port, baud, timeout=0.01)

    def accept(self):
        pass

    def recv(self):
        try:
            return self.ser.read(self.ser.in_waiting or 1)
        except Exception:
            return None

    def send(self, text):
        try:
            self.ser.write(text.encode("ascii", "replace"))
        except Exception:
            pass

    def drop(self):
        pass


# ------------------------------------------------------------------ Koprusu
class Bridge(object):
    def __init__(self, cfg, backend, logger):
        self.cfg = cfg
        self.backend = backend
        self.log = logger
        self.scale = float(cfg["scale"])
        b = cfg["bounds"]
        self.bounds = (b[0], b[1], b[2], b[3])
        self.out_q = queue.Queue()
        self.alive = True
        self.backend_error = False
        self.last_oa_time = 0.0
        self.zund_origin = None  # (oa_x - oc_x, oa_y - oc_y) HP-GL birimi cinsinden Zund P0 ofseti
        self.client_connected = False
        threading.Thread(target=self._writer, daemon=True).start()
        self.reset_state(first=True)

    # ---- durum
    def reset_state(self, first=False):
        c = self.cfg
        if first:
            self.mpos = list(c["start_mpos"])
            self.sys = {54 + i: [0.0, 0.0, 0.0] for i in range(6)}
            self.g92 = [0.0, 0.0, 0.0]
        self.cur_sys = 54
        self.motion = 0
        self.rel = False
        self.inch = False
        self.feed = 0.0
        self.spindle = False
        self.vacuum = False
        self.pen_down = False
        self.tool_engaged = True
        self.parked = False
        self.state = "Idle"          # Idle | Hold | Alarm
        self.busy_until = 0.0
        self.jog_eta = 0.0
        self.last_jog_time = 0.0
        self.jog_sync_at = 0.0
        self.jog_in_flight = False
        self.jog_sent_at = 0.0
        self.jog_reply_timeout = 1.2
        self.jog_pending = None      # [dx, dy, max_step_mm]
        self.rapid_flush_at = 0.0
        self.rapid_in_flight = False
        self.rapid_sent_at = 0.0
        self.rapid_reply_timeout = 2.0
        self.pts = []
        self.pts_down = False
        self.hp_pen = False
        self.last_pt = None
        self.lines = collections.deque()
        self.buf = bytearray()

    def offs(self):
        s = self.sys[self.cur_sys]
        return [s[i] + self.g92[i] for i in range(3)]

    # ---- Zund'e yazma
    def _writer(self):
        while self.alive:
            try:
                cmd = self.out_q.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                self.log.log("ZUND->", cmd)
                self.log.hpgl(cmd)
                if not self.backend_error:
                    self.backend.write(cmd + self.cfg["eol"])
            except Exception as e:
                self.backend_error = True
                self.log.log("ZUND-ERR", "yazma hatasi, Zund'e gonderim durduruldu: %s" % e)
            finally:
                self.out_q.task_done()

    def put(self, cmd):
        self.out_q.put(cmd)

    def drained(self):
        return self.out_q.unfinished_tasks == 0 and not self.pts

    def flush(self):
        if not self.pts:
            return
        head = "PD" if self.pts_down else "PU"
        cur, n = [], len(head) + 1
        for (x, y) in self.pts:
            s = "%d,%d" % (x, y)
            if cur and n + len(s) + 1 > self.cfg["max_cmd_chars"]:
                self.put(head + ",".join(cur) + ";")
                cur, n = [], len(head) + 1
            cur.append(s)
            n += len(s) + 1
        if cur:
            self.put(head + ",".join(cur) + ";")
        self.pts = []

    def emit_point(self, mx, my, down):
        if down and not self.tool_engaged:
            self.flush()
            self.put("SP1;")
            self.tool_engaged = True
        pt = (int(round(mx * self.scale)), int(round(my * self.scale)))
        if pt == self.last_pt and down == self.hp_pen:
            return
        if self.pts and self.pts_down != down:
            self.flush()
        self.pts_down = down
        self.pts.append(pt)
        self.last_pt = pt
        self.hp_pen = down

    def emit_pen(self, down):
        if down == self.hp_pen:
            return
        self.flush()
        if down and not self.tool_engaged:
            self.put("SP1;")
            self.tool_engaged = True
        self.put("PD;" if down else "PU;")
        self.hp_pen = down

    def sync_pen_from_z(self, wz):
        if self.cfg["pen_mode"] == "z":
            self.pen_down = wz <= self.cfg["z_down_max"]
            self.emit_pen(self.pen_down)

    def _parse_xy_line(self, line):
        if not line:
            return None
        m = re.match(r"^\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*,\s*(\d+)", line)
        if not m:
            return None
        return (float(m.group(1)), float(m.group(2)))

    def _query_xy(self, cmd, timeout=0.45):
        self.backend.clear_rx()
        self.backend.write(cmd + self.cfg["eol"])
        line = self.backend.read_line(timeout=timeout)
        return self._parse_xy_line(line)

    def _dispatch_live_jog(self, nx, ny):
        """Canli Zund'de PU hareketini arkasindan OA; ile atomik olarak aninda yurutmeye zorlar (kapali dongu)."""
        now = time.time()
        x0, y0, x1, y1 = self.bounds
        nx = max(x0, min(x1, nx))
        ny = max(y0, min(y1, ny))
        dist = math.hypot(nx - self.mpos[0], ny - self.mpos[1])
        if dist < 1e-4:
            return
        self.flush()
        ux = int(round(nx * self.scale))
        uy = int(round(ny * self.scale))
        self.last_pt = (ux, uy)
        self.hp_pen = False
        self.parked = False
        self.mpos[0], self.mpos[1] = nx, ny
        flush_cmd = (self.cfg.get("jog_flush_cmd") or "").strip()
        jog_spd = float(self.cfg.get("jog_speed_mm_s", self.cfg["rapid_speed_mm_s"]))
        jog_spd = max(min(jog_spd, self.cfg["max_speed_mm_s"]), 1.0)
        self.last_jog_time = now
        self.last_oa_time = now
        self.jog_sync_at = 0.0
        self.busy_until = max(self.busy_until, now + max(0.05, dist / jog_spd))
        if flush_cmd:
            self.backend.clear_rx()
            self.put("PU%d,%d;%s" % (ux, uy, flush_cmd))
            self.jog_in_flight = True
            self.jog_sent_at = now
            self.jog_reply_timeout = max(1.2, dist / 60.0 + 0.8)
        else:
            self.put("PU%d,%d;" % (ux, uy))

    def _poll_jog_loop(self):
        """Canli kapali-dongu jog veya tekil G0 (kamera hizalama) OA; yanitini non-blocking okur."""
        if self.rapid_in_flight:
            line = self.backend.read_line(timeout=0.0)
            if line is not None:
                xy = self._parse_xy_line(line)
                if xy is not None and self.zund_origin is not None:
                    ux = xy[0] - self.zund_origin[0]
                    uy = xy[1] - self.zund_origin[1]
                    self.mpos[0] = ux / self.scale
                    self.mpos[1] = uy / self.scale
                    self.last_pt = (int(round(ux)), int(round(uy)))
                self.rapid_in_flight = False
                self.busy_until = 0.0
                self.last_oa_time = time.time()
            elif (time.time() - self.rapid_sent_at) > self.rapid_reply_timeout:
                self.log.log("BRIDGE", "G0 OA; yanit zaman asimi, Idle'a gecildi")
                self.rapid_in_flight = False
                self.busy_until = 0.0
        if self.jog_in_flight:
            line = self.backend.read_line(timeout=0.0)
            if line is not None:
                xy = self._parse_xy_line(line)
                if xy is not None and self.zund_origin is not None:
                    ux = xy[0] - self.zund_origin[0]
                    uy = xy[1] - self.zund_origin[1]
                    self.mpos[0] = ux / self.scale
                    self.mpos[1] = uy / self.scale
                    self.last_pt = (int(round(ux)), int(round(uy)))
                self.jog_in_flight = False
                self.busy_until = 0.0
                self.last_oa_time = time.time()
            elif (time.time() - self.jog_sent_at) > self.jog_reply_timeout:
                self.log.log("BRIDGE", "Jog OA; yanit zaman asimi, dongu serbest birakildi")
                self.jog_in_flight = False
                self.busy_until = 0.0
        if (not self.jog_in_flight) and (not self.rapid_in_flight) and (self.jog_pending is not None):
            pdx, pdy, _ = self.jog_pending
            self.jog_pending = None
            self._dispatch_live_jog(self.mpos[0] + pdx, self.mpos[1] + pdy)

    def _wait_live_jog_idle(self, max_wait=1.2):
        deadline = time.time() + max_wait
        self.jog_pending = None
        self.rapid_flush_at = 0.0
        while (self.jog_in_flight or self.rapid_in_flight) and time.time() < deadline:
            self._poll_jog_loop()
            if self.jog_in_flight or self.rapid_in_flight:
                time.sleep(0.01)
        self.jog_in_flight = False
        self.rapid_in_flight = False

    def sync_position_from_zund(self, timeout=0.45, log_sync=False):
        """Zund'den OA; (fiziksel) ve OC; (HP-GL) okuyup P0 ofsetini duserek self.mpos'u senkronlar."""
        if not getattr(self.backend, "live", False) or self.backend_error:
            return False
        if self.busy():
            return False
        self.last_oa_time = time.time()
        prev_quiet = getattr(self.backend, "quiet_rx", False)
        try:
            self.backend.quiet_rx = not log_sync
            if self.zund_origin is None:
                oa = self._query_xy("OA;", timeout=timeout)
                oc = self._query_xy("OC;", timeout=timeout)
                if not oa or not oc:
                    return False
                self.zund_origin = (oa[0] - oc[0], oa[1] - oc[1])
                ux, uy = oc[0], oc[1]
                self.log.log("BRIDGE", "Zund P0 ofseti tespit edildi: dX=%.2f dY=%.2f mm" % (
                    self.zund_origin[0] / self.scale, self.zund_origin[1] / self.scale))
            else:
                oa = self._query_xy("OA;", timeout=timeout)
                if not oa:
                    return False
                ux = oa[0] - self.zund_origin[0]
                uy = oa[1] - self.zund_origin[1]

            nx = ux / self.scale
            ny = uy / self.scale
            changed = (abs(nx - self.mpos[0]) > 0.05) or (abs(ny - self.mpos[1]) > 0.05)
            self.mpos[0] = nx
            self.mpos[1] = ny
            self.last_pt = (int(round(ux)), int(round(uy)))
            if log_sync or changed:
                self.log.log("BRIDGE", "Konum senkron -> MPos X=%.2f Y=%.2f mm" % (nx, ny))
            return True
        except Exception as e:
            self.log.log("BRIDGE", "OA/OC okunamadi: %s" % e)
            return False
        finally:
            self.backend.quiet_rx = prev_quiet

    # ---- durum raporu
    def busy(self):
        return self.jog_in_flight or self.rapid_in_flight or (not self.drained()) or time.time() < self.busy_until

    def status(self):
        st = self.state
        if st == "Idle" and self.busy():
            st = "Run"
        if st == "Hold":
            st = "Hold:0"
        o = self.offs()
        return "<%s|MPos:%.3f,%.3f,%.3f|FS:%d,0|WCO:%.3f,%.3f,%.3f>" % (
            st, self.mpos[0], self.mpos[1], self.mpos[2], int(self.feed), o[0], o[1], o[2])

    # ---- hareket
    def check_bounds(self, pts):
        x0, y0, x1, y1 = self.bounds
        for (x, y) in pts:
            if x < x0 - 1e-6 or x > x1 + 1e-6 or y < y0 - 1e-6 or y > y1 + 1e-6:
                return False
        return True

    def arc_points(self, start, end, ij, r, cw):
        sx, sy = start[0], start[1]
        ex, ey = end[0], end[1]
        if ij is not None:
            cx, cy = sx + ij[0], sy + ij[1]
        else:  # R kipi
            dx, dy = ex - sx, ey - sy
            d = math.hypot(dx, dy)
            if d < 1e-9 or abs(r) < d / 2.0 - 1e-6:
                raise GErr(33)
            h = math.sqrt(max(4.0 * r * r - d * d, 0.0)) / d   # GRBL ile ayni formul
            if cw:
                h = -h
            if r < 0:
                h = -h
            cx = sx + 0.5 * (dx - dy * h)
            cy = sy + 0.5 * (dy + dx * h)
        rad = math.hypot(sx - cx, sy - cy)
        if rad < 1e-9:
            raise GErr(33)
        a0 = math.atan2(sy - cy, sx - cx)
        a1 = math.atan2(ey - cy, ex - cx)
        sweep = a1 - a0
        if cw:
            if sweep >= -1e-9:
                sweep -= 2 * math.pi
        else:
            if sweep <= 1e-9:
                sweep += 2 * math.pi
        tol = max(self.cfg["arc_tolerance_mm"], 1e-4)
        step = 2.0 * math.acos(max(min(1.0 - tol / rad, 1.0), -1.0)) if rad > tol else math.pi / 4
        n = max(2, int(math.ceil(abs(sweep) / max(step, 1e-3))))
        pts = []
        for i in range(1, n + 1):
            a = a0 + sweep * i / n
            pts.append((cx + rad * math.cos(a), cy + rad * math.sin(a)))
        pts[-1] = (ex, ey)
        return pts

    def do_move(self, target, arc, rapid, jog):
        now = time.time()
        start = list(self.mpos)
        if jog and arc is None:
            # Jog sirasinda tablo sinirina dayaninca ALARM yerine sinira yumusak kirp
            x0, y0, x1, y1 = self.bounds
            target = [
                max(x0, min(x1, target[0])),
                max(y0, min(y1, target[1])),
                target[2],
            ]
            # Canli Zund: ardisik PU'lari Zund birlestirip beklemesin diye PU + OA; kapali dongu kullan
            if getattr(self.backend, "live", False) and (self.cfg.get("jog_flush_cmd") or "").strip():
                dx = target[0] - start[0]
                dy = target[1] - start[1]
                if abs(dx) <= 1e-6 and abs(dy) <= 1e-6:
                    return
                max_step = float(self.cfg.get("jog_boost_max_step_mm", 35.0)) if self.feed > 4000.0 \
                    else float(self.cfg.get("jog_max_step_mm", 10.0))
                self._poll_jog_loop()
                if self.jog_in_flight:
                    if self.jog_pending is None:
                        pdx, pdy = dx, dy
                    else:
                        pdx = self.jog_pending[0] + dx
                        pdy = self.jog_pending[1] + dy
                    mag = math.hypot(pdx, pdy)
                    if mag > max_step and mag > 1e-6:
                        scale = max_step / mag
                        pdx *= scale
                        pdy *= scale
                    self.jog_pending = [pdx, pdy, max_step]
                    self.last_jog_time = now
                else:
                    self._dispatch_live_jog(target[0], target[1])
                return
            # Kuru kip: tampon tasmasi olusmasin diye zaman tabanli on-yukleme siniri
            max_lead = float(self.cfg.get("max_jog_lead_s", 0.11))
            if max_lead > 0.0 and (self.jog_eta - now) > max_lead:
                self.last_jog_time = now
                return
        xy_pts = []
        if arc is not None:
            xy_pts = self.arc_points(start, target, arc["ij"], arc["r"], arc["cw"])
        elif abs(target[0] - start[0]) > 1e-6 or abs(target[1] - start[1]) > 1e-6:
            xy_pts = [(target[0], target[1])]
        if not self.check_bounds(xy_pts):
            self.state = "Alarm"
            self.log.log("ALARM", "hedef calisma alani disinda: %s" % (xy_pts[-1],))
            raise GErr(-2)
        # Z once
        if abs(target[2] - start[2]) > 1e-9:
            self.mpos[2] = target[2]
            if not jog:
                self.sync_pen_from_z(target[2] - self.offs()[2])
        down = self.pen_down and not rapid and not jog
        length = 0.0
        px, py = start[0], start[1]
        for (x, y) in xy_pts:
            self.emit_point(x, y, down)
            length += math.hypot(x - px, y - py)
            px, py = x, y
        if xy_pts:
            self.parked = False
            self.mpos[0], self.mpos[1] = xy_pts[-1]
        if jog:
            self.flush()
        if length > 0:
            if jog:
                jog_spd = float(self.cfg.get("jog_speed_mm_s", self.cfg["rapid_speed_mm_s"]))
                jog_spd = max(min(jog_spd, self.cfg["max_speed_mm_s"]), 1.0)
                self.jog_eta = max(now, self.jog_eta) + (length / jog_spd)
                self.last_jog_time = now
                self.jog_sync_at = 0.0
                # Jog sirasinda settle_ms (250 ms) ekleme - takilma ve OA bloklamasini onle
                self.busy_until = max(self.busy_until, self.jog_eta + 0.03)
            else:
                spd = self.cfg["rapid_speed_mm_s"] if (rapid or self.feed <= 0) else \
                    min(self.feed / 60.0, self.cfg["max_speed_mm_s"])
                spd = max(min(spd, self.cfg["max_speed_mm_s"]), 1.0)
                self.busy_until = max(now, self.busy_until) + length / spd + self.cfg["settle_ms"] / 1000.0
                # Tekil G0 (kamera hizalama vb.): 25 ms icinde kesim komutu (G1/PD) gelmezse OA; ile aninda yurut & varisi yakala
                if rapid and (not down) and getattr(self.backend, "live", False) and (self.cfg.get("jog_flush_cmd") or "").strip():
                    self.rapid_flush_at = now + 0.025
                    self.rapid_reply_timeout = max(1.5, length / 60.0 + 1.2)
                else:
                    self.rapid_flush_at = 0.0

    # ---- G-code satiri
    def clean(self, s):
        s = re.sub(r"\([^)]*\)", "", s).split(";")[0]
        return s.upper().replace(" ", "").replace("\t", "")

    def _execute_park(self, reason="G30"):
        """Vakumu kapatip bicagi kaldirir ve Zund yerel park komutunu (PK;) veya park_mpos hareketini calistirir."""
        self.flush()
        self.pen_down = False
        self.hp_pen = False
        end_x = int(round(self.mpos[0] * self.scale))
        end_y = int(round(self.mpos[1] * self.scale))
        self.put("PU%d,%d;" % (end_x, end_y))
        # PK; gelmeden ONCE vakumu mutlaka kapat (PK; sonrasi Zund HP-GL'yi duraklatir)
        if self.vacuum:
            for c in self.cfg.get("vacuum_off_cmds", []):
                if c:
                    self.put(c)
            self.vacuum = False
        park_cmd = (self.cfg.get("park_cmd") or "").strip()
        if park_cmd:
            for c in self.cfg.get("end_cmds", []):
                if c:
                    self.put(c)
                    if c.strip().upper().replace(" ", "").startswith("SP0"):
                        self.tool_engaged = False
            self.log.log("BRIDGE", "%s -> Zund yerel park (%s)" % (reason, park_cmd))
            self.put(park_cmd)
            self.parked = True
            self.last_pt = None
            self.spindle = False
            return
        # park_cmd bossa eski davranis: park_mpos koordinatina PU ile git
        park = self.cfg.get("park_mpos", [1400.0, None, None])
        tgt = list(self.mpos)
        if isinstance(park, (list, tuple)):
            if len(park) > 0 and park[0] is not None:
                tgt[0] = float(park[0])
            if len(park) > 1 and park[1] is not None:
                tgt[1] = float(park[1])
        b = self.bounds
        tgt[0] = max(b[0], min(b[2], tgt[0]))
        tgt[1] = max(b[1], min(b[3], tgt[1]))
        self.log.log("BRIDGE", "%s (PARK) -> X=%.1f Y=%.1f" % (reason, tgt[0], tgt[1]))
        self.do_move(tgt, None, True, False)
        self.flush()

    def exec_words(self, words, jog=False):
        f = 25.4 if self.inch else 1.0
        gs = [round(v, 1) for (l, v) in words if l == "G"]
        ms = [int(v) for (l, v) in words if l == "M"]
        vals = {}
        for (l, v) in words:
            if l not in "GMN":
                vals[l] = v
        rel = self.rel
        g53 = False
        park_cmd = False
        offset_cmd = None
        motion = self.motion
        for g in gs:
            gi = int(g)
            if g in (0, 1, 2, 3):
                motion = gi
            elif g == 4:
                pass
            elif g == 30:
                park_cmd = True
            elif g == 10:
                offset_cmd = "G10"
            elif g == 92:
                offset_cmd = "G92"
            elif g == 92.1 or g == 92.2:
                self.g92 = [0.0, 0.0, 0.0]
            elif g == 53:
                g53 = True
            elif gi in (54, 55, 56, 57, 58, 59) and g == gi:
                self.cur_sys = gi
            elif g == 20:
                self.inch = True
                f = 25.4
            elif g == 21:
                self.inch = False
                f = 1.0
            elif g == 90:
                rel = False
            elif g == 91:
                rel = True
            elif g in (18, 19):
                raise GErr(20)
            elif gi in IGNORED_G:
                pass
            else:
                raise GErr(20)
        if not jog:
            self.rel = rel
            self.motion = motion
        if "F" in vals:
            self.feed = vals["F"] * f
        for m in ms:
            if m in (3, 4):
                self.spindle = True
                if self.cfg["pen_mode"] == "m3":
                    self.pen_down = True
                    self.emit_pen(True)
            elif m == 5:
                self.spindle = False
                if self.cfg["pen_mode"] == "m3":
                    self.pen_down = False
                    self.emit_pen(False)
            elif m == 8:
                self.flush()
                self.parked = False
                self.vacuum = True
                for c in self.cfg.get("vacuum_on_cmds", []):
                    if c:
                        self.put(c)
            elif m == 9:
                self.flush()
                was_vac = self.vacuum
                self.vacuum = False
                # Park halindeyken vakum zaten kapandiysa Zund tamponuna gereksiz komut yigma
                if not (self.parked and not was_vac):
                    for c in self.cfg.get("vacuum_off_cmds", []):
                        if c:
                            self.put(c)
            elif m in (2, 30):
                self.flush()
                if self.parked:
                    # G30 ile vakum kapatilip PK; zaten gonderildiyse tekrar komut yigma
                    self.pen_down = False
                    self.spindle = False
                    self.hp_pen = False
                    self.last_pt = None
                elif self.cfg.get("park_on_end", True) and (self.cfg.get("park_cmd") or "").strip():
                    self._execute_park(reason="M%d" % m)
                else:
                    # Son kesim noktasinda koordinatli PU gondererek Zund'un bicagi kesin kaldirmasini sagla
                    end_x = int(round(self.mpos[0] * self.scale))
                    end_y = int(round(self.mpos[1] * self.scale))
                    self.put("PU%d,%d;" % (end_x, end_y))
                    if self.vacuum:
                        for c in self.cfg.get("vacuum_off_cmds", []):
                            if c:
                                self.put(c)
                        self.vacuum = False
                    for c in self.cfg["end_cmds"]:
                        self.put(c)
                        if c.strip().upper().replace(" ", "").startswith("SP0"):
                            self.tool_engaged = False
                    self.hp_pen = False
                    self.last_pt = None
                    self.pen_down = False
                    self.spindle = False
            elif m in IGNORED_M:
                pass
            else:
                raise GErr(20)
        axes = [a for a in "XYZ" if a in vals]
        if offset_cmd == "G10":
            L, P = int(vals.get("L", 0)), int(vals.get("P", 0))
            sysn = self.cur_sys if P == 0 else 53 + P
            if sysn not in self.sys or L not in (2, 20):
                raise GErr(20)
            for a in axes:
                i = "XYZ".index(a)
                if L == 2:
                    self.sys[sysn][i] = vals[a] * f
                else:
                    self.sys[sysn][i] = self.mpos[i] - self.g92[i] - vals[a] * f
            return
        if offset_cmd == "G92":
            for a in axes:
                i = "XYZ".index(a)
                self.g92[i] = self.mpos[i] - self.sys[self.cur_sys][i] - vals[a] * f
            return
        if park_cmd:
            self._execute_park(reason="G30")
            return
        if not axes:
            return
        off = self.offs()
        tgt = list(self.mpos)
        for a in axes:
            i = "XYZ".index(a)
            v = vals[a] * f
            if g53:
                tgt[i] = v
            elif rel:
                tgt[i] = self.mpos[i] + v
            else:
                tgt[i] = v + off[i]
        mm = 0 if jog else motion
        if jog:
            mm = 1
        if mm in (2, 3):
            if "I" not in vals and "J" not in vals and "R" not in vals:
                raise GErr(33)
            arc = {"ij": (vals.get("I", 0.0) * f, vals.get("J", 0.0) * f) if "R" not in vals else None,
                   "r": vals.get("R", 0.0) * f, "cw": mm == 2}
            self.do_move(tgt, arc, False, False)
        else:
            self.do_move(tgt, None, mm == 0, jog)

    def handle_system(self, line):
        u = line.strip().upper()
        if u == "$I":
            return ["[VER:1.1f.zund-bridge:]", "[OPT:V,15,128]", "ok"]
        if u == "$$":
            b = self.bounds
            s = ["$10=1", "$13=0", "$20=0", "$21=0", "$22=0", "$30=1000", "$32=0",
                 "$100=%.3f" % self.scale, "$101=%.3f" % self.scale, "$102=%.3f" % self.scale,
                 "$110=6000", "$111=6000", "$112=1000", "$120=100", "$121=100", "$122=50",
                 "$130=%.3f" % (b[2] - b[0]), "$131=%.3f" % (b[3] - b[1]), "$132=50.000"]
            return s + ["ok"]
        if u == "$G":
            return ["[GC:G%d G%d G17 G%d G%d G94 M%d M%d T0 F%d S0]" % (
                self.motion, self.cur_sys, 20 if self.inch else 21, 91 if self.rel else 90,
                3 if self.spindle else 5, 8 if self.vacuum else 9, int(self.feed)), "ok"]
        if u == "$#":
            out = ["[G%d:%.3f,%.3f,%.3f]" % (k, v[0], v[1], v[2]) for k, v in sorted(self.sys.items())]
            out += ["[G28:0.000,0.000,0.000]", "[G30:0.000,0.000,0.000]",
                    "[G92:%.3f,%.3f,%.3f]" % tuple(self.g92), "[TLO:0.000]",
                    "[PRB:0.000,0.000,0.000:0]", "ok"]
            return out
        if u == "$X":
            self.state = "Idle"
            self.sync_position_from_zund(log_sync=True)
            return ["[MSG:Caution: Unlocked]", "ok"]
        if u == "$H":
            if not self.sync_position_from_zund(log_sync=True):
                self.mpos = list(self.cfg["home_mpos"])
                self.log.log("BRIDGE", "$H: OA; alinamadi, konum %s varsayildi" % self.mpos)
            return ["ok"]
        if u in ("$C", "$#"):
            return ["ok"]
        if re.match(r"^\$\d+=", u):
            return ["ok"]
        if u.startswith("$J="):
            if self.state == "Alarm":
                raise GErr(9)
            self.exec_words([(l, float(v)) for (l, v) in WORD.findall(self.clean(u[3:]))], jog=True)
            return ["ok"]
        return ["ok"]

    def handle_line(self, raw):
        self.log.log("GRBL-P->", raw)
        raw = raw.strip()
        if not raw:
            return
        try:
            if raw.startswith("$"):
                if (not raw.upper().startswith("$J=")) and (self.jog_in_flight or self.rapid_in_flight):
                    self._wait_live_jog_idle()
                elif raw.upper().startswith("$J=") and self.rapid_in_flight:
                    self._wait_live_jog_idle()
                for r in self.handle_system(raw):
                    self.reply(r)
                return
            if self.jog_in_flight or self.rapid_in_flight:
                self._wait_live_jog_idle()
            self.rapid_flush_at = 0.0
            if self.state == "Alarm":
                raise GErr(9)
            words = [(l, float(v)) for (l, v) in WORD.findall(self.clean(raw))]
            self.exec_words(words)
            self.reply("ok")
        except GErr as e:
            if e.code == -2:
                self.reply("ALARM:2")
                self.reply("error:9")
            else:
                self.reply("error:%d" % e.code)
        except Exception as e:  # beklenmeyen: guvenli tarafta kal
            self.log.log("HATA", "satir islenemedi (%s): %s" % (e, raw))
            self.reply("error:20")

    def reply(self, text):
        self.log.log("->GRBL-P", text)
        self.front.send(text + "\r\n")

    # ---- gercek zamanli komutlar
    def realtime(self, kind):
        if kind == "status":
            self.front.send(self.status() + "\r\n")
        elif kind == "hold":
            if self.state == "Idle":
                self.state = "Hold"
            self.log.log("BRIDGE", "! (hold): kuyruktaki satirlar durduruldu. Zund'un kendi tamponu DURDURULAMAZ.")
        elif kind == "resume":
            if self.state == "Hold":
                self.state = "Idle"
        elif kind in ("reset", "jogcancel"):
            self.lines.clear()
            dropped = self.drain_queue()
            self.pts = []
            if kind == "reset":
                if self.vacuum:
                    for c in self.cfg.get("vacuum_off_cmds", []):
                        if c:
                            self.put(c)
                    self.vacuum = False
                for c in self.cfg["abort_cmds"]:
                    self.put(c)
                self.hp_pen = False
                self.last_pt = None
                self.pen_down = False
                al = self.state == "Alarm"
                self.reset_state()
                self.state = "Alarm" if al else "Idle"
                self.front.send("\r\n" + self.cfg["grbl_banner"] + "\r\n")
            else:
                now = time.time()
                self.jog_pending = None
                self.rapid_flush_at = 0.0
                if dropped > 0:
                    self.jog_in_flight = False
                    self.rapid_in_flight = False
                self.jog_eta = 0.0
                self.busy_until = 0.0
                self.last_jog_time = now
                self.last_oa_time = now
                for c in self.cfg.get("jog_cancel_cmds", []):
                    if c:
                        self.put(c)
                # Eger canli jog OA; zaten ucustaysa o gercek konumu guncelleyecek; degilse 200 ms sonra senkronla
                if not self.jog_in_flight:
                    self.jog_sync_at = now + 0.20

    def drain_queue(self):
        n = 0
        try:
            while True:
                self.out_q.get_nowait()
                self.out_q.task_done()
                n += 1
        except queue.Empty:
            pass
        return n

    # ---- ana dongu
    def serve(self, front, stop_event=None):
        self.front = front
        self.client_connected = True
        try:
            self.sync_position_from_zund(log_sync=True)
            front.send("\r\n" + self.cfg["grbl_banner"] + "\r\n")
            self.log.log("BRIDGE", "GRBL-Plotter baglandi")
            oa_interval = float(self.cfg.get("oa_poll_s", 1.5))
            while stop_event is None or not stop_event.is_set():
                data = front.recv()
                if data is None:
                    self.log.log("BRIDGE", "GRBL-Plotter baglantisi koptu")
                    self.lines.clear()
                    self.flush()
                    return
                for b in data:
                    if b in REALTIME:
                        self.realtime(REALTIME[b])
                    elif b >= 0x80:
                        pass
                    elif b in (10, 13):
                        if self.buf:
                            self.lines.append(self.buf.decode("ascii", "ignore"))
                            self.buf = bytearray()
                    else:
                        self.buf.append(b)
                n = 0
                while self.lines and self.state != "Hold" and self.out_q.qsize() < self.cfg["max_queue"] and n < 20:
                    self.handle_line(self.lines.popleft())
                    n += 1
                self._poll_jog_loop()
                if (not self.lines) and (not self.jog_in_flight) and (not self.rapid_in_flight):
                    self.flush()
                    now = time.time()
                    if self.rapid_flush_at > 0.0 and now >= self.rapid_flush_at:
                        self.rapid_flush_at = 0.0
                        flush_cmd = (self.cfg.get("jog_flush_cmd") or "").strip()
                        if flush_cmd and getattr(self.backend, "live", False):
                            self.backend.clear_rx()
                            self.put(flush_cmd)
                            self.rapid_in_flight = True
                            self.rapid_sent_at = now
                    elif self.jog_sync_at > 0.0 and now >= self.jog_sync_at and not self.busy():
                        self.jog_sync_at = 0.0
                        self.sync_position_from_zund(log_sync=False)
                    elif (oa_interval > 0 and not self.busy()
                          and (now - self.last_jog_time) >= 0.40
                          and (now - self.last_oa_time) >= oa_interval):
                        self.sync_position_from_zund(log_sync=False)
        finally:
            self.client_connected = False


def load_cfg(path, args):
    cfg = dict(DEFAULT_CFG)
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            cfg.update({k: v for k, v in json.load(fh).items() if not k.startswith("_")})
    if args.baud:
        cfg["baud"] = args.baud
    if args.flow:
        cfg["flow"] = args.flow
    return cfg


def main():
    ap = argparse.ArgumentParser(description="GRBL-Plotter -> Zund HP-GL koprusu (varsayilan: KURU CALISTIRMA)")
    ap.add_argument("--config", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json"))
    ap.add_argument("--live", action="store_true", help="Zund'e GERCEKTEN gonder")
    ap.add_argument("--yes", action="store_true", help="--live onay sorusunu atla")
    ap.add_argument("--zund-serial", metavar="COMx")
    ap.add_argument("--zund-tcp", metavar="HOST:PORT")
    ap.add_argument("--baud", type=int)
    ap.add_argument("--flow", choices=["rtscts", "xonxoff", "none"])
    ap.add_argument("--front-host", default="127.0.0.1")
    ap.add_argument("--front-port", type=int, default=8100)
    ap.add_argument("--front-com", metavar="COMx", help="TCP yerine sanal seri port (com0com)")
    ap.add_argument("--front-baud", type=int, default=115200)
    ap.add_argument("--send", action="append", metavar="CMD", help="Zund'e tek komut gonder, yaniti dinle, cik")
    ap.add_argument("--outdir", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs"))
    ap.add_argument("--list-ports", action="store_true")
    args = ap.parse_args()

    if args.list_ports:
        try:
            from serial.tools import list_ports
            for p in list_ports.comports():
                print(p.device, "-", p.description)
        except ImportError:
            print("pip install pyserial")
        return

    cfg = load_cfg(args.config, args)
    logger = Logger(args.outdir)

    backend = NullBackend()
    if args.live:
        if not (args.zund_serial or args.zund_tcp):
            sys.exit("--live icin --zund-serial COMx veya --zund-tcp HOST:PORT gerekli")
        b = cfg["bounds"]
        print("\n=== CANLI KIP ===")
        print("Hedef : %s" % (args.zund_serial and "%s @ %d baud, akis=%s" % (args.zund_serial, cfg["baud"], cfg["flow"]) or args.zund_tcp))
        print("Alan  : X %.0f..%.0f  Y %.0f..%.0f mm | olcek %.1f/mm" % (b[0], b[2], b[1], b[3], cfg["scale"]))
        print("Baslangic komutlari:", cfg["init_cmds"], "| bitis:", cfg["end_cmds"])
        print("Bicak/kalem sokulu, tabla bos, acil durdurma elinizde mi?")
        if not args.yes and input("Devam icin YES yazin: ").strip() != "YES":
            sys.exit("iptal")
        backend = SerialBackend(args.zund_serial, cfg["baud"], cfg["flow"], logger) if args.zund_serial \
            else TcpBackend(args.zund_tcp, logger)
        logger.log("BRIDGE", "Zund arka yuzu acildi")

    if args.send:
        if not args.live:
            sys.exit("--send icin --live gerekli")
        for c in args.send:
            logger.log("ZUND->", c)
            backend.write(c + cfg["eol"])
        time.sleep(3)
        backend.close()
        return

    bridge = Bridge(cfg, backend, logger)
    if args.live:
        for c in cfg["init_cmds"]:
            if c:
                bridge.put(c)
        if cfg.get("speed_cmd"):
            bridge.put(cfg["speed_cmd"].format(speed=cfg["max_speed_mm_s"]))
        bridge.out_q.join()
        bridge.sync_position_from_zund(log_sync=True)
    else:
        logger.log("BRIDGE", "KURU CALISTIRMA: Zund'e hicbir sey gonderilmiyor. HP-GL dosyasi: %s" % logger.hpgl_path)

    if args.front_com:
        front = SerialFront(args.front_com, args.front_baud)
        logger.log("BRIDGE", "GRBL-Plotter icin sanal port: %s" % args.front_com)
    else:
        front = TcpFront(args.front_host, args.front_port)
        logger.log("BRIDGE", "GRBL-Plotter'i bekliyor: %s:%d (Ethernet kullan)" % (args.front_host, args.front_port))
    try:
        while True:
            front.accept()
            bridge.serve(front)
            front.drop()
    except KeyboardInterrupt:
        pass
    finally:
        if args.live:
            bridge.flush()
            for c in cfg["abort_cmds"]:
                bridge.put(c)
            time.sleep(0.5)
        bridge.alive = False
        backend.close()
        logger.log("BRIDGE", "kapatildi")


if __name__ == "__main__":
    main()
