# Local PKI for the Windows flasher. Uses Windows PowerShell's .NET Framework
# cryptography so the same steps run with an offline kit.
using namespace System.IO
using namespace System.Security.Cryptography
using namespace System.Security.Cryptography.X509Certificates
using namespace System.Text

function New-MeshRsa {
    param([int]$Size)
    $key = [RSA]::Create()
    if ($key -is [RSACryptoServiceProvider]) { $key.PersistKeyInCsp = $false }
    $key.KeySize = $Size
    return $key
}

function Format-MeshPem {
    param([string]$Type, [byte[]]$Data)
    $encoded = [Convert]::ToBase64String($Data, [Base64FormattingOptions]::InsertLineBreaks).Replace("`r`n", "`n")
    return "-----BEGIN $Type-----`n$encoded`n-----END $Type-----`n"
}

function ConvertTo-MeshDer {
    param([byte]$Tag, [byte[]]$Data)
    $length = $Data.Length
    if ($length -lt 128) { return ,([byte[]](@($Tag, $length) + $Data)) }
    if ($length -lt 256) { return ,([byte[]](@($Tag, 129, $length) + $Data)) }
    if ($length -gt 65535) { throw 'RSA key data is too large.' }
    return ,([byte[]](@($Tag, 130, ($length -shr 8), ($length -band 255)) + $Data))
}

# Windows PowerShell 5.1 does not expose ExportRSAPrivateKey. DER INTEGERs
# are signed, so remove leading padding and insert a zero if the high bit is 1.
function Export-MeshRadioKey {
    param([RSA]$Key)
    $parameters = $Key.ExportParameters($true)
    $encoded = [byte[]]@(2, 1, 0)
    foreach ($part in 'Modulus', 'Exponent', 'D', 'P', 'Q', 'DP', 'DQ', 'InverseQ') {
        $bytes = $parameters.$part
        $i = 0
        while ($i -lt $bytes.Length - 1 -and $bytes[$i] -eq 0) { $i++ }
        if ($i) { $bytes = [byte[]]($bytes[$i..($bytes.Length - 1)]) }
        if ($bytes[0] -band 128) { $bytes = [byte[]](@(0) + $bytes) }
        $encoded += ConvertTo-MeshDer 2 $bytes
    }
    return Format-MeshPem 'RSA PRIVATE KEY' (ConvertTo-MeshDer 48 $encoded)
}

function New-MeshCertificateRequest {
    param([string]$Subject, [RSA]$Key, [int]$Depth)
    $request = [CertificateRequest]::new($Subject, $Key, [HashAlgorithmName]::SHA256, [RSASignaturePadding]::Pkcs1)
    $request.CertificateExtensions.Add([X509BasicConstraintsExtension]::new($true, $true, $Depth, $true))
    $usage = [X509KeyUsageFlags]::KeyCertSign -bor [X509KeyUsageFlags]::CrlSign
    $request.CertificateExtensions.Add([X509KeyUsageExtension]::new($usage, $true))
    $request.CertificateExtensions.Add([X509SubjectKeyIdentifierExtension]::new($request.PublicKey, $false))
    return $request
}

function Get-MeshAuthorityKeyIdentifier {
    param([X509Certificate2]$Issuer)
    # AuthorityKeyIdentifier is a SEQUENCE containing [0] keyIdentifier.
    $ski = [X509SubjectKeyIdentifierExtension]$Issuer.Extensions['2.5.29.14']
    $hex = $ski.SubjectKeyIdentifier
    $identifier = [byte[]]::new($hex.Length / 2)
    for ($i = 0; $i -lt $identifier.Length; $i++) {
        $identifier[$i] = [Convert]::ToByte($hex.Substring(2 * $i, 2), 16)
    }
    return ,(ConvertTo-MeshDer 48 (ConvertTo-MeshDer 128 $identifier))
}

function Add-MeshClientAuth {
    param([CertificateRequest]$Request)
    $purpose = [OidCollection]::new()
    [void]$purpose.Add([Oid]::new('1.3.6.1.5.5.7.3.2'))
    $Request.CertificateExtensions.Add([X509EnhancedKeyUsageExtension]::new($purpose, $false))
}

function New-MeshSerial {
    $serial = [byte[]]::new(16)
    $random = [RandomNumberGenerator]::Create()
    try { $random.GetBytes($serial) } finally { $random.Dispose() }
    $serial[0] = ($serial[0] -band 0x7f) -bor 0x40
    return ,$serial
}

