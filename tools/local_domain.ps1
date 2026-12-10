<#
Open MALDI-WEB as http://maldi-web.com on THIS computer (no DNS change):
a hosts-file line points the name at a loopback address, and Windows' built-in
port proxy forwards its port 80 to the server. Nothing is exposed to the network.

  powershell -ExecutionPolicy Bypass -File tools\local_domain.ps1 [-Port 8765]
  powershell -ExecutionPolicy Bypass -File tools\local_domain.ps1 -Remove

Asks for administrator rights. Survives reboots; run again to change the port.
#>
param([int]$Port = 8765, [ValidatePattern('^[A-Za-z0-9.-]+$')][string]$Name = 'maldi-web.com', [switch]$Remove)
$ErrorActionPreference = 'Stop'
$ip = '127.0.0.80'      # our own loopback address: port 80 elsewhere stays free
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) {
    $a = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Port $Port -Name $Name"
    if ($Remove) { $a += ' -Remove' }
    $p = Start-Process powershell -Verb RunAs -ArgumentList $a -Wait -PassThru
    if ($p.ExitCode) { Write-Host "Failed (exit $($p.ExitCode))"; exit 1 }
    Write-Host $(if ($Remove) { "Removed $Name" } else { "Ready: http://$Name (to port $Port)" })
    exit
}
$hosts = "$env:SystemRoot\System32\drivers\etc\hosts"
$mine = '^\s*' + [regex]::Escape($ip) + '\s+' + [regex]::Escape($Name) + '\s*$'
$has = [bool](Select-String -Path $hosts -Pattern $mine -Quiet)
if ($Remove) {
    netsh interface portproxy delete v4tov4 listenaddress=$ip listenport=80 | Out-Null
    if ($has) {
        Copy-Item $hosts "$hosts.maldi-web.bak" -Force
        $keep = @(Get-Content $hosts | Where-Object { $_ -notmatch $mine })
        Set-Content $hosts $keep -Encoding ascii
    }
} else {
    Start-Service iphlpsvc      # the port proxy's service
    netsh interface portproxy add v4tov4 listenaddress=$ip listenport=80 connectaddress=127.0.0.1 connectport=$Port | Out-Null
    if ($LASTEXITCODE) { exit 1 }
    if (-not $has) { Add-Content $hosts "`r`n$ip $Name" -Encoding ascii }
}
ipconfig /flushdns | Out-Null
