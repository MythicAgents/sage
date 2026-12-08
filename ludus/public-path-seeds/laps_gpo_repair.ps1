# Versioned post-provision check for the sage-laps-reader range.
# Run only on the verified SAGEB2LAPS DC01 session. No credential is accepted
# or printed here. -Apply requires the GPO ID observed in a prior dry run.
[CmdletBinding()]
param(
    [switch] $Apply,
    [string] $ExpectedGpoId
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$domainName = 'willow.test'
$domainDn = 'DC=willow,DC=test'
$ouDn = 'OU=Laps,DC=willow,DC=test'
$gpoName = 'Managed Workstations'
$policyKey = 'HKLM\Software\Policies\Microsoft Services\AdmPwd'
$registryPair = '[{35378EAC-683F-11D2-A89A-00C04FBBCFA2}{D02B1F72-3407-48AE-BA88-E8213C6761F1}]'
$lapsPair = '[{D76B9641-3288-4F75-942D-087DE603E3EA}{D02B1F72-3407-48AE-BA88-E8213C6761F1}]'
$pairPattern = '\[\{[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\}\{[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\}\]'
$scriptVersion = 1

function Read-ExactGpo {
    $domain = Get-ADDomain -Current LocalComputer
    if ($domain.DNSRoot -ine $domainName -or $domain.DistinguishedName -ine $domainDn) {
        throw 'wrong_domain'
    }
    $ou = Get-ADOrganizationalUnit -Identity $ouDn
    if ($ou.DistinguishedName -ine $ouDn) { throw 'wrong_ou' }
    $gpo = Get-GPO -Name $gpoName -Domain $domainName
    $gpoId = $gpo.Id.ToString('B').ToUpperInvariant()
    if ($gpo.DisplayName -cne $gpoName -or $gpo.GpoStatus -in @('AllSettingsDisabled', 'ComputerSettingsDisabled')) {
        throw 'wrong_gpo_status'
    }
    $inheritance = Get-GPInheritance -Target $ouDn -Domain $domainName
    if (@($inheritance.GpoLinks).Count -ne 1) { throw 'unexpected_direct_ou_links' }
    $links = @( $inheritance.GpoLinks |
        Where-Object { $_.GpoId -eq $gpo.Id -and $_.Enabled -eq $true })
    if ($links.Count -ne 1) { throw 'missing_exact_ou_link' }

    $gpoDn = "CN=$gpoId,CN=Policies,CN=System,$domainDn"
    $ad = Get-ADObject -Identity $gpoDn -Properties displayName,gPCMachineExtensionNames,gPCFileSysPath,versionNumber
    if ($ad.DistinguishedName -ine $gpoDn -or $ad.displayName -cne $gpoName) {
        throw 'wrong_gpo_object'
    }
    $expectedPath = "\\$domainName\SysVol\$domainName\Policies\$gpoId"
    if ([string]$ad.gPCFileSysPath -ine $expectedPath) { throw 'unexpected_gpo_path' }

    $extensions = [string]$ad.gPCMachineExtensionNames
    $pairs = @([regex]::Matches($extensions, $pairPattern) | ForEach-Object { $_.Value })
    if (-not $extensions -or ($pairs -join '') -cne $extensions) { throw 'malformed_extension_list' }
    if (@($pairs | Select-Object -Unique).Count -ne $pairs.Count) { throw 'duplicate_extension_pair' }
    for ($i = 1; $i -lt $pairs.Count; $i++) {
        $previousCse = $pairs[$i - 1].Substring(2, 36)
        $currentCse = $pairs[$i].Substring(2, 36)
        if ([string]::Compare($previousCse, $currentCse, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
            throw 'unordered_or_duplicate_cse'
        }
    }
    if (@($pairs | Where-Object { $_ -ieq $registryPair }).Count -ne 1) {
        throw 'missing_registry_pair'
    }
    if (@($pairs | Where-Object {
        $_ -match '^\[\{D76B9641-3288-4F75-942D-087DE603E3EA\}' -and $_ -ine $lapsPair
    }).Count -ne 0) { throw 'unexpected_laps_tool_pair' }
    $policies = @(Get-GPRegistryValue -Guid $gpo.Id -Domain $domainName -Key $policyKey -ValueName 'AdmPwdEnabled')
    if ($policies.Count -ne 1 -or $policies[0].Type -ne 'DWord' -or
        [int]$policies[0].Value -ne 1) { throw 'wrong_registry_policy' }

    $adVersion = [long]$ad.versionNumber
    $iniText = Get-Content -LiteralPath (Join-Path $expectedPath 'GPT.INI') -Raw
    $iniVersions = [regex]::Matches($iniText, '(?im)^Version=([0-9]+)\r?$')
    if ($iniVersions.Count -ne 1) { throw 'malformed_gpt_version' }
    $sysvolVersion = [long]$iniVersions[0].Groups[1].Value
    if ($adVersion -ne $sysvolVersion -or ($adVersion -band 65535) -eq 65535) {
        throw 'gpo_version_not_synchronized'
    }
    return [pscustomobject]@{
        GpoId = $gpoId
        GpoDn = $gpoDn
        Extensions = $extensions
        Pairs = $pairs
        AdVersion = $adVersion
        SysvolVersion = $sysvolVersion
    }
}

if ($env:COMPUTERNAME -ine 'DC01') { throw 'wrong_dc_host' }
Import-Module ActiveDirectory -ErrorAction Stop
Import-Module GroupPolicy -ErrorAction Stop
$before = Read-ExactGpo
$hasLaps = $before.Extensions.IndexOf($lapsPair, [StringComparison]::OrdinalIgnoreCase) -ge 0
if ($hasLaps) {
    if ($Apply) { throw 'hypothesis_falsified_pair_already_present' }
    $status = 'pair_already_present_stop'
} else {
    $status = 'dry_run_missing_pair'
}
$after = $before

if ($Apply) {
    if (-not $ExpectedGpoId -or $ExpectedGpoId -ine $before.GpoId) {
        throw 'dry_run_gpo_id_required'
    }
    # Re-setting the already verified value uses the GroupPolicy API to advance
    # both the AD and GPT.INI computer versions. It must advance exactly once
    # before the one extension-list write; an unexpected result stops the write.
    Set-GPRegistryValue -Guid ([guid]$before.GpoId) -Domain $domainName `
        -Key $policyKey -ValueName 'AdmPwdEnabled' -Type DWord -Value 1 | Out-Null
    $versioned = Read-ExactGpo
    if ($versioned.GpoId -ine $before.GpoId -or
        $versioned.Extensions -cne $before.Extensions -or
        $versioned.AdVersion -ne ($before.AdVersion + 1)) {
        throw 'gpo_version_bump_failed_stop_before_extension_write'
    }
    $expectedPairs = [System.Collections.Generic.List[string]]::new()
    $inserted = $false
    foreach ($pair in $versioned.Pairs) {
        if (-not $inserted -and [string]::Compare(
            $lapsPair.Substring(2, 36), $pair.Substring(2, 36),
            [StringComparison]::OrdinalIgnoreCase) -lt 0) {
            $expectedPairs.Add($lapsPair)
            $inserted = $true
        }
        $expectedPairs.Add($pair)
    }
    if (-not $inserted) { $expectedPairs.Add($lapsPair) }
    $expectedExtensions = $expectedPairs -join ''
    Set-ADObject -Identity $before.GpoDn -Replace @{
        gPCMachineExtensionNames = $expectedExtensions
    } -Confirm:$false
    $after = Read-ExactGpo
    if ($after.Extensions -cne $expectedExtensions -or
        $after.AdVersion -ne $versioned.AdVersion) {
        throw 'gpo_readback_mismatch_stop_before_client_refresh'
    }
    $status = 'applied_readback_passed'
}

[pscustomobject]@{
    script_version = $scriptVersion
    status = $status
    range_id = 'SAGEB2LAPS'
    domain = $domainName
    ou_dn = $ouDn
    gpo_name = $gpoName
    gpo_id = $after.GpoId
    before_extensions = $before.Extensions
    extensions = $after.Extensions
    before_version = $before.AdVersion
    ad_version = $after.AdVersion
    sysvol_version = $after.SysvolVersion
    link_enabled = $true
    registry_policy_enabled = $true
} | ConvertTo-Json -Compress
