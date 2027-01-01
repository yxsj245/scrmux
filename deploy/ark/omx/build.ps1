# 在 Windows 上使用本机 NDK；API 取自待部署实例，OpenMAX 头文件使用 AOSP 提供的目录。
param(
    [Parameter(Mandatory)][string]$Headers,
    [Parameter(Mandatory)][int]$Api,
    [Parameter(Mandatory)][string]$Output
)
$ErrorActionPreference = 'Stop'
$bin = Join-Path $env:ANDROID_NDK_HOME 'toolchains/llvm/prebuilt/windows-x86_64/bin'
if (!(Test-Path "$Headers/OMX_Component.h") -or !(Test-Path "$bin/../sysroot/usr/lib/arm-linux-androideabi/$Api")) {
    throw '未找到 OpenMAX 头文件或目标 API 的 32 位库，请核实目录和目标系统后重试。'
}
& "$bin/clang++.exe" "--target=armv7a-linux-androideabi$Api" -std=c++20 -shared -fPIC -O2 -Wall -Werror `
    -static-libstdc++ "-I$Headers" '-Wl,-soname,libOmxCore.so,-z,defs,-z,now,-z,relro,--exclude-libs,ALL' `
    -llog "$PSScriptRoot/core.cpp" -o "$Output/libOmxCore.so"
if ($LASTEXITCODE) { throw '生成 OMX 核心失败，请核对上方 NDK 错误后重试。' }
$symbols = & "$bin/llvm-nm.exe" -D --defined-only "$Output/libOmxCore.so"
foreach ($symbol in 'Init','Deinit','GetHandle','FreeHandle','GetRolesOfComponent','ComponentNameEnum') {
    if (!($symbols -match " T OMX_$symbol$")) { throw "缺少 OMX_$symbol 导出，请核实构建配置后重试。" }
}
Get-FileHash "$Output/libOmxCore.so"
