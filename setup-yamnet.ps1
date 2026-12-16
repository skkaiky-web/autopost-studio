$ErrorActionPreference = 'Stop'
$manifest = Get-Content (Join-Path $PSScriptRoot 'yamnet-provenance.json') -Raw | ConvertFrom-Json
$dir = Join-Path $PSScriptRoot 'vendor/yamnet'
New-Item -ItemType Directory -Force -Path $dir | Out-Null
foreach ($name in 'LICENSE','README.md','yamnet_class_map.csv','yamnet.onnx') {
    $path = Join-Path $dir $name
    $expected = $manifest.sha256.$name
    if (Test-Path -LiteralPath $path) {
        if ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -eq $expected) { continue }
        throw "Existing file differs from the manifest: $name"
    }
    $url = "https://huggingface.co/$($manifest.repo)/resolve/$($manifest.revision)/$name"
    $tmp = "$path.$PID.part"
    try {
        Invoke-WebRequest -Uri $url -OutFile $tmp -UseBasicParsing
        if ((Get-FileHash -LiteralPath $tmp -Algorithm SHA256).Hash -ne $expected) {
            throw "SHA-256 mismatch: $name"
        }
        Move-Item -LiteralPath $tmp -Destination $path
    } finally {
        if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp }
    }
}
Write-Output 'YAMNet verified.'