function Get-MeshArchivePassword {
    param([string]$MeshId, [Security.SecureString]$Password)
    $salt = [byte[]]::new(16)
    for ($i = 0; $i -lt $salt.Length; $i++) {
        $salt[$i] = [Convert]::ToByte($MeshId.Substring(2 * $i, 2), 16)
    }
    $plain = [PSCredential]::new('mesh', $Password).GetNetworkCredential().Password
    $kdf = [Rfc2898DeriveBytes]::new($plain, $salt, 600000, [HashAlgorithmName]::SHA256)
    try {
        return ConvertTo-SecureString ([Convert]::ToBase64String($kdf.GetBytes(32))) -AsPlainText -Force
    } finally { $kdf.Dispose() }
}

function New-MeshRoot {
    param([string]$Directory, [Security.SecureString]$Password)
    $meshId = [guid]::NewGuid().ToString('N')
    $key = New-MeshRsa 3072
    $cert = $null
    try {
        $request = New-MeshCertificateRequest "CN=MANET Mesh $meshId, O=MANET" $key 1
        $now = [DateTimeOffset]::UtcNow
        $cert = $request.CreateSelfSigned($now, $now.AddDays(3650))
        [File]::WriteAllText((Join-Path $Directory 'root.pem'), (Format-MeshPem 'CERTIFICATE' $cert.RawData))
        $archivePassword = Get-MeshArchivePassword -MeshId $meshId -Password $Password
        try {
            [File]::WriteAllBytes((Join-Path $Directory 'root.p12'), $cert.Export([X509ContentType]::Pfx, $archivePassword))
        } finally { $archivePassword.Dispose() }
        [File]::WriteAllText((Join-Path $Directory 'mesh-id'), "$meshId`n")
    } finally {
        if ($cert) { $cert.Dispose() }
        $key.Dispose()
    }
}

function Open-MeshRoot {
    param([string]$Directory, [Security.SecureString]$Password)
    $meshId = [File]::ReadAllText((Join-Path $Directory 'mesh-id')).Trim()
    if ($meshId -cnotmatch '\A[0-9a-f]{32}\z') { throw 'Invalid mesh ID.' }
    $pem = [File]::ReadAllText((Join-Path $Directory 'root.pem'))
    $der = [Convert]::FromBase64String($pem.Replace('-----BEGIN CERTIFICATE-----','').Replace('-----END CERTIFICATE-----',''))
    $archivePassword = Get-MeshArchivePassword -MeshId $meshId -Password $Password
    try {
        $root = [X509Certificate2]::new([File]::ReadAllBytes((Join-Path $Directory 'root.p12')),
                                      $archivePassword, [X509KeyStorageFlags]::EphemeralKeySet)
    } finally { $archivePassword.Dispose() }
    try {
        if (-not $root.HasPrivateKey -or
            $root.Subject -cnotin @("CN=MANET Mesh $meshId, O=MANET", "CN=MANET Mesh $meshId") -or
            [Convert]::ToBase64String($root.RawData) -cne [Convert]::ToBase64String($der)) {
            throw 'The mesh ID, root certificate and private key do not match.'
        }
        $now = [DateTimeOffset]::UtcNow
        if ($now.UtcDateTime -lt $root.NotBefore.ToUniversalTime() -or
            $now.AddDays(1095).UtcDateTime -gt $root.NotAfter.ToUniversalTime()) {
            throw 'The mesh CA is outside the validity period for issuing a radio certificate.'
        }
        return @{ MeshId = $meshId; Pem = $pem; Root = $root }
    } catch {
        $root.Dispose()
        throw
    }
}

function Test-MeshOtsOptions {
    param([string]$OtsHost, [string]$BundleHash)
    $labels = $OtsHost.Split('.')
    if ($OtsHost.Length -gt 253 -or $labels[-1] -cnotmatch '[A-Za-z]' -or
        @($labels | Where-Object { $_ -cnotmatch '\A[A-Za-z0-9](?:[-A-Za-z0-9]{0,61}[A-Za-z0-9])?\z' }).Count -gt 0 -or
        ($BundleHash -and $BundleHash -cnotmatch '\A[A-Fa-f0-9]{64}\z')) {
        throw 'OTS requires a mesh DNS name and a 64-digit bundle digest.'
    }
}

