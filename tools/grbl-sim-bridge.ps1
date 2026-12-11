<#
.SYNOPSIS
    grblHAL Simulator'i baslatir ve TCP (IP) veya COM port uzerinden kopruler.

.DESCRIPTION
    1) TCP / IP Kipi (-ListenPort 8000 — com0com surucusu GEREKTIRMEZ):
       [GRBL-Plotter (127.0.0.1:8000)] <-> [bu script] <-> [grblHAL_sim.exe (127.0.0.1:8001)]
                                                |
                                          (TapPort 8010) -> [viz-server.py -> http://localhost:8080]

    2) Klasik COM Port Kipi (-ListenPort 0 -ComPort COM6):
       [G-code programi] -> COM5 <-com0com-> COM6 <-> [bu script] <-> [grblHAL_sim.exe]

    -TapPort ile SALT OKUNUR bir dinleme cikisi acilir. Tap istemcisi trafigin bir
    kopyasini alir ama akisa asla yazamaz; boylece grblHAL'in tek-master kurali
    bozulmadan canli 3D gorsellestirme yapilabilir.

.EXAMPLE
    .\grbl-sim-bridge.ps1 -ListenPort 8000 -TapPort 8010
    .\grbl-sim-bridge.ps1 -ComPort COM6 -TcpPort 8000 -TapPort 8010
#>
[CmdletBinding()]
param(
    # > 0 verilirse COM port yerine bu yerel TCP portunda GRBL-Plotter'i dinler (orn: 8000)
    [int]   $ListenPort = 0,
    [string]$ComPort    = 'COM6',
    [int]   $BaudRate   = 115200,
    [int]   $TcpPort    = 8000,
    [string]$SimExe     = '',
    [switch]$NoLaunch,
    [switch]$Trace,
    [string[]]$SimArgs  = @(),
    [int]   $TapPort    = 0
)

$ErrorActionPreference = 'Stop'
$proc = $null; $serial = $null; $client = $null
$appListener = $null; $appClient = $null; $appStream = $null

$scriptDir = $PSScriptRoot
if (-not $scriptDir) { $scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition }
if (-not $scriptDir) { $scriptDir = (Get-Location).Path }
if (-not $SimExe) { $SimExe = Join-Path $scriptDir '..\build\grblHAL_sim.exe' }

$useTcpFront = ($ListenPort -gt 0)
$simBackendPort = $TcpPort
if ($useTcpFront -and ($simBackendPort -eq $ListenPort)) {
    $simBackendPort = $ListenPort + 1
}

$script:tapListener = $null
$script:tapClients  = New-Object System.Collections.ArrayList

function Write-Info($msg) { Write-Host "[bridge] $msg" -ForegroundColor Cyan }
function Write-Warn($msg) { Write-Host "[bridge] $msg" -ForegroundColor Yellow }

# Tap cerceve bicimi: 1 bayt yon + 4 bayt big-endian uzunluk + yuk.
# Yon: 62 ('>') programdan simulatore, 60 ('<') simulatordan programa.
function Send-Tap([byte]$dir, [byte[]]$buf, [int]$n) {
    if ($script:tapClients.Count -eq 0 -or $n -le 0) { return }
    $frame = New-Object byte[] (5 + $n)
    $frame[0] = $dir
    $frame[1] = [byte](($n -shr 24) -band 0xFF)
    $frame[2] = [byte](($n -shr 16) -band 0xFF)
    $frame[3] = [byte](($n -shr 8)  -band 0xFF)
    $frame[4] = [byte]( $n          -band 0xFF)
    [Array]::Copy($buf, 0, $frame, 5, $n)

    $dead = @()
    foreach ($tc in $script:tapClients) {
        try {
            $s = $tc.GetStream()
            $s.Write($frame, 0, $frame.Length)
            $s.Flush()
        } catch {
            $dead += $tc
        }
    }
    foreach ($d in $dead) {
        try { $d.Close() } catch { }
        $script:tapClients.Remove($d)
        Write-Info "Gorsellestirici ayrildi (kalan $($script:tapClients.Count))."
    }
}

function Close-AppClient {
    if ($script:refAppStream) { try { $script:refAppStream.Dispose() } catch { } }
    if ($appStream) { try { $appStream.Dispose() } catch { } }
    if ($appClient) { try { $appClient.Close() } catch { } }
    $script:appStream = $null
    $script:appClient = $null
}

