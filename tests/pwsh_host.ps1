# The long-lived PowerShell behind tests/pwsh_host.py (#886).
#
# Starting pwsh costs about a second, and the first run of a script compiles
# it; together they were most of the ops-script tests' time. This process
# starts once per test process and runs each request in a new runspace, so
# no variable, function or location carries from one request to the next.
# Environment variables and the .NET current directory belong to the process,
# so each request replaces them with its own and they are put back after.
#
# Output is written the way pwsh's console host writes it, to this process's
# own stdout and stderr, which a request uses as a fresh pwsh would use its
# own: the request's pipeline ends in Out-Default with errors merged in, as
# pwsh's top-level pipeline does; the runspace's host (CaptureHost below)
# writes what the console host would write; and [Console] writes and native
# commands write to the same streams directly, so their order is kept.
#
# Protocol: requests come one JSON object per line from the FIFO named by the
# first argument (stdin stays free, as a test's own pwsh would have it):
# {mode: "command"|"file", command, script, args, env, cwd, result, token}.
# The file named by result gets {code}. Then the bytes NUL "fp-pwsh-done:"
# token NUL end the request's output on both stdout and stderr.
param([string]$RequestPipe)
$ErrorActionPreference = 'Stop'
$utf8 = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $utf8
[Console]::InputEncoding = $utf8
$baselineEnv = [Environment]::GetEnvironmentVariables()
$baselineDir = [Environment]::CurrentDirectory

Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Collections.ObjectModel;
using System.Globalization;
using System.IO;
using System.Management.Automation;
using System.Management.Automation.Host;
using System.Security;

namespace FpPwshHost {
    // What pwsh's console host shows on a redirected stdout and stderr.
    public sealed class CaptureHost : PSHost {
        private readonly Guid id = Guid.NewGuid();
        private readonly CaptureUI ui;
        private readonly Version version;
        public CaptureHost(TextWriter output, TextWriter error, PSHostRawUserInterface rawUI, bool virtualTerminal, Version version) {
            ui = new CaptureUI(output, error, rawUI, virtualTerminal);
            this.version = version;
        }
        public override string Name { get { return "ConsoleHost"; } }
        public override Version Version { get { return version; } }
        public override Guid InstanceId { get { return id; } }
        public override PSHostUserInterface UI { get { return ui; } }
        public override CultureInfo CurrentCulture { get { return CultureInfo.CurrentCulture; } }
        public override CultureInfo CurrentUICulture { get { return CultureInfo.CurrentUICulture; } }
        public override void SetShouldExit(int exitCode) { }
        public override void EnterNestedPrompt() { throw new NotSupportedException(); }
        public override void ExitNestedPrompt() { throw new NotSupportedException(); }
        public override void NotifyBeginApplication() { }
        public override void NotifyEndApplication() { }
    }

