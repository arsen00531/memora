# Run from project root with PowerShell 7.4+ after a debug build.
# This test starts at the Tauri window event, without moving the system pointer.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
$testRoot = Join-Path $PWD 'build'
if (!(Test-Path $testRoot)) { throw 'Build the engine and debug app first.' }
$envForTest = @{
    MEMORA_TEST_DROP = '1'
    MEMORA_TEST_DB = Join-Path $testRoot ("drop-" + [guid]::NewGuid() + ".sqlite")
    WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS = '--force-renderer-accessibility'
}
$app = Start-Process -FilePath "$PWD\src-tauri\target\debug\memora.exe" -Environment $envForTest -WindowStyle Hidden -PassThru
$engine = $null
try {
    $deadline = (Get-Date).AddSeconds(30)
    do {
        Start-Sleep -Milliseconds 500
        $app.Refresh()
        if ($app.HasExited) { throw 'Memora closed during the test.' }
        if (!$app.MainWindowHandle) { continue }
        $window = [System.Windows.Automation.AutomationElement]::FromHandle($app.MainWindowHandle)
        $controls = $window.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
        $names = $controls | ForEach-Object { $_.Current.Name }
        if (($names -like '*m015 Разбор*') -and ($names -like '*m001 Проба*') -and
            ($names -like '*logo.svg*') -and ($names -contains 'Библиотека 2')) {
            $child = @(Get-CimInstance Win32_Process -Filter "ParentProcessId = $($app.Id) AND Name = 'engine.exe'")
            if ($child.Count -ne 1) { throw 'Expected one Memora engine.' }
            $engine = Get-Process -Id $child[0].ProcessId
            Write-Output 'OK: one engine, two materials and an unsupported file warning'
            return
        }
    } while ((Get-Date) -lt $deadline)
    throw 'Expected two imported materials and a warning for logo.svg.'
} finally {
    if (!$app.HasExited) {
        $null = $app.CloseMainWindow()
        if (!$app.WaitForExit(8000)) { throw 'Memora did not close in time.' }
    }
    if ($engine) {
        if (!$engine.WaitForExit(5000)) { throw 'The engine remained active after window close.' }
        Write-Output 'OK: engine exited after window close'
    }
}
