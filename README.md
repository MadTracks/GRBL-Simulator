> This project is derived from [grblHAL/Simulator](https://github.com/grblHAL/Simulator) (GPL v3, see COPYING).
> It has been modified for use with GRBL-Plotter: `viz/`, `tools/`, `Baslat-*.bat`, `OPTIMIZATION_PLAN.md`.

# grblHAL SIM 

## What can you do with grblHAL Sim? 

 - Simply check out how grblHAL works without needing a microcontroller.
 - Visualize a g-code program by having the simulator parse and execute to a GUI. Fluctuations in feed rates by the acceleration planner can be viewed as well.
 - A powerful debugging tool for development.
 - The microcontroller peripherals are emulated using structs and functions. These could be written to do whatever you need. For example, output simulated step pulses over time and examine its performance.
 
 ## How do you compile grblHAL Sim?

Use the [Web Builder](https://svn.io-engineering.com:8443/?driver=Simulator) for x86 Linux or Windows, or follow these instructions:

Clone this repositoriy 

```
$ git clone --recurse-submodules <url> 
```  

Create a build directory

```
$ cd Simulator
$ mkdir build 
```

Run cmake and create the binaries
```
$ cd build
$ cmake ..
$ make
```

 ## Debugging on LINUX
 On Linux, hook it to a fake serial port (/dev/ttygrblHAL) and use it to test your grblHAL interface software:

 ``` 
 socat PTY,raw,link=/dev/ttyGRBL,echo=0,group-late=dialout,mode=660 "EXEC:'./grblHAL_sim -n -s step.out -b block.out',pty,raw,echo=0" 
 ```

 After this command, the simulator is running and has a serial connection to `/dev/ttyGRBL`. 

 With [Minicom](https://wiki.emacinc.com/wiki/Getting_Started_With_Minicom) you can read and write to the serial connection. Let's take a closer look.

First start minicom with 
```
$ minicom -s
```
in your terminal. Then you will see a configuration window and select the serial port setup.

 ![Minicom Menu](doc/readme/images/minicom_menu.png)

In the setup press the A key and change the serial device to GRBL.

 ![Minicom Serial](doc/readme/images/minicom_serial.png)

 Now exit the setup and configuration and you will see the connection to our grblHAL simulator. Press `$ + Return` for your first help command.

 ![Minicom Connected](doc/readme/images/minicom_connected.png)


## Debugging on MacOS
On MacOS, first install these dependencies
```
brew install cmake socat minicom
```
Follow the same build instructions as on Linux above, then run using:
```
socat -d -d pty,raw,echo=0,link=/tmp/ttyGRBLsim "EXEC:'./grblHAL_sim -n -s step.out -b block.out',pty,raw,echo=0"
```

## Debugging on Windows

Windows has no `socat`, so a virtual COM port pair (com0com) and a small bridge script stand in for it:

```
[your G-code sender] -> COM5 <-com0com-> COM6 -> tools/grbl-sim-bridge.ps1 -> TCP 8000 -> grblHAL_sim.exe -p 8000
```

Your sender connects to **COM5** as if it were a real board. The bridge owns COM6 and forwards bytes in both directions to the simulator's TCP server.

### 1. Prerequisites

| Tool | Needed for | Notes |
|---|---|---|
| [MSYS2](https://www.msys2.org/) with the `mingw64` GCC toolchain and Ninja | Building | `pacman -S mingw-w64-x86_64-gcc mingw-w64-x86_64-ninja` |
| [CMake](https://cmake.org/download/) (official Windows installer) | Building | See the cmake pitfall below |
| [com0com](https://sourceforge.net/projects/com0com/files/com0com/2.2.2.0/) **v2.2.2.0** (signed) | Virtual COM pair | **Do not use v3.0.0.0**: on Windows 10 1607 and later it fails driver signature enforcement and the ports show error *Code 52* in Device Manager |
| Python 3 (standard library only) | Optional 3D viewer | No packages or internet access required |

If you already have `grblHAL_sim.exe` (for example from the Web Builder), you can skip MSYS2, CMake and step 2. Put the file in `build\` or pass its path to the bridge with `-SimExe`.

### 2. Build

From Git Bash (or any shell), in the repository root:

```
export PATH="/c/msys64/mingw64/bin:$PATH"
"/c/Program Files/CMake/bin/cmake.exe" -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release
"/c/Program Files/CMake/bin/cmake.exe" --build build
```

This produces `build\grblHAL_sim.exe`.

> **cmake pitfall:** MSYS2 also ships a `cmake.exe` in `C:\msys64\mingw64\bin`. Called from outside the MSYS2 shell it exits silently with code 127, and because that folder is first on `PATH`, a plain `cmake` picks it. Always call the official CMake by its full path as shown above.

### 3. Create the COM port pair

After installing com0com, open an **administrator** command prompt:

```
cd "C:\Program Files (x86)\com0com"
setupc list
```

If the installer created a pair (`CNCA0` / `CNCB0`), rename it:

```
setupc change CNCA0 PortName=COM5
setupc change CNCB0 PortName=COM6
```

If there is no pair yet, create one with `setupc install PortName=COM5 PortName=COM6`. Other port numbers work too, but COM6 is the bridge's default (`-ComPort` changes it).

### 4. Run

Double-click one of the launchers in `tools\`:

| Launcher | What it starts |
|---|---|
| `tools\Baslat-Simulator.bat` | Simulator + COM bridge |
| `tools\Baslat-Gorsellestirme.bat` | Simulator + COM bridge + live 3D path viewer at <http://localhost:8080> |

When the console shows `Hazir. G-code programinizi COM5'e baglayin.` ("Ready. Connect your sender to COM5."), open **COM5 at 115200 baud** in your sender (your own program, UGS, Candle, a terminal, etc.) and send `$` + Enter to check the connection.

Press **Ctrl+C** in the launcher window to stop. This also stops the simulator.

The launchers use `-ExecutionPolicy Bypass`, so they work even when PowerShell scripts are blocked on the machine. Running `grbl-sim-bridge.ps1` directly requires that policy to allow scripts. Arguments given to the launchers are passed to the bridge:

| Bridge option | Default | Purpose |
|---|---|---|
| `-ComPort` | `COM6` | Bridge side of the com0com pair |
| `-BaudRate` | `115200` | |
| `-TcpPort` | `8000` | Simulator's TCP port |
| `-SimExe` | `..\build\grblHAL_sim.exe` | Path to the simulator |
| `-NoLaunch` | off | Connect to a simulator that is already running |
| `-SimArgs` | none | Extra simulator arguments, e.g. `-SimArgs '-t','0'` |
| `-TapPort` | `0` (off) | Read-only copy of the traffic for the 3D viewer |
| `-Trace` | off | Print all traffic to the console |

### 5. Live 3D viewer (optional)

`Baslat-Gorsellestirme.bat` starts the bridge with `-TapPort 8010` and runs `tools\viz-server.py --tap 8010 --http 8080`, which serves `tools\viz\index.html`. The tap is read-only: the viewer only watches the traffic and never writes to the stream, so it does not break grblHAL's single-sender rule. The status and live tool position only update if your sender polls with `?`.

grblHAL accepts one sender at a time. If you want to watch a job in UGS or Candle, connect that program to COM5 **instead of** your own sender, not alongside it.

### Troubleshooting

- **Device Manager shows Code 52 on the com0com ports:** v3.0.0.0 is installed. Uninstall it and install v2.2.2.0.
- **`Simulator bulunamadi` (simulator not found):** build first, or pass `-SimExe <path>`.
- **`COM6 yazilamiyor - COM5 henuz acilmamis olabilir`:** expected while nothing has COM5 open. com0com blocks writes when the other end is closed, so the bridge drops the simulator's output until your sender opens COM5. It is safe to start your sender before or after the bridge.
- **`cmake` finishes immediately without output:** the MSYS2 `cmake.exe` was picked up; see the build pitfall above.
- **Isolating a connection problem:** check the links one at a time. Is COM5 open in your sender? Did the bridge print `COM6 acildi`? Did it print `TCP baglandi`? Run with `-Trace` to see the bytes.

## Realtime modifications:

  Now simulates microcontroller peripherals in separate thread.  Runs in *aproximate* realtime.  Emphasis on  * **Approximate** *.  Work is underway to speed it up.


## Validator

Run 
```
$ grblHAL_validator GCODE_FILE
``` 
to validate that grblHAL will parse your GCODE with no errors.

## Raw telnet connection
**NEW** 

Use the `-p <port>` command line argument to start a raw telnet server for communication instead of using serial simulation via stdin/stdout.
This frees up stdin for input to trigger hardware events such as feed hold, cycle start or setting/clearing limit switches. 

## Maintainers
- Created by Jens Geisler, Adam Shelly

- Modified by Terje Io for grblHAL. Original implementation for Grbl can be found [here](https://github.com/grbl/grbl-sim).

This repository contains an experimental grblHAL simulator that compiles the main grblHAL source code into a wrapped executable for use on a computer.
No microcontroller required. When the executable is run, the user should be able to interact with the grblHAL simulator as if connected to a microcontroller board with grblHAL.

*WARNING: grblHAL Sim is under heavy development.* So many things may not work, or respond in ways unexpected. At the moment, this code is a proof-of-concept.

---
2025-09-21