    public sealed class CaptureUI : PSHostUserInterface {
        private readonly TextWriter output;
        private readonly TextWriter error;
        private readonly PSHostRawUserInterface rawUI;
        private readonly bool virtualTerminal;
        public CaptureUI(TextWriter output, TextWriter error, PSHostRawUserInterface rawUI, bool virtualTerminal) {
            this.output = output;
            this.error = error;
            this.rawUI = rawUI;
            this.virtualTerminal = virtualTerminal;
        }
        public override PSHostRawUserInterface RawUI { get { return rawUI; } }
        public override bool SupportsVirtualTerminal { get { return virtualTerminal; } }
        private bool Styled { get { return virtualTerminal && PSStyle.Instance.OutputRendering != OutputRendering.PlainText; } }
        private static string Prefixed(string style, string label, string message) {
            return style + label + message + PSStyle.Instance.Reset;
        }
        // While set, what would go to stdout goes here instead: the error that
        // ended a command or script is rendered into it and then written to
        // stderr as pwsh reports it.
        public TextWriter Diverted { get; set; }
        private TextWriter Target { get { return Diverted ?? output; } }
        // As the console host does, escape sequences are removed when output
        // is plain text or the terminal is dumb.
        private string Shown(string value) {
            return Styled || string.IsNullOrEmpty(value) ? value : new System.Management.Automation.Internal.StringDecorated(value).ToString(OutputRendering.PlainText);
        }
        public override void Write(string value) { Target.Write(Shown(value)); }
        public override void Write(ConsoleColor foregroundColor, ConsoleColor backgroundColor, string value) { Target.Write(Shown(value)); }
        public override void WriteLine(string value) { Target.Write(Shown(value) + "\n"); }
        public override void WriteErrorLine(string value) { error.Write(Shown(value) + "\n"); }
        public override void WriteWarningLine(string message) { WriteLine(Prefixed(PSStyle.Instance.Formatting.Warning, "WARNING: ", message)); }
        public override void WriteVerboseLine(string message) { WriteLine(Prefixed(PSStyle.Instance.Formatting.Verbose, "VERBOSE: ", message)); }
        public override void WriteDebugLine(string message) { WriteLine(Prefixed(PSStyle.Instance.Formatting.Debug, "DEBUG: ", message)); }
        public override void WriteProgress(long sourceId, ProgressRecord record) { }
        public override string ReadLine() { throw new PSInvalidOperationException("the test host reads no input"); }
        public override SecureString ReadLineAsSecureString() { throw new PSInvalidOperationException("the test host reads no input"); }
        public override Dictionary<string, PSObject> Prompt(string caption, string message, Collection<FieldDescription> descriptions) {
            throw new PSInvalidOperationException("the test host reads no input");
        }
        public override PSCredential PromptForCredential(string caption, string message, string userName, string targetName) {
            throw new PSInvalidOperationException("the test host reads no input");
        }
        public override PSCredential PromptForCredential(string caption, string message, string userName, string targetName,
                PSCredentialTypes allowedCredentialTypes, PSCredentialUIOptions options) {
            throw new PSInvalidOperationException("the test host reads no input");
        }
        public override int PromptForChoice(string caption, string message, Collection<ChoiceDescription> choices, int defaultChoice) {
            throw new PSInvalidOperationException("the test host reads no input");
        }
    }
}
'@

function Set-ProcessEnvironment([Collections.IDictionary]$Values) {
    foreach ($name in @([Environment]::GetEnvironmentVariables().Keys)) {
        if (-not $Values.Contains($name)) { [Environment]::SetEnvironmentVariable([string]$name, $null) }
    }
    foreach ($entry in $Values.GetEnumerator()) {
        [Environment]::SetEnvironmentVariable([string]$entry.Key, [string]$entry.Value)
    }
}

function Write-HostError($Runspace, $HostUI, $ErrorRecord, $Writer) {
    # How pwsh reports the error that ended its command or script: the error
    # view as the host renders it, on stderr, ending in one newline whatever
    # blank line this pwsh version's Out-Default adds after it.
    $shell = [powershell]::Create()
    $rendered = [IO.StringWriter]::new()
    try {
        $shell.Runspace = $Runspace
        $HostUI.UI.Diverted = $rendered
        [void]$shell.AddCommand('Out-Default').Invoke(@($ErrorRecord))
    } finally {
        $HostUI.UI.Diverted = $null
        $shell.Dispose()
    }
    $Writer.Write($rendered.ToString().TrimEnd("`r", "`n") + "`n")
}

