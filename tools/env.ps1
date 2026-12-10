if (Test-Path .tools/cargo/bin) {
 $env:CARGO_HOME="$PWD\.tools\cargo"
 $env:RUSTUP_HOME="$PWD\.tools\rustup"
 $env:PATH="$env:CARGO_HOME\bin;$env:PATH"
}
if (Test-Path .tools/microsoft.windows.sdk.cpp.x64) {
 $vc=(Get-ChildItem 'C:\Program Files (x86)\Microsoft Visual Studio\*\BuildTools\VC\Tools\MSVC\*' -Directory | Sort-Object Name -Descending | Select-Object -First 1).FullName
 $sdk="$PWD\.tools\microsoft.windows.sdk.cpp\c"
 $lib="$PWD\.tools\microsoft.windows.sdk.cpp.x64\c"
 $inc="$sdk\Include\10.0.26100.0"
 $env:PATH="$vc\bin\Hostx64\x64;$sdk\bin\10.0.26100.0\x64;$env:PATH"
 $env:LIB="$vc\lib\x64;$lib\um\x64;$lib\ucrt\x64"
 $env:INCLUDE="$vc\include;$inc\ucrt;$inc\um;$inc\shared;$inc\winrt"
 $env:CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER="$vc\bin\Hostx64\x64\link.exe"
}
