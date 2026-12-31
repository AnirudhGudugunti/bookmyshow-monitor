# TEST ONLY: builds the stand-in com.bt.bms app used to verify the hand-off on an emulator.
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$tools = Join-Path $env:USERPROFILE 'devtools'
$jdk = if ($env:JAVA_HOME) { $env:JAVA_HOME } else { Join-Path $tools 'jdk17' }
$sdk = if ($env:ANDROID_HOME) { $env:ANDROID_HOME } else { Join-Path $tools 'android-sdk' }
$bt = Join-Path $sdk 'build-tools\34.0.0'; $jar = Join-Path $sdk 'platforms\android-34\android.jar'
$env:JAVA_HOME = $jdk
$b = Join-Path $here 'build'; if (Test-Path $b) { Remove-Item $b -Recurse -Force }
New-Item -ItemType Directory -Force "$b\classes", "$b\dex" | Out-Null
& "$bt\aapt2.exe" link -o "$b\u.apk" -I $jar --manifest "$here\AndroidManifest.xml"; if ($LASTEXITCODE) { throw 'aapt2' }
& "$jdk\bin\javac.exe" -source 8 -target 8 -Xlint:-options -bootclasspath $jar -d "$b\classes" "$here\src\com\bt\bms\StubActivity.java"; if ($LASTEXITCODE) { throw 'javac' }
& "$bt\d8.bat" --min-api 24 --lib $jar --output "$b\dex" (Get-ChildItem "$b\classes" -Recurse -Filter *.class).FullName; if ($LASTEXITCODE) { throw 'd8' }
Add-Type -AssemblyName System.IO.Compression.FileSystem
$z = [IO.Compression.ZipFile]::Open("$b\u.apk", 'Update'); [IO.Compression.ZipFileExtensions]::CreateEntryFromFile($z, "$b\dex\classes.dex", 'classes.dex') | Out-Null; $z.Dispose()
& "$bt\zipalign.exe" -f -p 4 "$b\u.apk" "$b\a.apk"
$ks = "$b\stub.jks"
cmd /c ""$jdk\bin\keytool.exe" -genkeypair -keystore "$ks" -storepass stubstub -keypass stubstub -alias s -keyalg RSA -keysize 2048 -validity 365 -dname CN=stub 2>nul"
& "$bt\apksigner.bat" sign --ks $ks --ks-pass pass:stubstub --out "$b\bms-stub.apk" "$b\a.apk"; if ($LASTEXITCODE) { throw 'sign' }
Write-Host "Stub APK: $b\bms-stub.apk"

