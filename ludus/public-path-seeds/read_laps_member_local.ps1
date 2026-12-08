# Read-only local policy/CSE/RSoP observation for TARGET01 or DECOY01.
# Run through a verified inventory-bound WinRM session after a bounded policy
# refresh. The script changes no registry value or Group Policy state.
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [guid] $ExpectedGpoId
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

try {
    $hostname = $env:COMPUTERNAME.ToUpperInvariant()
    if ($hostname -notin @('TARGET01', 'DECOY01')) { throw 'wrong_member_host' }
    $gpoId = $ExpectedGpoId.ToString('B').ToUpperInvariant()
    if ($gpoId -cne '{B0ED6BA6-6AE4-467A-8A76-1152341D0FCB}') {
        throw 'wrong_gpo_id'
    }
    $policy = Get-ItemProperty -LiteralPath 'HKLM:\Software\Policies\Microsoft Services\AdmPwd' `
        -Name 'AdmPwdEnabled'
    $policyEnabled = ([int]$policy.AdmPwdEnabled -eq 1)

    $registration = Get-ItemProperty -LiteralPath `
        'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\GPExtensions\{D76B9641-3288-4F75-942D-087DE603E3EA}' `
        -Name 'DllName'
    $dllName = [Environment]::ExpandEnvironmentVariables([string]$registration.DllName)
    if ([System.IO.Path]::IsPathRooted($dllName)) {
        $dllPath = $dllName
    } else {
        $dllPath = Join-Path $env:SystemRoot "System32\$dllName"
    }
    $cseRegistered = ($dllName -match '(?i)(^|\\)AdmPwd\.dll$' -and
        (Test-Path -LiteralPath $dllPath -PathType Leaf))

    $matches = @(Get-CimInstance -Namespace 'root\rsop\computer' -ClassName 'RSOP_GPO' |
        Where-Object { [string]$_.guidName -ieq $gpoId })
    $gpoApplied = ($matches.Count -eq 1 -and $matches[0].enabled -eq $true -and
        $matches[0].accessDenied -eq $false -and
        $matches[0].filterAllowed -eq $true)
    $appliedGpoId = $null
    if ($gpoApplied) { $appliedGpoId = $gpoId }
    [ordered]@{
        hostname = $hostname
        applied_gpo_id = $appliedGpoId
        cse_registered = [bool]$cseRegistered
        policy_enabled = [bool]$policyEnabled
    } | ConvertTo-Json -Compress
} catch {
    [Console]::Out.WriteLine('{"status":"failed"}')
    exit 1
}