function New-MeshRadioFiles {
    # Every radio gets the TAK server's certificate, so it can install OTS
    # later. The bundle digest tells first boot to install it.
    param([string]$Directory, [Security.SecureString]$Password, [string]$OtsHost = 'tak.mesh.local', [string]$BundleHash)
    Test-MeshOtsOptions $OtsHost $BundleHash
    $profile = Open-MeshRoot -Directory $Directory -Password $Password
    $root = $profile.Root
    $key = $null
    $cert = $null
    $serverKey = $null
    $serverCert = $null
    try {
        $now = [DateTimeOffset]::UtcNow
        $end = $now.AddDays(1095)
        $radioId = [guid]::NewGuid().ToString('N')
        $key = New-MeshRsa 2048
        $request = New-MeshCertificateRequest "CN=MANET Radio $radioId" $key 0
        Add-MeshClientAuth $request
        $aki = Get-MeshAuthorityKeyIdentifier $root
        $request.CertificateExtensions.Add([X509Extension]::new('2.5.29.35', $aki, $false))

        $cert = $request.Create($root, $now, $end, (New-MeshSerial))
        $files = [ordered]@{
            'mesh-id' = "$($profile.MeshId)`n"
            'radio-id' = "$radioId`n"
            'root.pem' = $profile.Pem
            'issuer.pem' = Format-MeshPem 'CERTIFICATE' $cert.RawData
            'issuer.key' = Export-MeshRadioKey $key
        }
        $serverKey = New-MeshRsa 2048
        $server = [CertificateRequest]::new('CN=MANET OTS', $serverKey, [HashAlgorithmName]::SHA256, [RSASignaturePadding]::Pkcs1)
        $server.CertificateExtensions.Add([X509BasicConstraintsExtension]::new($false, $false, 0, $true))
        $server.CertificateExtensions.Add([X509KeyUsageExtension]::new([X509KeyUsageFlags]::DigitalSignature, $true))
        $server.CertificateExtensions.Add([X509SubjectKeyIdentifierExtension]::new($server.PublicKey, $false))
        $server.CertificateExtensions.Add([X509Extension]::new('2.5.29.35', $aki, $false))
        $usage = [OidCollection]::new()
        [void]$usage.Add([Oid]::new('1.3.6.1.5.5.7.3.1'))
        $server.CertificateExtensions.Add([X509EnhancedKeyUsageExtension]::new($usage, $false))
        $san = [SubjectAlternativeNameBuilder]::new()
        $san.AddDnsName($OtsHost)
        $server.CertificateExtensions.Add($san.Build())
        $serverCert = $server.Create($root, $now, $now.AddDays(825), (New-MeshSerial))
        $files['ots-host'] = "$OtsHost`n"
        $files['ots-server.pem'] = Format-MeshPem 'CERTIFICATE' $serverCert.RawData
        $files['ots-server.key'] = Export-MeshRadioKey $serverKey
        if ($BundleHash) { $files['ots-bundle.sha256'] = "$($BundleHash.ToLowerInvariant())`n" }
        return $files
    } finally {
        if ($serverCert) { $serverCert.Dispose() }
        if ($serverKey) { $serverKey.Dispose() }
        if ($cert) { $cert.Dispose() }
        if ($key) { $key.Dispose() }
        $root.Dispose()
    }
}

function Add-MeshPkiBlock {
    param([string]$Content, [string]$Directory, [Security.SecureString]$Password, [string]$Fragment,
          [string]$OtsHost = 'tak.mesh.local', [string]$BundleHash)
    $anchor = '# >>> MANET MESH PKI <<<' + "`n"
    if ([regex]::Matches($Content, '(?m)^# >>> MANET MESH PKI <<<$').Count -ne 1 -or -not $Content.Contains($anchor)) {
        throw 'The first-boot template has no unique mesh PKI marker.'
    }
    $block = [File]::ReadAllText($Fragment).Replace("`r`n", "`n")
    $files = New-MeshRadioFiles -Directory $Directory -Password $Password -OtsHost $OtsHost -BundleHash $BundleHash
    $payload = foreach ($name in $files.Keys) {
        "$name $([Convert]::ToBase64String([Encoding]::ASCII.GetBytes($files[$name])))"
    }
    return $Content.Replace($anchor, $block.Replace('__MANET_PKI_FILES__', ($payload -join "`n")))
}