try {
    # --- 1) Simulatoru baslat ---------------------------------------------
    if (-not $NoLaunch) {
        if (-not (Test-Path $SimExe)) {
            throw "Simulator bulunamadi: $SimExe"
        }
        $SimExe = (Resolve-Path $SimExe).Path

        $simArgList = @('-p', [string]$simBackendPort, '-n') + $SimArgs
        $proc = Start-Process -FilePath $SimExe -ArgumentList $simArgList `
                              -WorkingDirectory (Split-Path $SimExe) `
                              -PassThru -WindowStyle Hidden
        Write-Info "grblHAL_sim.exe baslatildi (PID $($proc.Id), ic TCP $simBackendPort)"
    } else {
        Write-Info "Simulator baslatilmadi (-NoLaunch); mevcut sunucuya ($simBackendPort) baglanilacak."
    }

    # --- 2) Simulator TCP baglantisi (soguk acilis icin yeniden denemeli) -
    $connectedSim = $false
    for ($try = 1; $try -le 20; $try++) {
        try {
            $client = New-Object System.Net.Sockets.TcpClient
            $client.NoDelay = $true
            $ar = $client.BeginConnect('127.0.0.1', $simBackendPort, $null, $null)
            if ($ar.AsyncWaitHandle.WaitOne(400, $false) -and $client.Connected) {
                $client.EndConnect($ar)
                $connectedSim = $true
                break
            }
            $client.Close()
        } catch {
            if ($client) { try { $client.Close() } catch { } }
        }
        if ($proc -and $proc.HasExited) {
            throw "grblHAL_sim.exe erken kapandi (exit $($proc.ExitCode)). Port ($simBackendPort) baska bir surec tarafindan kullaniliyor olabilir."
        }
        Start-Sleep -Milliseconds 250
    }
    if (-not $connectedSim) {
        throw "Simulator TCP portuna (127.0.0.1:$simBackendPort) baglanilamadi."
    }
    $stream = $client.GetStream()
    Write-Info "Simulator arka ucuna baglandi -> 127.0.0.1:$simBackendPort"

    # --- 3) On yuz: TCP Listener (IP kipi) VEYA Seri Port (COM kipi) ------
    if ($useTcpFront) {
        $appListener = New-Object -TypeName System.Net.Sockets.TcpListener `
                           -ArgumentList @([System.Net.IPAddress]::Loopback, $ListenPort)
        $appListener.Start()
        Write-Info "IP girisi dinlemede -> 127.0.0.1:$ListenPort (com0com gerekmez)"
    } else {
        $serial = New-Object System.IO.Ports.SerialPort $ComPort, $BaudRate, `
                      ([System.IO.Ports.Parity]::None), 8, ([System.IO.Ports.StopBits]::One)
        $serial.ReadTimeout  = 50
        $serial.WriteTimeout = 300
        $serial.DtrEnable    = $true
        $serial.RtsEnable    = $true
        $serial.Open()
        Write-Info "$ComPort acildi ($BaudRate baud)"
    }

    # --- 3b) Salt okunur tap -----------------------------------------------
    if ($TapPort -gt 0) {
        $script:tapListener = New-Object -TypeName System.Net.Sockets.TcpListener `
                                  -ArgumentList @([System.Net.IPAddress]::Loopback, $TapPort)
        $script:tapListener.Start()
        Write-Info "Tap dinlemede -> 127.0.0.1:$TapPort (salt okunur 3D gorsellestirici cikisi)"
    }

    if ($useTcpFront) {
        Write-Host ""
        Write-Host "  ================================================================" -ForegroundColor Green
        Write-Host "   HAZIR! GRBL-Plotter icinden Ag / IP sekmesini acip baglanin:" -ForegroundColor Green
        Write-Host "     IP Adresi : 127.0.0.1" -ForegroundColor White
        Write-Host "     Port      : $ListenPort" -ForegroundColor White
        Write-Host "  ================================================================" -ForegroundColor Green
        Write-Host ""
    } else {
        Write-Info "Hazir. G-code programinizi COM5'e baglayin. Cikis: Ctrl+C"
    }

    # --- 4) Cift yonlu bayt pompasi ---------------------------------------
    $bufIn  = New-Object byte[] 4096
    $bufTcp = New-Object byte[] 4096
    $dropWarned = $false

    while ($true) {
        $idle = $true

        # Bekleyen gorsellestirici (tap) baglantilarini kabul et
        if ($script:tapListener -and $script:tapListener.Pending()) {
            $tc = $script:tapListener.AcceptTcpClient()
            $tc.NoDelay = $true
            [void]$script:tapClients.Add($tc)
            Write-Info "3D Gorsellestirici baglandi (toplam $($script:tapClients.Count))."
        }

        if ($useTcpFront) {
            # Yeni GRBL-Plotter TCP baglantisi geldiyse kabul et (yeniden baglanmayi da destekler)
            if ($appListener.Pending()) {
                if ($appClient) {
                    try { $appStream.Dispose() } catch { }
                    try { $appClient.Close() } catch { }
                }
                $appClient = $appListener.AcceptTcpClient()
                $appClient.NoDelay = $true
                $appStream = $appClient.GetStream()
                Write-Info "GRBL-Plotter baglandi (127.0.0.1:$ListenPort)."
                $idle = $false
            }

            # GRBL-Plotter TCP -> Simulator TCP
            if ($appClient -and $appStream) {
                try {
                    # Karsi uc kapatti mi kontrolu (Poll Read + Available == 0)
                    if ($appClient.Client.Poll(0, [System.Net.Sockets.SelectMode]::SelectRead) -and $appClient.Client.Available -eq 0) {
                        Write-Info "GRBL-Plotter baglantiyi kapatti; yeni baglanti bekleniyor..."
                        try { $appStream.Dispose() } catch { }
                        try { $appClient.Close() } catch { }
                        $appStream = $null; $appClient = $null
                    } elseif ($appStream.DataAvailable) {
                        $n = $appStream.Read($bufIn, 0, $bufIn.Length)
                        if ($n -gt 0) {
                            $stream.Write($bufIn, 0, $n); $stream.Flush()
                            Send-Tap 62 $bufIn $n
                            if ($Trace) { Write-Host (">> " + [Text.Encoding]::ASCII.GetString($bufIn,0,$n)) -ForegroundColor DarkGray }
                            $idle = $false
                        }
                    }
                } catch {
                    Write-Info "GRBL-Plotter baglantisi koptu; yeni baglanti bekleniyor..."
                    try { $appStream.Dispose() } catch { }
                    try { $appClient.Close() } catch { }
                    $appStream = $null; $appClient = $null
                }
            }
        } else {
            # COM -> Simulator TCP
            $avail = $serial.BytesToRead
            if ($avail -gt 0) {
                $n = $serial.Read($bufIn, 0, [Math]::Min($avail, $bufIn.Length))
                if ($n -gt 0) {
                    $stream.Write($bufIn, 0, $n); $stream.Flush()
                    Send-Tap 62 $bufIn $n
                    if ($Trace) { Write-Host (">> " + [Text.Encoding]::ASCII.GetString($bufIn,0,$n)) -ForegroundColor DarkGray }
                    $idle = $false
                }
            }
        }

        # Simulator TCP -> GRBL-Plotter (TCP veya COM) + Tap
        if ($stream.DataAvailable) {
            $n = $stream.Read($bufTcp, 0, $bufTcp.Length)
            if ($n -gt 0) {
                # Once 3D gorsellestiriciye gonder
                Send-Tap 60 $bufTcp $n

                if ($useTcpFront) {
                    if ($appClient -and $appStream) {
                        try {
                            $appStream.Write($bufTcp, 0, $n)
                            $appStream.Flush()
                            if ($Trace) { Write-Host ("<< " + [Text.Encoding]::ASCII.GetString($bufTcp,0,$n)) -ForegroundColor DarkGray }
                        } catch {
                            try { $appStream.Dispose() } catch { }
                            try { $appClient.Close() } catch { }
                            $appStream = $null; $appClient = $null
                        }
                    }
                } else {
                    $written = $false
                    for ($attempt = 0; $attempt -lt 2 -and -not $written; $attempt++) {
                        try {
                            $serial.Write($bufTcp, 0, $n)
                            $written = $true
                        } catch {
                            $ex = $_.Exception
                            while ($ex.InnerException) { $ex = $ex.InnerException }
                            if ($ex -isnot [System.TimeoutException]) { throw }
                        }
                    }
                    if ($written) {
                        if ($dropWarned) { Write-Info "$ComPort tekrar yazilabilir."; $dropWarned = $false }
                        if ($Trace) { Write-Host ("<< " + [Text.Encoding]::ASCII.GetString($bufTcp,0,$n)) -ForegroundColor DarkGray }
                    } elseif (-not $dropWarned) {
                        Write-Warn "$ComPort yazilamiyor - COM5 henuz acilmamis olabilir. Veri atiliyor, kopru calismaya devam ediyor."
                        $dropWarned = $true
                    }
                }
                $idle = $false
            } else {
                Write-Warn "Simulator TCP baglantisi kapandi."; break
            }
        }

        if (-not $client.Connected) { Write-Warn "Simulator TCP baglantisi koptu."; break }
        if ($proc -and $proc.HasExited) { Write-Warn "Simulator sonlandi (exit $($proc.ExitCode))."; break }

        if ($idle) { [System.Threading.Thread]::Sleep(1) }
    }
}
catch [System.Management.Automation.PipelineStoppedException] {
    Write-Info "Ctrl+C alindi."
}
catch {
    Write-Host "[bridge] HATA: $_" -ForegroundColor Red
    throw
}
finally {
    foreach ($tc in $script:tapClients) { try { $tc.Close() } catch { } }
    if ($script:tapListener) { try { $script:tapListener.Stop() } catch { } }
    if ($appStream) { try { $appStream.Dispose() } catch { } }
    if ($appClient) { try { $appClient.Close() } catch { } }
    if ($appListener) { try { $appListener.Stop() } catch { } }
    if ($serial -and $serial.IsOpen) { $serial.Close() }
    if ($serial) { $serial.Dispose() }
    if ($client) { $client.Close() }
    if ($proc -and -not $proc.HasExited) {
        Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
        Write-Info "Simulator kapatildi."
    }
    Write-Info "Kopru sonlandi."
}
