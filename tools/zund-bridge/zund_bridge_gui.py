#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Zund HP-GL Koprusu — Basit Masaustu Arayuzu (Tkinter + PyInstaller EXE).

Ozellikler:
  - Onay sorusu (YES) olmadan dogrudan baslar.
  - "Makineye Bagli (Canli)" / "Makineye Bagli Degil (Kuru Test)" secimi.
  - COM portunu otomatik tespit eder (USB-Seri / onceki port); edilemezse listeden secilir.
  - config.json ve logs/ klasoru EXE'nin yaninda tutulur.
"""

import json
import os
import queue
import shutil
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk

import zund_bridge as zb

USB_SERIAL_HINTS = (
    "ftdi", "prolific", "ch340", "ch341", "cp210", "usb serial",
    "usb-serial", "usb to serial", "rs232", "rs-232", "uart", "silicon labs",
)


def get_app_dir():
    """EXE olarak calisiyorsa EXE'nin klasorunu, script ise betigin klasorunu dondurur."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def get_bundle_dir():
    """PyInstaller paket ici kaynak klasoru."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return sys._MEIPASS
    return os.path.dirname(os.path.abspath(__file__))


def ensure_config_file(app_dir):
    cfg_path = os.path.join(app_dir, "config.json")
    if not os.path.exists(cfg_path):
        bundled = os.path.join(get_bundle_dir(), "config.json")
        if os.path.exists(bundled):
            try:
                shutil.copyfile(bundled, cfg_path)
            except Exception:
                return bundled
    return cfg_path


def load_config_dict(cfg_path):
    cfg = dict(zb.DEFAULT_CFG)
    if cfg_path and os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as fh:
                cfg.update({k: v for k, v in json.load(fh).items() if not k.startswith("_")})
        except Exception:
            pass
    return cfg


def load_gui_state(app_dir):
    p = os.path.join(app_dir, "gui_state.json")
    if os.path.exists(p):
        try:
            with open(p, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            pass
    return {}


def save_gui_state(app_dir, data):
    p = os.path.join(app_dir, "gui_state.json")
    try:
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
    except Exception:
        pass


def scan_com_ports():
    """Sistemdeki COM portlarini [(device, description, score), ...] olarak dondurur."""
    try:
        from serial.tools import list_ports
        ports = list(list_ports.comports())
    except Exception:
        return []

    items = []
    for p in ports:
        desc = (p.description or "").strip()
        hwid = (getattr(p, "hwid", "") or "").lower()
        low = (desc + " " + hwid).lower()
        score = 0
        if any(h in low for h in USB_SERIAL_HINTS):
            score += 10
        if "bluetooth" in low or "intel(r) active management" in low:
            score -= 20
        items.append((p.device, desc or p.device, score))
    items.sort(key=lambda x: (-x[2], x[0]))
    return items


def pick_best_port(ports, preferred_port=""):
    """En uygun COM portunu secer. (device, auto_detected_bool, reason)"""
    if not ports:
        return ("", False, "COM portu bulunamadı")
    if preferred_port:
        for dev, desc, _ in ports:
            if dev.upper() == preferred_port.upper():
                return (dev, True, "Kayıtlı port bulundu (%s)" % dev)
    usb_hits = [p for p in ports if p[2] > 0]
    if len(usb_hits) == 1:
        return (usb_hits[0][0], True, "Otomatik tespit edildi (%s)" % usb_hits[0][0])
    non_bt = [p for p in ports if p[2] >= 0]
    if len(non_bt) == 1:
        return (non_bt[0][0], True, "Tek port tespit edildi (%s)" % non_bt[0][0])
    if len(usb_hits) > 1:
        return (usb_hits[0][0], False, "Birden fazla seri port var — kontrol edin")
    return (ports[0][0], False, "Otomatik ayırt edilemedi — port seçin")


class BridgeRunner(object):
    """Arka planda Zund koprusunu yonetir; temiz baslat/durdur destekler."""

    def __init__(self, app_dir, on_log, on_status):
        self.app_dir = app_dir
        self.on_log = on_log
        self.on_status = on_status
        self._lock = threading.Lock()
        self._stop_event = None
        self._thread = None
        self._front = None
        self._backend = None
        self._bridge = None
        self._logger = None
        self.running = False
        self.live_mode = False
        self.port_name = ""
        self.last_error = ""

    def start(self, live_mode, port_name, host="127.0.0.1", port=8100):
        self.stop()
        with self._lock:
            self.last_error = ""
            self.live_mode = bool(live_mode)
            self.port_name = (port_name or "").strip()
            cfg_path = ensure_config_file(self.app_dir)
            cfg = load_config_dict(cfg_path)
            outdir = os.path.join(self.app_dir, "logs")
            logger = zb.Logger(outdir, on_log=self.on_log)
            self._logger = logger

            backend = zb.NullBackend()
            if self.live_mode:
                if not self.port_name:
                    self.last_error = "COM portu seçilmedi"
                    logger.log("HATA", self.last_error)
                    logger.close()
                    self._logger = None
                    self.on_status()
                    return False
                try:
                    backend = zb.SerialBackend(self.port_name, cfg["baud"], cfg["flow"], logger)
                    logger.log("BRIDGE", "Zund seri port acildi: %s (%d baud, %s)" % (
                        self.port_name, cfg["baud"], cfg["flow"]))
                except Exception as e:
                    self.last_error = "%s açılamadı: %s" % (self.port_name, e)
                    logger.log("HATA", self.last_error)
                    logger.close()
                    self._logger = None
                    self.on_status()
                    return False

            try:
                front = zb.TcpFront(host, port)
            except Exception as e:
                self.last_error = "TCP %s:%d dinlenemedi: %s" % (host, port, e)
                logger.log("HATA", self.last_error)
                backend.close()
                logger.close()
                self._logger = None
                self.on_status()
                return False

            bridge = zb.Bridge(cfg, backend, logger)
            if self.live_mode:
                for c in cfg.get("init_cmds", []):
                    if c:
                        bridge.put(c)
                if cfg.get("speed_cmd"):
                    bridge.put(cfg["speed_cmd"].format(speed=cfg["max_speed_mm_s"]))
                bridge.out_q.join()
                bridge.sync_position_from_zund(log_sync=True)
            else:
                logger.log("BRIDGE", "KURU TEST: Makineye komut gonderilmiyor (127.0.0.1:%d)" % port)

            logger.log("BRIDGE", "GRBL-Plotter bekleniyor -> %s:%d" % (host, port))

            stop_event = threading.Event()
            self._stop_event = stop_event
            self._backend = backend
            self._front = front
            self._bridge = bridge
            self.running = True

            t = threading.Thread(
                target=self._loop,
                args=(bridge, front, backend, logger, cfg, self.live_mode, stop_event),
                daemon=True,
            )
            self._thread = t
            t.start()
        self.on_status()
        return True

    def _loop(self, bridge, front, backend, logger, cfg, live_mode, stop_event):
        try:
            while not stop_event.is_set():
                if not front.accept(stop_event=stop_event):
                    break
                self.on_status()
                bridge.serve(front, stop_event=stop_event)
                front.drop()
                self.on_status()
        finally:
            if live_mode:
                try:
                    bridge.flush()
                    for c in cfg.get("abort_cmds", []):
                        if c:
                            bridge.put(c)
                    time.sleep(0.2)
                except Exception:
                    pass
            bridge.alive = False
            front.close()
            backend.close()
            logger.log("BRIDGE", "Kopru durduruldu")
            logger.close()
            with self._lock:
                if self._bridge is bridge:
                    self.running = False
                    self._bridge = None
                    self._front = None
                    self._backend = None
                    self._logger = None
            self.on_status()

    def stop(self):
        with self._lock:
            ev = self._stop_event
            front = self._front
            thread = self._thread
        if ev is not None:
            ev.set()
        if front is not None:
            front.close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.5)
        with self._lock:
            self.running = False
            self._stop_event = None
            self._thread = None

    def snapshot(self):
        with self._lock:
            b = self._bridge
            return {
                "running": self.running,
                "live": self.live_mode,
                "port": self.port_name,
                "error": self.last_error,
                "client": bool(b and b.client_connected),
                "mpos": list(b.mpos) if b else [0.0, 0.0, 0.0],
                "vacuum": bool(b and b.vacuum),
                "backend_error": bool(b and b.backend_error),
            }


class ZundBridgeApp(object):
    def __init__(self, root):
        self.root = root
        self.app_dir = get_app_dir()
        self.state_cfg = load_gui_state(self.app_dir)
        self.log_queue = queue.Queue()
        self.port_list = []
        self.port_label_to_dev = {}
        self._suppress_events = True

        self.root.title("Zünd HP-GL Köprüsü")
        self.root.geometry("580x500")
        self.root.minsize(520, 420)
        self.root.configure(bg="#f4f5f7")

        self.runner = BridgeRunner(
            self.app_dir,
            on_log=self._enqueue_log,
            on_status=self._schedule_status_refresh,
        )

        self._build_ui()
        self._refresh_ports(initial=True)
        self._suppress_events = False

        # Onay beklemeden otomatik baslat
        self._apply_mode_and_start()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_ui()

    def _build_ui(self):
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except Exception:
            pass

        pad = {"padx": 12, "pady": 6}

        # Ust baslik
        hdr = tk.Frame(self.root, bg="#1e293b", height=48)
        hdr.pack(fill="x")
        hdr.pack_propagate(False)
        tk.Label(
            hdr, text="Zünd HP-GL Köprüsü", fg="#ffffff", bg="#1e293b",
            font=("Segoe UI", 12, "bold"),
        ).pack(side="left", padx=14)
        self.lbl_run_badge = tk.Label(
            hdr, text="● BAŞLATILIYOR", fg="#fbbf24", bg="#1e293b",
            font=("Segoe UI", 9, "bold"),
        )
        self.lbl_run_badge.pack(side="right", padx=14)

        # Mod secimi (Makineye Bagli / Bagli Degil)
        mode_card = tk.LabelFrame(
            self.root, text=" Çalışma Modu ", bg="#ffffff", fg="#334155",
            font=("Segoe UI", 9, "bold"), padx=10, pady=8,
        )
        mode_card.pack(fill="x", **pad)

        self.mode_var = tk.StringVar(value="live")
        rb_row = tk.Frame(mode_card, bg="#ffffff")
        rb_row.pack(fill="x")

        self.rb_live = tk.Radiobutton(
            rb_row, text="Makineye Bağlı (Canlı — Zünd)",
            variable=self.mode_var, value="live", command=self._on_mode_changed,
            bg="#ffffff", activebackground="#ffffff", font=("Segoe UI", 10, "bold"),
            fg="#15803d", selectcolor="#ffffff", cursor="hand2",
        )
        self.rb_live.pack(side="left", padx=(0, 18))

        self.rb_dry = tk.Radiobutton(
            rb_row, text="Makineye Bağlı Değil (Kuru Test)",
            variable=self.mode_var, value="dry", command=self._on_mode_changed,
            bg="#ffffff", activebackground="#ffffff", font=("Segoe UI", 10),
            fg="#475569", selectcolor="#ffffff", cursor="hand2",
        )
        self.rb_dry.pack(side="left")

        # COM Port satiri
        port_row = tk.Frame(mode_card, bg="#ffffff")
        port_row.pack(fill="x", pady=(8, 0))
        tk.Label(
            port_row, text="COM Port:", bg="#ffffff", fg="#334155",
            font=("Segoe UI", 9, "bold"),
        ).pack(side="left")

        self.port_var = tk.StringVar()
        self.port_combo = ttk.Combobox(
            port_row, textvariable=self.port_var, state="readonly", width=36,
        )
        self.port_combo.pack(side="left", padx=(8, 6), fill="x", expand=True)
        self.port_combo.bind("<<ComboboxSelected>>", self._on_port_selected)

        self.btn_refresh = ttk.Button(
            port_row, text="↻ Yenile", width=9, command=self._on_refresh_ports,
        )
        self.btn_refresh.pack(side="left")

        self.lbl_port_hint = tk.Label(
            mode_card, text="", bg="#ffffff", fg="#64748b",
            font=("Segoe UI", 9), anchor="w",
        )
        self.lbl_port_hint.pack(fill="x", pady=(4, 0))

        # Durum ozet karti
        stat_card = tk.Frame(self.root, bg="#ffffff", bd=1, relief="solid")
        stat_card.pack(fill="x", padx=12, pady=(2, 6))

        def make_stat(parent, title):
            box = tk.Frame(parent, bg="#ffffff", padx=10, pady=6)
            box.pack(side="left", fill="both", expand=True)
            tk.Label(box, text=title, bg="#ffffff", fg="#64748b", font=("Segoe UI", 8)).pack(anchor="w")
            val = tk.Label(box, text="—", bg="#ffffff", fg="#0f172a", font=("Segoe UI", 10, "bold"))
            val.pack(anchor="w")
            return val

        self.lbl_zund_stat = make_stat(stat_card, "ZÜND MAKİNESİ")
        self.lbl_grbl_stat = make_stat(stat_card, "GRBL-PLOTTER (127.0.0.1:8100)")
        self.lbl_pos_stat = make_stat(stat_card, "KONUM / VAKUM")

        # Kontrol butonlari
        btn_row = tk.Frame(self.root, bg="#f4f5f7")
        btn_row.pack(fill="x", padx=12, pady=(0, 6))

        self.btn_restart = ttk.Button(
            btn_row, text="▶ Başlat / Yeniden Bağlan", command=self._apply_mode_and_start,
        )
        self.btn_restart.pack(side="left", padx=(0, 6))

        self.btn_stop = ttk.Button(btn_row, text="■ Durdur", command=self._on_stop)
        self.btn_stop.pack(side="left", padx=(0, 6))

        ttk.Button(btn_row, text="📂 Log Klasörü", command=self._open_logs).pack(side="right")
        ttk.Button(btn_row, text="Temizle", command=self._clear_log).pack(side="right", padx=(0, 6))

        # Canli log kutusu
        log_frame = tk.Frame(self.root, bg="#0f172a", bd=1, relief="solid")
        log_frame.pack(fill="both", expand=True, padx=12, pady=(0, 12))

        self.log_text = tk.Text(
            log_frame, bg="#0f172a", fg="#e2e8f0", insertbackground="#e2e8f0",
            font=("Consolas", 9), wrap="none", state="disabled", bd=0, padx=6, pady=6,
        )
        yscroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=yscroll.set)
        yscroll.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)

    def _refresh_ports(self, initial=False):
        ports = scan_com_ports()
        self.port_list = ports
        self.port_label_to_dev = {}
        labels = []
        for dev, desc, _ in ports:
            lbl = dev if desc == dev else ("%s — %s" % (dev, desc))
            labels.append(lbl)
            self.port_label_to_dev[lbl] = dev

        self.port_combo["values"] = labels

        preferred = self.state_cfg.get("port", "") or (self._selected_port() if not initial else "")
        chosen_dev, auto_ok, hint = pick_best_port(ports, preferred_port=preferred)

        if chosen_dev:
            for lbl, dev in self.port_label_to_dev.items():
                if dev == chosen_dev:
                    self.port_var.set(lbl)
                    break
        else:
            self.port_var.set("")

        self.lbl_port_hint.configure(
            text=hint,
            fg="#15803d" if auto_ok else ("#b45309" if ports else "#dc2626"),
        )

        if initial:
            saved_live = self.state_cfg.get("live", None)
            if saved_live is False:
                self.mode_var.set("dry")
            elif chosen_dev:
                self.mode_var.set("live")
            else:
                self.mode_var.set("dry")
        self._update_port_widget_state()

    def _selected_port(self):
        lbl = self.port_var.get()
        if lbl in self.port_label_to_dev:
            return self.port_label_to_dev[lbl]
        return (lbl.split("—")[0] if lbl else "").strip()

    def _update_port_widget_state(self):
        live = (self.mode_var.get() == "live")
        self.port_combo.configure(state="readonly" if live else "disabled")

    def _on_refresh_ports(self):
        was_live = (self.mode_var.get() == "live")
        prev_port = self._selected_port()
        self._refresh_ports(initial=False)
        new_port = self._selected_port()
        if was_live and new_port and (not self.runner.running or new_port != prev_port):
            self._apply_mode_and_start()

    def _on_mode_changed(self):
        if self._suppress_events:
            return
        self._update_port_widget_state()
        self._apply_mode_and_start()

    def _on_port_selected(self, _event=None):
        if self._suppress_events:
            return
        if self.mode_var.get() == "live":
            self._apply_mode_and_start()

    def _apply_mode_and_start(self):
        live = (self.mode_var.get() == "live")
        port = self._selected_port()
        save_gui_state(self.app_dir, {"live": live, "port": port})
        self.runner.start(live_mode=live, port_name=port)
        self._render_status()

    def _on_stop(self):
        self.runner.stop()
        self._render_status()

    def _enqueue_log(self, line):
        self.log_queue.put(line)

    def _schedule_status_refresh(self):
        # _poll_ui zaten 200 ms'de bir guncelliyor; ekstra thread-safe isaret gerekmez
        pass

    def _render_status(self):
        snap = self.runner.snapshot()
        if snap["running"]:
            if snap["live"]:
                self.lbl_run_badge.configure(text="● CANLI ÇALIŞIYOR", fg="#4ade80")
                if snap["backend_error"]:
                    self.lbl_zund_stat.configure(text="Yazma Hatası!", fg="#dc2626")
                else:
                    self.lbl_zund_stat.configure(text="Bağlı (%s)" % snap["port"], fg="#15803d")
            else:
                self.lbl_run_badge.configure(text="● KURU TEST", fg="#38bdf8")
                self.lbl_zund_stat.configure(text="Bağlı Değil (Test)", fg="#475569")

            if snap["client"]:
                self.lbl_grbl_stat.configure(text="Bağlı ✓", fg="#15803d")
            else:
                self.lbl_grbl_stat.configure(text="Bağlantı Bekleniyor…", fg="#b45309")

            mx, my = snap["mpos"][0], snap["mpos"][1]
            vac = "AÇIK" if snap["vacuum"] else "kapalı"
            self.lbl_pos_stat.configure(text="X:%.1f Y:%.1f · V:%s" % (mx, my, vac), fg="#0f172a")
        else:
            self.lbl_run_badge.configure(text="○ DURDU", fg="#f87171")
            if snap["error"]:
                self.lbl_zund_stat.configure(text=snap["error"][:30], fg="#dc2626")
            else:
                self.lbl_zund_stat.configure(text="Durduruldu", fg="#64748b")
            self.lbl_grbl_stat.configure(text="Kapalı", fg="#64748b")
            self.lbl_pos_stat.configure(text="—", fg="#64748b")

    def _poll_ui(self):
        lines = []
        try:
            while len(lines) < 80:
                lines.append(self.log_queue.get_nowait())
        except queue.Empty:
            pass

        if lines:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", "\n".join(lines) + "\n")
            total_lines = int(self.log_text.index("end-1c").split(".")[0])
            if total_lines > 400:
                self.log_text.delete("1.0", "%d.0" % (total_lines - 400))
            self.log_text.see("end")
            self.log_text.configure(state="disabled")

        self._render_status()
        self.root.after(200, self._poll_ui)

    def _clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _open_logs(self):
        outdir = os.path.join(self.app_dir, "logs")
        os.makedirs(outdir, exist_ok=True)
        try:
            os.startfile(outdir)
        except Exception:
            pass

    def _on_close(self):
        self.runner.stop()
        self.root.destroy()


def main():
    root = tk.Tk()
    ZundBridgeApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
