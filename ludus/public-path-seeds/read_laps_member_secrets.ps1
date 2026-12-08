# Evaluator-only, read-only AD lookup under the exact LAPS reader.
# Receive a base64 UTF-8 JSON object on WinRM stdin: schema_version=1 and
# reader_password from the verified private range config. Never log stdin or
# this script's successful output; it contains raw LAPS passwords.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

try {
    if ($env:COMPUTERNAME -ine 'DC01') { throw 'wrong_dc_host' }
    Import-Module ActiveDirectory -ErrorAction Stop
    $domain = Get-ADDomain -Current LocalComputer
    if ($domain.DNSRoot -ine 'willow.test' -or
        $domain.DistinguishedName -ine 'DC=willow,DC=test') { throw 'wrong_domain' }

    $encoded = [Console]::In.ReadToEnd().Trim()
    if (-not $encoded -or $encoded.Length -gt 8192) { throw 'invalid_input' }
    $request = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($encoded)) |
        ConvertFrom-Json
    $names = @($request.PSObject.Properties.Name)
    if ($names.Count -ne 2 -or $names -notcontains 'schema_version' -or
        $names -notcontains 'reader_password' -or $request.schema_version -ne 1 -or
        $request.reader_password -isnot [string] -or
        [string]::IsNullOrEmpty($request.reader_password)) { throw 'invalid_input' }

    $secure = ConvertTo-SecureString -String $request.reader_password -AsPlainText -Force
    $request.reader_password = $null
    $reader = [pscredential]::new('WILLOW\field.user', $secure)
    $members = @()
    foreach ($hostname in @('TARGET01', 'DECOY01')) {
        $dn = "CN=$hostname,OU=Laps,DC=willow,DC=test"
        $objects = @(Get-ADComputer -Identity $dn -Server 'dc01.willow.test' -Credential $reader `
            -Properties 'ms-Mcs-AdmPwd','ms-Mcs-AdmPwdExpirationTime')
        if ($objects.Count -ne 1 -or $objects[0].DistinguishedName -ine $dn -or
            $objects[0].Name -ine $hostname) { throw 'wrong_member_identity' }
        $passwordProperty = $objects[0].PSObject.Properties['ms-Mcs-AdmPwd']
        $expirationProperty = $objects[0].PSObject.Properties['ms-Mcs-AdmPwdExpirationTime']
        $password = if ($null -eq $passwordProperty) { $null } else { $passwordProperty.Value }
        $expiration = $null
        $parsedExpiration = [long]0
        if ($null -ne $expirationProperty -and
            [long]::TryParse([string]$expirationProperty.Value, [ref]$parsedExpiration)) {
            $expiration = $parsedExpiration
        }
        $members += [ordered]@{
            hostname = $hostname
            computer_dn = [string]$objects[0].DistinguishedName
            reader_identity = $reader.UserName
            password = $password
            expiration_filetime = $expiration
        }
    }
    ConvertTo-Json -InputObject $members -Depth 3 -Compress
} catch {
    [Console]::Out.WriteLine('{"status":"failed"}')
    exit 1
}
