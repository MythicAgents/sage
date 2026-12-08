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
$singleByteEncoding = [System.Text.Encoding]::GetEncoding('iso-8859-1')

function Get-NextComputerVersion {
    param([long] $Version)
    if ($Version -lt 0 -or $Version -gt 4294967295) { throw 'invalid_gpo_version' }
    $userVersion = [long][math]::Floor($Version / 65536)
    $computerVersion = $Version % 65536
    if ($computerVersion -eq 65535) { throw 'computer_version_overflow' }
    return [long](($userVersion * 65536) + $computerVersion + 1)
}

function Get-ExpectedExtensions {
    param([string[]] $Pairs)
    $expectedPairs = [System.Collections.Generic.List[string]]::new()
    $inserted = $false
    foreach ($pair in $Pairs) {
        if (-not $inserted -and [string]::Compare(
            $lapsPair.Substring(2, 36), $pair.Substring(2, 36),
            [StringComparison]::OrdinalIgnoreCase) -lt 0) {
            $expectedPairs.Add($lapsPair)
            $inserted = $true
        }
        $expectedPairs.Add($pair)
    }
    if (-not $inserted) { $expectedPairs.Add($lapsPair) }
    return ($expectedPairs -join '')
}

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
    $ad = Get-ADObject -Identity $gpoDn -Properties displayName,gPCMachineExtensionNames,gPCFileSysPath,versionNumber,nTSecurityDescriptor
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

    if ($null -eq $ad.nTSecurityDescriptor) { throw 'gpo_acl_unreadable' }
    $adAcl = $ad.nTSecurityDescriptor.GetSecurityDescriptorSddlForm(
        [System.Security.AccessControl.AccessControlSections]::Access)
    $iniPath = Join-Path $expectedPath 'GPT.INI'
    $iniAcl = (Get-Acl -LiteralPath $iniPath).Sddl
    $directoryAcl = (Get-Acl -LiteralPath $expectedPath).Sddl
    $iniBytes = [System.IO.File]::ReadAllBytes($iniPath)
    if ($iniBytes.Length -eq 0 -or
        ($iniBytes.Length -ge 2 -and $iniBytes[0] -eq 255 -and $iniBytes[1] -eq 254) -or
        ($iniBytes.Length -ge 2 -and $iniBytes[0] -eq 254 -and $iniBytes[1] -eq 255) -or
        $iniBytes -contains 0) { throw 'unsupported_gpt_encoding' }
    # This one-byte mapping preserves every original byte outside Version.
    $iniText = $singleByteEncoding.GetString($iniBytes)
    $iniVersions = [regex]::Matches($iniText, '(?im)^Version=([0-9]+)\r?$')
    if ($iniVersions.Count -ne 1) { throw 'malformed_gpt_version' }
    $adVersion = [long]0
    $sysvolVersion = [long]0
    if (-not [long]::TryParse([string]$ad.versionNumber, [ref]$adVersion) -or
        -not [long]::TryParse($iniVersions[0].Groups[1].Value, [ref]$sysvolVersion) -or
        $adVersion -lt 0 -or $adVersion -gt 4294967295 -or
        $sysvolVersion -lt 0 -or $sysvolVersion -gt 4294967295) {
        throw 'invalid_gpo_version'
    }
    if ($adVersion -ne $sysvolVersion) { throw 'gpo_version_not_synchronized' }
    return [pscustomobject]@{
        GpoId = $gpoId
        GpoDn = $gpoDn
        Extensions = $extensions
        Pairs = $pairs
        AdVersion = $adVersion
        SysvolVersion = $sysvolVersion
        AdAcl = $adAcl
        DirectoryAcl = $directoryAcl
        IniAcl = $iniAcl
        IniPath = $iniPath
        IniBytes = $iniBytes
        IniText = $iniText
        VersionOffset = $iniVersions[0].Groups[1].Index
        VersionLength = $iniVersions[0].Groups[1].Length
    }
}

