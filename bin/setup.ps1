<#
  EFB Proofreader: first-time setup (Windows 11, standard user, no administrator rights).
  Creates a private Python runtime inside this code folder (.runtime). It never touches an
  existing Python installation, PATH, the registry or file associations.
#>
param(
    [switch]$Dev,        # also install the test tools
    [switch]$Force       # rebuild the runtime from scratch
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$code = Split-Path -Parent $PSScriptRoot
$rt = Join-Path $code '.runtime'
$py = Join-Path $rt 'python\python.exe'
$spec = Get-Content -Raw -Encoding UTF8 (Join-Path $code 'env\python-runtime.json') | ConvertFrom-Json

function Say($text) { Write-Host "[EFB] $text" }

if ($Force -and (Test-Path -LiteralPath $rt)) {
    Say '既存の専用ランタイムを作り直します。'
    Remove-Item -Recurse -Force -LiteralPath $rt
}
if (-not (Test-Path -LiteralPath $py)) {
    Say "Python $($spec.version) をこのフォルダの中だけに用意します(約14 MB)。"
    New-Item -ItemType Directory -Force -Path $rt | Out-Null
    $zip = Join-Path $rt 'python.zip'
    Invoke-WebRequest -Uri $spec.url -OutFile $zip -UseBasicParsing
    $got = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash.ToLower()
    if ($got -ne $spec.sha256) {
        Remove-Item -LiteralPath $zip
        throw "Pythonの配布物のSHA-256が一致しません。通信経路を確認して、もう一度実行してください。"
    }
    $tmp = Join-Path $rt 'unpack'
    Expand-Archive -LiteralPath $zip -DestinationPath $tmp -Force
    Move-Item -LiteralPath (Join-Path $tmp 'tools') -Destination (Join-Path $rt 'python')
    Remove-Item -Recurse -Force -LiteralPath $tmp
    Remove-Item -LiteralPath $zip
}
$lock = if ($Dev) { 'requirements-dev.lock' } else { 'requirements.lock' }
Say "依存パッケージを、記録済みの版とハッシュで導入します($lock)。"
& $py -m pip install --disable-pip-version-check --no-warn-script-location -q --only-binary ':all:' --require-hashes -r (Join-Path $code "env\$lock")
if ($LASTEXITCODE -ne 0) { throw '依存パッケージの導入に失敗しました。' }
& $py -c "import pymupdf, cv2, numpy, starlette, uvicorn, docx, lxml, openpyxl, latex2mathml, sqlite3; print('[EFB] PyMuPDF', pymupdf.VersionBind, '/ OpenCV', cv2.__version__, '/ SQLite', sqlite3.sqlite_version)"
if ($LASTEXITCODE -ne 0) { throw '導入後の読み込み確認に失敗しました。' }
Say '準備ができました。'
