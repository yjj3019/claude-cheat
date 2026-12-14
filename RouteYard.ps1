# SPDX-License-Identifier: MIT
<#
.SYNOPSIS
Start RouteYard with the saved default service, or override it for one session.
.EXAMPLE
.\RouteYard.ps1
Use the default service saved in the dashboard.
.EXAMPLE
.\RouteYard.ps1 -Setup
Open settings; save service settings and then choose the default service.
.EXAMPLE
.\RouteYard.ps1 -Provider Local
Use Local LLM for this session without changing the saved default.
.EXAMPLE
.\RouteYard.ps1 -Provider OpenRouter
Use OpenRouter for this session without changing the saved default.
.EXAMPLE
.\RouteYard.ps1 -CliArgs @('--continue')
Continue with native Claude arguments while keeping the saved model backend.
.EXAMPLE
.\RouteYard.ps1 -Takeover
Replace the live proxy while keeping its service.
.EXAMPLE
.\RouteYard.ps1 -Version
Show the running version and whether the git remote has newer commits.
.EXAMPLE
.\RouteYard.ps1 -Help
Show options, examples and exit codes without launching a session.
#>
param([ValidateSet('Auto', 'OpenRouter', 'Local', 'CLI', 'Sonnet')][string]$Provider = 'Auto', [switch]$CheckLocal, [switch]$DiagnoseLocal, [switch]$LocalMode, [switch]$LocalCompat, [switch]$OpenRouterCompat, [switch]$Debug, [switch]$Stream, [switch]$Takeover, [switch]$Setup, [string]$Print, [switch]$Help, [switch]$Version, [string[]]$CliArgs = @())
# Auto uses the saved default, or selects the only configured service in older settings.
# An explicit -Provider overrides the saved default for this invocation only.
# -Stream forwards provider frames as they validate (lower first-token latency) but a late
# protocol error can no longer fall back to Plan; the default buffers and keeps fallback.
# It applies to OpenRouter and Local; -LocalMode/-LocalCompat stream frame by frame too (ROUTE_LOCAL_STREAM).
if ($args.Count -gt 0) {
    Write-Warning 'Use -CliArgs @(''--continue'') for native Claude arguments.'
    exit 2
}
if ($CliArgs.Count -gt 0 -and ($Help -or $Setup -or $CheckLocal -or $DiagnoseLocal -or $Takeover)) {
    Write-Warning 'Native Claude arguments cannot be combined with launcher help, setup, takeover or diagnostics.'
    exit 2
}
if ($Help) {
    & python (Join-Path $PSScriptRoot 'openrouterAdvisor.py') --help
    exit $LASTEXITCODE
}
# -Version reports the running build and the last git check; it starts no session.
if ($Version) {
    & python (Join-Path $PSScriptRoot 'openrouterAdvisor.py') --version
    exit $LASTEXITCODE
}
$ErrorActionPreference = 'Stop'
# -Setup only opens the dashboard settings page; it never writes .env files or starts a session.
if ($Setup) {
    & python (Join-Path $PSScriptRoot 'launcherStartup.py') --setup
    exit $LASTEXITCODE
}
# Startup checks apply only to an interactive routing session.
if (-not ($CheckLocal -or $DiagnoseLocal -or $Takeover -or $Print)) {
    if ($env:ROUTEYARD_UPDATED -ne '1' -and $env:OPENCLAUDE_UPDATED -ne '1') {
        & python (Join-Path $PSScriptRoot 'launcherStartup.py') --update
        $startupExit = $LASTEXITCODE
        if ($startupExit -eq 10) {
            $previousUpdated = $env:ROUTEYARD_UPDATED
            $env:ROUTEYARD_UPDATED = '1'
            try {
                & $PSCommandPath @PSBoundParameters
                exit $LASTEXITCODE
            } finally {
                if ($null -eq $previousUpdated) { Remove-Item Env:ROUTEYARD_UPDATED -ErrorAction SilentlyContinue }
                else { $env:ROUTEYARD_UPDATED = $previousUpdated }
            }
        }
        if ($startupExit -ne 0) {
            Write-Warning 'Automatic update could not safely complete; the session was not started.'
            exit $startupExit
        }
    }
    try {
        & python (Join-Path $PSScriptRoot 'launcherStartup.py') --dashboard
        if ($LASTEXITCODE -ne 0) { Write-Warning 'Dashboard could not be started; continuing with the Claude session.' }
    } catch {
        Write-Warning 'Dashboard could not be started; continuing with the Claude session.'
    }
}
$routeArgs = @('--provider', $Provider.ToLowerInvariant())
if ($Takeover) { $routeArgs += '--takeover' }
if ($Print) { $routeArgs += @('--print', $Print) }
if ($CheckLocal) { $routeArgs += '--check-local' }
if ($DiagnoseLocal) { $routeArgs += '--diagnose-local' }
if ($LocalMode) { $routeArgs += '--local-mode' }
if ($LocalCompat) { $routeArgs += '--local-compat' }
if ($OpenRouterCompat) { $routeArgs += '--openrouter-compat' }
if ($Debug) { $routeArgs += '--debug' }
if ($CliArgs.Count -gt 0) {
    # Windows PowerShell 5 alters native quoting; this preserves the exact UTF-8 argument vector.
    $nativeArgsJson = ConvertTo-Json -InputObject @($CliArgs) -Compress -Depth 20
    $nativeArgsEncoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($nativeArgsJson))
    $routeArgs += @('--cli-args-b64', $nativeArgsEncoded)
}
$previousStream = $env:ROUTE_STREAM_PASSTHROUGH
$previousHumanGuidance = $env:CLAUDE_CHEAT_HUMAN_GUIDANCE
try {
    $env:CLAUDE_CHEAT_HUMAN_GUIDANCE = '1'
    if ($Stream) { $env:ROUTE_STREAM_PASSTHROUGH = '1' }
    & python (Join-Path $PSScriptRoot 'openrouterAdvisor.py') @routeArgs
    $routeExit = $LASTEXITCODE
} finally {
    if ($null -eq $previousHumanGuidance) { Remove-Item Env:CLAUDE_CHEAT_HUMAN_GUIDANCE -ErrorAction SilentlyContinue }
    else { $env:CLAUDE_CHEAT_HUMAN_GUIDANCE = $previousHumanGuidance }
    # Do not leave the switch behind: the next launch in this shell must not inherit it.
    if ($Stream) {
        if ($null -eq $previousStream) { Remove-Item Env:ROUTE_STREAM_PASSTHROUGH -ErrorAction SilentlyContinue }
        else { $env:ROUTE_STREAM_PASSTHROUGH = $previousStream }
    }
}
if ($routeExit -ne 0) {
    if ($routeExit -eq 2) {
        # The child already printed usage guidance; avoid a PowerShell error stack.
        Write-Warning 'RouteYard needs an explicit service choice or corrected arguments. See the guidance above (exit code 2).'
        exit $routeExit
    }
    if ($routeExit -eq 1) {
        # The child has already explained the failure; retain its code without a second error stack.
        exit $routeExit
    }
    # Keep the child's exit code ($routeExit) so wrappers can tell a usage error (2) from a
    # runtime failure (1, 7, ...). A throw would collapse everything to 1.
    Write-Error "Claude routing or connection check exited with code $routeExit." -ErrorAction Continue
    exit $routeExit
}