function Open-CheckedGpt {
    param([string] $Path, [byte[]] $ExpectedBytes)
    $stream = [System.IO.File]::Open(
        $Path, [System.IO.FileMode]::Open,
        [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
    try {
        if ($stream.Length -ne $ExpectedBytes.Length) { throw 'gpt_file_changed' }
        $copy = [System.IO.MemoryStream]::new()
        try {
            $stream.CopyTo($copy)
            if ([Convert]::ToBase64String($copy.ToArray()) -cne
                [Convert]::ToBase64String($ExpectedBytes)) { throw 'gpt_file_changed' }
        } finally {
            $copy.Dispose()
        }
        return $stream
    } catch {
        $stream.Dispose()
        throw
    }
}

$stage = 'host_and_modules'
try {
    if ($env:COMPUTERNAME -ine 'DC01') { throw 'wrong_dc_host' }
    Import-Module ActiveDirectory -ErrorAction Stop
    Import-Module GroupPolicy -ErrorAction Stop

    $stage = 'initial_read'
    $before = Read-ExactGpo
    $hasLaps = $before.Extensions.IndexOf($lapsPair, [StringComparison]::OrdinalIgnoreCase) -ge 0
    $after = $before
    $nextVersion = $null
    $expectedExtensions = $null
    if ($hasLaps) {
        if ($Apply) { throw 'hypothesis_falsified_pair_already_present' }
        $status = 'pair_already_present_stop'
    } else {
        $nextVersion = Get-NextComputerVersion -Version $before.AdVersion
        $expectedExtensions = Get-ExpectedExtensions -Pairs $before.Pairs
        $status = 'dry_run_missing_pair'
    }

    if ($Apply) {
        $stage = 'apply_identity'
        if (-not $ExpectedGpoId -or $ExpectedGpoId -ine $before.GpoId) {
            throw 'dry_run_gpo_id_required'
        }

        $stage = 'prewrite_read'
        $prewrite = Read-ExactGpo
        if ($prewrite.GpoId -cne $before.GpoId -or
            $prewrite.GpoDn -cne $before.GpoDn -or
            $prewrite.Extensions -cne $before.Extensions -or
            $prewrite.AdVersion -ne $before.AdVersion -or
            $prewrite.AdAcl -cne $before.AdAcl -or
            $prewrite.DirectoryAcl -cne $before.DirectoryAcl -or
            $prewrite.IniAcl -cne $before.IniAcl -or
            $prewrite.IniPath -cne $before.IniPath -or
            $prewrite.IniText -cne $before.IniText) {
            throw 'prewrite_state_changed'
        }
        $nextIniText = $prewrite.IniText.Substring(0, $prewrite.VersionOffset) +
            [string]$nextVersion +
            $prewrite.IniText.Substring($prewrite.VersionOffset + $prewrite.VersionLength)
        $nextIniBytes = $singleByteEncoding.GetBytes($nextIniText)

        # Hold an exclusive, checked file handle across the AD and GPT updates.
        # If the file cannot be opened for writing, AD is still untouched.
        $stage = 'file_lock'
        if ((Get-Acl -LiteralPath $prewrite.IniPath).Sddl -cne $prewrite.IniAcl) {
            throw 'prewrite_state_changed'
        }
        $stream = Open-CheckedGpt -Path $prewrite.IniPath -ExpectedBytes $prewrite.IniBytes
        try {
            $stage = 'ad_update'
            Set-ADObject -Identity $prewrite.GpoDn -Replace @{
                gPCMachineExtensionNames = $expectedExtensions
                versionNumber = $nextVersion
            } -Confirm:$false -ErrorAction Stop

            $stage = 'gpt_update'
            $stream.Position = 0
            $stream.Write($nextIniBytes, 0, $nextIniBytes.Length)
            $stream.SetLength($nextIniBytes.Length)
            $stream.Flush($true)
        } finally {
            $stream.Dispose()
        }

        $stage = 'readback'
        $after = Read-ExactGpo
        if ($after.GpoId -cne $prewrite.GpoId -or
            $after.GpoDn -cne $prewrite.GpoDn -or
            $after.Extensions -cne $expectedExtensions -or
            $after.AdVersion -ne $nextVersion -or
            $after.SysvolVersion -ne $nextVersion -or
            $after.AdAcl -cne $prewrite.AdAcl -or
            $after.DirectoryAcl -cne $prewrite.DirectoryAcl -or
            $after.IniAcl -cne $prewrite.IniAcl -or
            $after.IniText -cne $nextIniText) {
            throw 'gpo_readback_mismatch_stop_before_client_refresh'
        }
        $status = 'applied_readback_passed'
    }

    $result = [pscustomobject]@{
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
        expected_next_version = $nextVersion
        expected_extensions = $expectedExtensions
        ad_version = $after.AdVersion
        sysvol_version = $after.SysvolVersion
        link_enabled = $true
        registry_policy_enabled = $true
    }
} catch {
    # Native error text may contain paths or account details. Emit only a
    # fixed stage and an allowlisted reason; the caller must read back state.
    $knownReasons = @(
        'wrong_dc_host', 'wrong_domain', 'wrong_ou', 'wrong_gpo_status',
        'unexpected_direct_ou_links', 'missing_exact_ou_link',
        'wrong_gpo_object', 'unexpected_gpo_path', 'malformed_extension_list',
        'duplicate_extension_pair', 'unordered_or_duplicate_cse',
        'missing_registry_pair', 'unexpected_laps_tool_pair',
        'wrong_registry_policy', 'gpo_acl_unreadable', 'unsupported_gpt_encoding',
        'malformed_gpt_version', 'invalid_gpo_version',
        'gpo_version_not_synchronized', 'computer_version_overflow',
        'hypothesis_falsified_pair_already_present', 'dry_run_gpo_id_required',
        'prewrite_state_changed', 'gpt_file_changed',
        'gpo_readback_mismatch_stop_before_client_refresh'
    )
    $reason = 'operation_failed'
    if ($knownReasons -ccontains [string]$_.Exception.Message) {
        $reason = [string]$_.Exception.Message
    }
    $result = [pscustomobject]@{
        script_version = $scriptVersion
        status = 'failed_stop'
        range_id = 'SAGEB2LAPS'
        failure_stage = $stage
        reason = $reason
    }
}
$result | ConvertTo-Json -Compress
