# Builds and signs the companion APK without Gradle: aapt2 -> javac -> d8 -> zipalign -> apksigner.
# Usage: powershell -ExecutionPolicy Bypass -File android\build_apk.ps1
# Needs JDK 17 and Android SDK (platforms;android-34, build-tools;34.0.0). Locations are read from
# JAVA_HOME / ANDROID_HOME, falling back to %USERPROFILE%\devtools.
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$tools = Join-Path $env:USERPROFILE 'devtools'
$jdk = if ($env:JAVA_HOME) { $env:JAVA_HOME } else { Join-Path $tools 'jdk17' }
$sdk = if ($env:ANDROID_HOME) { $env:ANDROID_HOME } else { Join-Path $tools 'android-sdk' }
$bt = Join-Path $sdk 'build-tools\34.0.0'
$androidJar = Join-Path $sdk 'platforms\android-34\android.jar'
$env:JAVA_HOME = $jdk
$env:Path = "$jdk\bin;$env:Path"
foreach ($p in @("$jdk\bin\javac.exe", "$bt\aapt2.exe", $androidJar)) { if (-not (Test-Path $p)) { throw "Missing $p" } }

function Run($exe, [string[]]$argv) {
    # Tools like keytool log to stderr; only the exit code decides success.
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    & $exe @argv 2>&1 | ForEach-Object { Write-Host "$_" }
    $code = $LASTEXITCODE
    $ErrorActionPreference = $old
    if ($code -ne 0) { throw "$exe failed with exit code $code" }
}

$build = Join-Path $here 'build'
if (Test-Path $build) { Remove-Item $build -Recurse -Force }
New-Item -ItemType Directory -Force "$build\res", "$build\gen", "$build\classes", "$build\dex", "$build\test" | Out-Null

Write-Host '1/6 Unit tests (LinkRouter on the JVM)'
Run "$jdk\bin\javac.exe" @('-encoding', 'UTF-8', '-d', "$build\test", "$here\src\com\bmsmonitor\companion\LinkRouter.java", "$here\test\LinkRouterTest.java")
Run "$jdk\bin\java.exe" @('-cp', "$build\test", 'LinkRouterTest')

Write-Host '2/6 Compiling resources'
Run "$bt\aapt2.exe" @('compile', '--dir', "$here\res", '-o', "$build\res\res.zip")
Run "$bt\aapt2.exe" @('link', '-o', "$build\unsigned.apk", '-I', $androidJar, '--manifest', "$here\AndroidManifest.xml",
    '--java', "$build\gen", '--min-sdk-version', '24', '--target-sdk-version', '34', "$build\res\res.zip")

Write-Host '3/6 Compiling Java'
$sources = @(Get-ChildItem "$here\src", "$build\gen" -Recurse -Filter *.java | ForEach-Object FullName)
Run "$jdk\bin\javac.exe" (@('-encoding', 'UTF-8', '-source', '8', '-target', '8', '-Xlint:-options', '-bootclasspath', $androidJar,
    '-d', "$build\classes") + $sources)

Write-Host '4/6 Dexing'
$classes = @(Get-ChildItem "$build\classes" -Recurse -Filter *.class | ForEach-Object FullName)
Run "$bt\d8.bat" (@('--release', '--min-api', '24', '--lib', $androidJar, '--output', "$build\dex") + $classes)
Copy-Item "$build\unsigned.apk" "$build\with-dex.apk"
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = [System.IO.Compression.ZipFile]::Open("$build\with-dex.apk", 'Update')
try {
    [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, "$build\dex\classes.dex", 'classes.dex') | Out-Null
} finally { $zip.Dispose() }

Write-Host '5/6 Aligning'
Run "$bt\zipalign.exe" @('-f', '-p', '4', "$build\with-dex.apk", "$build\aligned.apk")

Write-Host '6/6 Signing'
$signing = Join-Path $here 'signing'
$ks = Join-Path $signing 'release.jks'
$pwFile = Join-Path $signing 'keystore-password.txt'
if (-not (Test-Path $ks)) {
    New-Item -ItemType Directory -Force $signing | Out-Null
    $pw = -join ((48..57) + (65..90) + (97..122) | Get-Random -Count 24 | ForEach-Object { [char]$_ })
    Set-Content -Path $pwFile -Value $pw -NoNewline
    Run "$jdk\bin\keytool.exe" @('-genkeypair', '-keystore', $ks, '-storepass', $pw, '-keypass', $pw, '-alias', 'bmsalerts',
        '-keyalg', 'RSA', '-keysize', '3072', '-validity', '10000', '-dname', 'CN=BMS Alerts Companion, O=Personal, C=IN')
    Write-Host "Created signing key $ks (password in $pwFile - keep both; updates must use the same key)"
}
$pw = (Get-Content $pwFile -Raw).Trim()
$out = Join-Path (Split-Path $here -Parent) 'dist'
New-Item -ItemType Directory -Force $out | Out-Null
$apk = Join-Path $out 'bms-alerts-companion.apk'
Run "$bt\apksigner.bat" @('sign', '--ks', $ks, '--ks-pass', "pass:$pw", '--ks-key-alias', 'bmsalerts', '--out', $apk, "$build\aligned.apk")
Run "$bt\apksigner.bat" @('verify', '--verbose', $apk)
Write-Host "Signed APK: $apk"
