# SPDX-License-Identifier: MIT
# Compatibility shim: the command is now RouteYard.ps1.
# Kept so existing shortcuts and notes keep working; it forwards every argument.
# The parameters are declared because the previous launcher restarts this file with a hashtable
# splat after it auto-updates, and only declared names survive that.
param([ValidateSet('Auto', 'OpenRouter', 'Local', 'CLI', 'Sonnet')][string]$Provider = 'Auto', [switch]$CheckLocal, [switch]$DiagnoseLocal, [switch]$LocalMode, [switch]$LocalCompat, [switch]$OpenRouterCompat, [switch]$Debug, [switch]$Stream, [switch]$Takeover, [switch]$Setup, [string]$Print, [switch]$Help, [switch]$Version, [string[]]$CliArgs = @())
$ErrorActionPreference = 'Stop'
Write-Warning 'OpenClaude.ps1 is now RouteYard.ps1 - this shim forwards to it.'
try {
    & (Join-Path $PSScriptRoot 'RouteYard.ps1') @PSBoundParameters @args
    $code = $LASTEXITCODE
} catch {
    Write-Error $_.Exception.Message
    exit 1
}
if ($null -eq $code) { $code = 0 }
exit $code
