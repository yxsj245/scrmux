# Qt 在启动脚本返回后才连接本机端口，断开即表示停止。端口只用于判断生命周期，不再传第二份声音。
param(
    [Parameter(Mandatory)][ValidatePattern('^[a-zA-Z0-9_.:\[\]-]+$')][string]$Serial,
    [Parameter(Mandatory)][ValidateRange(1,65535)][int]$Port,
    [string]$Ready
)
$ErrorActionPreference = 'Stop'
$adb = Join-Path $PSScriptRoot 'adb.exe'
$player = (Get-Command scrcpy.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
if (!$player) { throw '找不到 scrcpy.exe，请安装或检查 PATH 后重试。' }

if (!$Ready) {
    if ((& $adb -s $Serial get-state) -ne 'device') { throw '设备未就绪，请重新连接后再启动音频。' }
    # 只清除本设备遗留的 sndcpy 转发，不能占用其他设备或服务的端口。
    $old = & $adb forward --list
    if ($old -match "^$([regex]::Escape($Serial))\s+tcp:$Port\s+localabstract:sndcpy\s*$") {
        & $adb -s $Serial forward --remove "tcp:$Port"
        if ($LASTEXITCODE) { throw '旧音频转发移除失败，请停止原音频后重试。' }
    }
    $name = 'Local\ScrmuxAudio-' + [guid]::NewGuid().ToString('N')
    $signal = [Threading.EventWaitHandle]::new($false, 'AutoReset', $name)
    try {
        $arguments = @('-NoLogo','-NoProfile','-NonInteractive','-File',('"' + $PSCommandPath + '"'),
                       '-Serial',$Serial,'-Port',$Port,'-Ready',$name)
        $worker = Start-Process -FilePath "$PSHOME\pwsh.exe" -ArgumentList $arguments -WindowStyle Hidden -PassThru
        if (!$signal.WaitOne(5000) -or $worker.HasExited) {
            throw '音频控制端口未就绪，请检查端口是否占用后重试。'
        }
        Write-Output '已就绪：scrcpy 系统原声，点击停止音频即可结束。'
    } finally { $signal.Dispose() }
    exit 0
}

$signal = [Threading.EventWaitHandle]::OpenExisting($Ready)
$listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, $Port)
$listener.ExclusiveAddressUse = $true
$client = $audio = $null
try {
    $listener.Start(1)
    $null = $signal.Set()
    # 「安装 sndcpy」也会调用该脚本，但不会建立播放连接。
    $accept = $listener.AcceptSocketAsync()
    if (!$accept.Wait(5000)) { exit 0 }
    $client = $accept.Result
    $listener.Stop()
    $env:ADB = $adb
    $options = @('-s', $Serial, '--no-video', '--no-window', '--no-control', '--require-audio',
                 '--audio-source=output', '--audio-codec=raw', '--audio-buffer=80')
    $audio = Start-Process -FilePath $player -ArgumentList $options -WindowStyle Hidden -PassThru
    while (!$audio.HasExited -and !$client.Poll(200000, [Net.Sockets.SelectMode]::SelectRead)) {}
} catch {
    "$(Get-Date -Format s) 启动或播放系统声音失败：$($_.Exception.Message)，请停止音频并重试。" | Add-Content -LiteralPath (Join-Path $env:TEMP 'scrmux-audio.log')
    exit 1
} finally {
    if ($audio -and !$audio.HasExited) { $audio.Kill(); $null = $audio.WaitForExit(2000) }
    if ($client) { $client.Dispose() }
    $listener.Stop()
    $signal.Dispose()
}
