# 在 Windows 板外构建，传入目标设备平台库、SDK 构建工具和自己的签名库。
param(
    [Parameter(Mandatory)][string]$AndroidJar,
    [Parameter(Mandatory)][string]$Tools,
    [Parameter(Mandatory)][int]$Api,
    [Parameter(Mandatory)][string]$KeyStore,
    [Parameter(Mandatory)][string]$Output
)
$ErrorActionPreference = 'Stop'
if (!$env:DESKTOP_STORE_PASS) { throw '请设置签名库口令环境变量 DESKTOP_STORE_PASS 后重试。' }
function Run($exe) {
    & $exe @args
    if ($LASTEXITCODE) { throw "$exe 执行失败，请根据上方错误检查工具和输入后重试。" }
}
$work = Join-Path $Output ([guid]::NewGuid().ToString('N'))
New-Item -Type Directory "$work/classes" | Out-Null
$apk = Join-Path $Output 'desktop.apk'
Run javac -encoding UTF-8 -classpath $AndroidJar -d "$work/classes" "$PSScriptRoot/Desktop.java"
Run jar cf "$work/classes.jar" -C "$work/classes" .
Run java -cp "$Tools/lib/d8.jar" com.android.tools.r8.D8 --lib $AndroidJar --min-api $Api --output $work "$work/classes.jar"
Run "$Tools/aapt2.exe" link -I $AndroidJar --manifest "$PSScriptRoot/AndroidManifest.xml" --min-sdk-version $Api --target-sdk-version $Api -o "$work/base.apk"
Run jar uf "$work/base.apk" -C $work classes.dex
Run "$Tools/zipalign.exe" -f 4 "$work/base.apk" "$work/aligned.apk"
Run java -jar "$Tools/lib/apksigner.jar" sign --ks $KeyStore --ks-pass env:DESKTOP_STORE_PASS --out $apk "$work/aligned.apk"
Run java -jar "$Tools/lib/apksigner.jar" verify $apk
Get-FileHash $apk
