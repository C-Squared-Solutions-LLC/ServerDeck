# Builds ServerDeck.apk without Android Studio or Gradle: aapt2 (resources) -> javac -> d8 (dex) ->
# zipalign -> apksigner. Needs a JDK 17 and an Android SDK with build-tools 35 + platform 35:
#     powershell -File build.ps1 -Tools C:\path\to\android [-DefaultUrl https://deck.example.com:7443] [-Out ServerDeck.apk]
# <Tools>\jdk, <Tools>\sdk. The signing key is made on the first build (<Tools>\serverdeck.jks, its password in
# <Tools>\serverdeck.jks.pass) - keep both: updates must be signed with the same key, or Android refuses them.
param([Parameter(Mandatory)][string]$Tools, [string]$DefaultUrl = "", [string]$Out = "",
      [int]$VersionCode = 1, [string]$VersionName = "1.0")
$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
$jdk = "$Tools\jdk\bin"
$bt = "$Tools\sdk\build-tools\35.0.0"
$jar = "$Tools\sdk\platforms\android-35\android.jar"
$b = "$here\build"
if (-not $Out) { $Out = "$b\ServerDeck.apk" }
Remove-Item $b -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force "$b\gen", "$b\classes", "$b\dex", "$here\res\mipmap-xxxhdpi" | Out-Null
Copy-Item "$here\..\web\icon-192.png" "$here\res\mipmap-xxxhdpi\ic_launcher.png" -Force

function Run($exe) { & $exe @args; if ($LASTEXITCODE) { throw "$(Split-Path $exe -Leaf) failed ($LASTEXITCODE)" } }

# the address the app opens on first start (empty: it asks)
Copy-Item "$here\src" "$b\src" -Recurse -Force
$main = Get-ChildItem "$b\src" -Recurse -Filter MainActivity.java | Select-Object -First 1
[IO.File]::WriteAllText($main.FullName, [IO.File]::ReadAllText($main.FullName).Replace("__DEFAULT_URL__", $DefaultUrl),
                        (New-Object Text.UTF8Encoding $false))      # no BOM: javac rejects it

Run "$bt\aapt2.exe" compile --dir "$here\res" -o "$b\res.zip"
Run "$bt\aapt2.exe" link -o "$b\base.apk" -I $jar --manifest "$here\AndroidManifest.xml" --java "$b\gen" "$b\res.zip" `
    --min-sdk-version 26 --target-sdk-version 34 --version-code $VersionCode --version-name $VersionName
$java = @(Get-ChildItem "$b\src", "$b\gen" -Recurse -Filter *.java | ForEach-Object FullName)
Run "$jdk\javac.exe" --release 11 -encoding UTF-8 -classpath $jar -d "$b\classes" "-Xlint:-options" @java
$classes = @(Get-ChildItem "$b\classes" -Recurse -Filter *.class | ForEach-Object FullName)
$env:JAVA_HOME = "$Tools\jdk"
Run "$bt\d8.bat" --release --lib $jar --min-api 26 --output "$b\dex" @classes

# classes.dex into the APK
Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
Copy-Item "$b\base.apk" "$b\unsigned.apk"
$zip = [System.IO.Compression.ZipFile]::Open("$b\unsigned.apk", "Update")
[void][System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, "$b\dex\classes.dex", "classes.dex")
$zip.Dispose()
Run "$bt\zipalign.exe" -p -f 4 "$b\unsigned.apk" "$b\aligned.apk"

$ks = "$Tools\serverdeck.jks"
$passFile = "$ks.pass"
if (-not (Test-Path $ks)) {
    $pw = -join ((48..57) + (65..90) + (97..122) | Get-Random -Count 32 | ForEach-Object { [char]$_ })
    Set-Content $passFile $pw -Encoding ascii -NoNewline
    Run "$jdk\keytool.exe" -genkeypair -keystore $ks "-storepass:file" $passFile "-keypass:file" $passFile -alias serverdeck `
        -keyalg RSA -keysize 3072 -validity 10000 -dname "CN=ServerDeck"
}
Run "$bt\apksigner.bat" sign --ks $ks --ks-pass "file:$passFile" --ks-key-alias serverdeck --out $Out "$b\aligned.apk"
Run "$bt\apksigner.bat" verify $Out
Write-Host "built $Out"
