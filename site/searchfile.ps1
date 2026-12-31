param(
  [Parameter(Mandatory=$true)][string]$File,
  [Parameter(Mandatory=$true)][string]$Pattern,
  [int]$MaxLen = 150,
  [int]$MaxHits = 30
)
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$p = Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) $File
$lines = [System.IO.File]::ReadAllLines($p, [System.Text.Encoding]::UTF8)
$hits = 0
for ($i = 0; $i -lt $lines.Length; $i++) {
  if ($lines[$i] -match $Pattern) {
    $t = $lines[$i].Trim()
    if ($t.Length -gt $MaxLen) { $t = $t.Substring(0, $MaxLen) }
    Write-Output ("{0}: {1}" -f ($i + 1), $t)
    $hits++
    if ($hits -ge $MaxHits) { break }
  }
}