function Invoke-Request($Request) {
    $stderr = [Console]::Error
    $code = 0
    Set-ProcessEnvironment $Request.env
    [Environment]::CurrentDirectory = $Request.cwd
    # pwsh's console host turns colour off for TERM=dumb, and NO_COLOR makes
    # its output plain text.
    $virtualTerminal = $Request.env['TERM'] -ne 'dumb'
    $PSStyle.OutputRendering = if ($Request.env.Contains('NO_COLOR')) { 'PlainText' } else { 'Host' }
    $hostUI = [FpPwshHost.CaptureHost]::new([Console]::Out, $stderr, $Host.UI.RawUI, $virtualTerminal, $Host.Version)
    $runspace = [runspacefactory]::CreateRunspace($hostUI)
    $shell = [powershell]::Create()
    try {
        $runspace.Open()
        $runspace.SessionStateProxy.Path.SetLocation([Management.Automation.WildcardPattern]::Escape($Request.cwd)) | Out-Null
        $shell.Runspace = $runspace
        if ($Request.mode -eq 'file') {
            # pwsh -File: the script's own exit N, 0 when it ends without one
            # (whatever a native command it ran returned), 1 when an error
            # ends it. As on pwsh's command line, an argument shaped like
            # -Name names a parameter and every other argument is a literal
            # string.
            $words = foreach ($argument in @($Request.args)) {
                if ($argument -cmatch '^-[A-Za-z_][A-Za-z0-9_]*$') { $argument } else { "'" + $argument.Replace("'", "''") + "'" }
            }
            $call = "& '" + $Request.script.Replace("'", "''") + "' " + ($words -join ' ')
            # One line with no script name, so pwsh's error view gives an error
            # the script writes no position in this wrapper, as with -File.
            [void]$shell.AddScript("`$global:LASTEXITCODE = 0; $call; `$global:__FpPwshLastOk = `$?", $false)
        } else {
            # pwsh -Command: run in the global scope, and fail when the last
            # statement fails ($? is false) or an error ends it.
            [void]$shell.AddScript($Request.command + "`n`$global:__FpPwshLastOk = `$?", $false)
        }
        $shell.Commands.Commands[0].MergeMyResults('Error', 'Output')
        [void]$shell.AddCommand('Out-Default')
        # pwsh -File fails on a script that does not parse before running any
        # of it, and reports the parse error as the error that ended it; the
        # wrapper's & would write it as an error it goes on from.
        $parseErrors = $null
        if ($Request.mode -eq 'file' -and (Test-Path -LiteralPath $Request.script -PathType Leaf)) {
            [void][Management.Automation.Language.Parser]::ParseFile($Request.script, [ref]$null, [ref]$parseErrors)
        }
        try {
            if ($parseErrors) { throw [Management.Automation.ParseException]::new($parseErrors) }
            [void]$shell.Invoke()
            $ok = $runspace.SessionStateProxy.GetVariable('__FpPwshLastOk')
            $exit = $runspace.SessionStateProxy.GetVariable('LASTEXITCODE')
            $code = if ($ok) { 0 } elseif ($Request.mode -eq 'file' -and $exit) { [int]$exit } else { 1 }
        } catch {
            $inner = $_.Exception
            while ($inner -is [Management.Automation.MethodInvocationException] -and $inner.InnerException) { $inner = $inner.InnerException }
            $record = if ($inner -is [Management.Automation.IContainsErrorRecord]) { $inner.ErrorRecord } else { $_ }
            Write-HostError $runspace $hostUI $record $stderr
            $code = 1
        }
    } catch {
        $stderr.Write("pwsh test host: $($_.Exception.Message)`n")
        $code = 1
    } finally {
        $shell.Dispose()
        $runspace.Dispose()
        Set-ProcessEnvironment $baselineEnv
        [Environment]::CurrentDirectory = $baselineDir
    }
    # A process's exit status on Linux is the low byte of the code it exits
    # with, so exit 256 reads as 0 and exit -1 as 255.
    return [ordered]@{ code = $code -band 0xFF }
}

$requests = [IO.StreamReader]::new($RequestPipe, $utf8)
while ($null -ne ($line = $requests.ReadLine())) {
    $request = ConvertFrom-Json -InputObject $line -AsHashtable
    $result = Invoke-Request $request
    [IO.File]::WriteAllText($request.result, (ConvertTo-Json -InputObject $result -Compress), $utf8)
    $done = "`0fp-pwsh-done:$($request.token)`0"
    [Console]::Out.Write($done)
    [Console]::Out.Flush()
    [Console]::Error.Write($done)
    [Console]::Error.Flush()
}
