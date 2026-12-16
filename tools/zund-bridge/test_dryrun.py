#!/usr/bin/env python3
"""Koprunun kuru calistirma kipini GRBL-Plotter'a benzer bir istemciyle dener.
Zund / seri port gerekmez:  python test_dryrun.py
"""
import os
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = 8199
outdir = tempfile.mkdtemp(prefix="zundtest_")
proc = subprocess.Popen([sys.executable, os.path.join(HERE, "zund_bridge.py"),
                         "--front-port", str(PORT), "--outdir", outdir],
                        stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
time.sleep(1.0)
s = socket.create_connection(("127.0.0.1", PORT), timeout=3)
s.settimeout(0.3)


def talk(text, wait=0.4):
    s.sendall(text.encode())
    time.sleep(wait)
    data = b""
    try:
        while True:
            d = s.recv(4096)
            if not d:
                break
            data += d
    except socket.timeout:
        pass
    print(">>", repr(text))
    print(data.decode().replace("\r\n", "\n").rstrip())
    print()
    return data.decode()


talk("")                                   # banner
talk("$I\n$G\n$#\n")
talk("?")
talk("G10 L20 P0 X0 Y0 Z0\n?")             # sifirlama: hareket etmemeli
talk("G21 G90\nG0 Z5\nG0 X10.5 Y20\nG1 Z-1 F600\nG1 X50 Y20\nG1 Z5\n")
talk("G0 X20 Y20\nG1 Z-1\nG2 X30 Y20 I5 J0\nG1 Z5\nM5\n", wait=0.6)   # yariCEMBER
talk("$J=G91 G21 X5 F1000\n?")             # jog GORELI olmali (X10.5 degil)
talk("G0 X9999 Y0\n?")                      # sinir disi -> alarm
talk("$X\n?")
talk("G1 X30 Y30\n!?\n")                    # hold
talk("~\nM30\n", wait=1.0)
s.close()
time.sleep(0.3)
proc.terminate()
proc.wait(timeout=5)
for f in os.listdir(outdir):
    if f.endswith(".hpgl"):
        print("==== URETILEN HP-GL ====")
        print(open(os.path.join(outdir, f)).read())
