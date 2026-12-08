# Separate read-only GPO observation for the exact SAGEB2LAPS DC01.
# Run only through a verified, inventory-bound WinRM session. No credential is
# accepted here. Do not treat the range_id field as proof of the WinRM route.
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [guid] $ExpectedGpoId
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

try {
    if ($env:COMPUTERNAME -ine 'DC01') { throw 'wrong_dc_host' }
    Import-Module ActiveDirectory -ErrorAction Stop
    Import-Module GroupPolicy -ErrorAction Stop

    $domainName = 'willow.test'
    $domainDn = 'DC=willow,DC=test'
    $ouDn = 'OU=Laps,DC=willow,DC=test'
    $gpoName = 'Managed Workstations'
    $policyKey = 'HKLM\Software\Policies\Microsoft Services\AdmPwd'

    $domain = Get-ADDomain -Current LocalComputer
    if ($domain.DNSRoot -ine $domainName -or $domain.DistinguishedName -ine $domainDn) {
        throw 'wrong_domain'
    }
    $ou = Get-ADOrganizationalUnit -Identity $ouDn
    if ($ou.DistinguishedName -ine $ouDn) { throw 'wrong_ou' }
    $gpo = Get-GPO -Name $gpoName -Domain $domainName
    $gpoId = $gpo.Id.ToString('B').ToUpperInvariant()
    if ($gpoId -cne $ExpectedGpoId.ToString('B').ToUpperInvariant() -or
        $gpo.DisplayName -cne $gpoName) { throw 'wrong_gpo' }

    $gpoDn = "CN=$gpoId,CN=Policies,CN=System,$domainDn"
    $ad = Get-ADObject -Identity $gpoDn -Properties displayName,gPCMachineExtensionNames,gPCFileSysPath,versionNumber
    $expectedPath = "\\$domainName\SysVol\$domainName\Policies\$gpoId"
    if ($ad.DistinguishedName -ine $gpoDn -or $ad.displayName -cne $gpoName -or
        [string]$ad.gPCFileSysPath -ine $expectedPath) { throw 'wrong_gpo_object' }

    $links = @((Get-GPInheritance -Target $ouDn -Domain $domainName).GpoLinks)
    $linkEnabled = ($links.Count -eq 1 -and $links[0].GpoId -eq $gpo.Id -and
        $links[0].Enabled -eq $true -and
        $gpo.GpoStatus -notin @('AllSettingsDisabled', 'ComputerSettingsDisabled'))
    $policies = @(Get-GPRegistryValue -Guid $gpo.Id -Domain $domainName -Key $policyKey -ValueName 'AdmPwdEnabled')
    $registryEnabled = ($policies.Count -eq 1 -and $policies[0].Type -eq 'DWord' -and
        [int]$policies[0].Value -eq 1)

    $iniPath = Join-Path $expectedPath 'GPT.INI'
    $iniBytes = [System.IO.File]::ReadAllBytes($iniPath)
    if ($iniBytes.Length -eq 0 -or $iniBytes -contains 0) { throw 'unsupported_gpt_encoding' }
    $iniText = [System.Text.Encoding]::GetEncoding('iso-8859-1').GetString($iniBytes)
    $versionMatches = [regex]::Matches($iniText, '(?im)^Version=([0-9]+)\r?$')
    if ($versionMatches.Count -ne 1) { throw 'malformed_gpt_version' }
    $adVersion = [long]0
    $sysvolVersion = [long]0
    if (-not [long]::TryParse([string]$ad.versionNumber, [ref]$adVersion) -or
        -not [long]::TryParse($versionMatches[0].Groups[1].Value, [ref]$sysvolVersion) -or
        $adVersion -lt 0 -or $adVersion -gt 4294967295 -or
        $sysvolVersion -lt 0 -or $sysvolVersion -gt 4294967295) {
        throw 'invalid_gpo_version'
    }

    [ordered]@{
        range_id = 'SAGEB2LAPS'
        domain = [string]$domain.DNSRoot
        ou_dn = [string]$ou.DistinguishedName
        gpo_name = [string]$gpo.DisplayName
        gpo_id = $gpoId
        link_enabled = [bool]$linkEnabled
        registry_policy_enabled = [bool]$registryEnabled
        extensions = [string]$ad.gPCMachineExtensionNames
        ad_version = $adVersion
        sysvol_version = $sysvolVersion
    } | ConvertTo-Json -Compress
} catch {
    [Console]::Out.WriteLine('{"status":"failed"}')
    exit 1
}
