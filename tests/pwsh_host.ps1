# The long-lived PowerShell behind tests/pwsh_host.py (#886).
#
# Starting pwsh costs about a second, and the first run of a script compiles
# it; together they were most of the ops-script tests' time. This process
# starts once per test process and runs each request in a new runspace, so
# no variable, function or location carries from one request to the next.
# Environment variables and the .NET current directory belong to the process,
# so each request replaces them with its own and they are put back after.
#
# Protocol: stdin carries one JSON request per line: {mode: "command"|"file",
# command, script, args, env, cwd, result, token}. The file named by result
# gets {stdout, stderr, code}, and then the line "fp-pwsh-done <token>" is
# printed. Nothing else is read from this process's
# stdout, so stray output cannot be taken for a result.
$ErrorActionPreference = 'Stop'
$utf8 = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $utf8
[Console]::InputEncoding = $utf8
$baselineEnv = [Environment]::GetEnvironmentVariables()
$baselineDir = [Environment]::CurrentDirectory

function Set-ProcessEnvironment([Collections.IDictionary]$Values) {
    foreach ($name in @([Environment]::GetEnvironmentVariables().Keys)) {
        if (-not $Values.Contains($name)) { [Environment]::SetEnvironmentVariable([string]$name, $null) }
    }
    foreach ($entry in $Values.GetEnumerator()) {
        [Environment]::SetEnvironmentVariable([string]$entry.Key, [string]$entry.Value)
    }
}

function ConvertTo-Text($Record) {
    # How the console host would print each record pwsh -File or -Command writes.
    if ($Record -is [Management.Automation.InformationRecord]) {
        $data = $Record.MessageData
        if ($data -is [Management.Automation.HostInformationMessage]) {
            return @{ Text = [string]$data.Message; NewLine = -not $data.NoNewLine }
        }
        return @{ Text = [string]$data; NewLine = $true }
    }
    if ($Record -is [Management.Automation.WarningRecord]) { return @{ Text = "WARNING: $($Record.Message)"; NewLine = $true } }
    if ($Record -is [Management.Automation.VerboseRecord]) { return @{ Text = "VERBOSE: $($Record.Message)"; NewLine = $true } }
    if ($Record -is [Management.Automation.DebugRecord]) { return @{ Text = "DEBUG: $($Record.Message)"; NewLine = $true } }
    if ($Record -is [string]) { return @{ Text = $Record; NewLine = $true } }
    return @{ Text = ($Record | Out-String).TrimEnd("`r", "`n"); NewLine = $true }
}

function Invoke-Request($Request) {
    $stdout = [Text.StringBuilder]::new()
    $stderr = [Text.StringBuilder]::new()
    $code = 0
    $runspace = [runspacefactory]::CreateRunspace()
    $shell = [powershell]::Create()
    # Collected as they come, so what ran before a terminating error is kept.
    $records = [Management.Automation.PSDataCollection[psobject]]::new()
    try {
        Set-ProcessEnvironment $Request.env
        [Environment]::CurrentDirectory = $Request.cwd
        $runspace.Open()
        $runspace.SessionStateProxy.Path.SetLocation([Management.Automation.WildcardPattern]::Escape($Request.cwd)) | Out-Null
        $shell.Runspace = $runspace
        if ($Request.mode -eq 'file') {
            # pwsh -File: the script's own exit code, 0 when it ends without
            # one, 1 when an error ends it. As on pwsh's command line, an
            # argument shaped like -Name names a parameter and every other
            # argument is a literal string.
            $words = foreach ($argument in @($Request.args)) {
                if ($argument -cmatch '^-[A-Za-z_][A-Za-z0-9_]*$') { $argument } else { "'" + $argument.Replace("'", "''") + "'" }
            }
            $call = "& '" + $Request.script.Replace("'", "''") + "' " + ($words -join ' ')
            [void]$shell.AddScript("`$global:LASTEXITCODE = 0; $call *>&1")
        } else {
            # pwsh -Command: run in the global scope, and fail when the last
            # statement fails ($? is false) or an error ends it.
            $body = ". {`n" + $Request.command + "`n`$global:__FpPwshLastOk = `$?`n} *>&1"
            [void]$shell.AddScript($body, $false)
        }
        $shell.Invoke($null, $records)
        if ($Request.mode -eq 'file') {
            $exit = $runspace.SessionStateProxy.GetVariable('LASTEXITCODE')
            $code = if ($null -eq $exit) { 0 } else { [int]$exit }
        } else {
            $code = if ($runspace.SessionStateProxy.GetVariable('__FpPwshLastOk')) { 0 } else { 1 }
        }
    } catch {
        $inner = $_.Exception
        while ($inner -is [Management.Automation.MethodInvocationException] -and $inner.InnerException) { $inner = $inner.InnerException }
        [void]$stderr.AppendLine($inner.Message)
        $code = 1
    } finally {
        foreach ($record in $records) {
            if ($record -is [Management.Automation.ErrorRecord]) {
                [void]$stderr.AppendLine(($record | Out-String).TrimEnd("`r", "`n"))
                continue
            }
            $text = ConvertTo-Text $record
            if ($text.NewLine) { [void]$stdout.AppendLine($text.Text) } else { [void]$stdout.Append($text.Text) }
        }
        foreach ($record in $shell.Streams.Error) { [void]$stderr.AppendLine(($record | Out-String).TrimEnd("`r", "`n")) }
        $shell.Dispose()
        $runspace.Dispose()
        Set-ProcessEnvironment $baselineEnv
        [Environment]::CurrentDirectory = $baselineDir
    }
    return [ordered]@{ stdout = $stdout.ToString(); stderr = $stderr.ToString(); code = $code }
}

while ($null -ne ($line = [Console]::In.ReadLine())) {
    $request = ConvertFrom-Json -InputObject $line -AsHashtable
    $result = Invoke-Request $request
    [IO.File]::WriteAllText($request.result, (ConvertTo-Json -InputObject $result -Compress), $utf8)
    [Console]::Out.WriteLine("fp-pwsh-done $($request.token)")
    [Console]::Out.Flush()
}
