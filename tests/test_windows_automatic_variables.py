"""Shipped PowerShell must never assign PowerShell's read-only automatic variables.

A Windows setup report stopped at "Connecting USB" with only "Cannot overwrite variable Error because it is
read-only or constant." The launcher runs bootstrap.ps1 with ``powershell.exe -File``, which runs the script's
top level in the session (global) scope, where ``$Error`` is a constant. The USB-handoff failure path did
``$error = New-Object Exception "USB handoff failed ..."`` at that level, so the assignment itself threw and
replaced the real reason. Inside a function the same line creates a harmless local, which is why only some
failure paths were masked; the guard rejects every such assignment so the next one cannot slip in.

No PowerShell is needed: this is a static scan of every tracked .ps1 file (code only: comments, string literals
and here-strings are skipped).
"""

from pathlib import Path
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]

# Read-only or constant automatic variables. $null is deliberately absent: `$null = <expr>` discards output.
READ_ONLY = ('Error', 'Host', 'true', 'false', 'PID', 'HOME', 'ExecutionContext', 'ShellId', 'PSVersionTable',
             'PSHOME', 'PSCulture', 'PSUICulture')
NAMES = '|'.join(READ_ONLY)
ASSIGNMENT = re.compile(r'(?i)(?<![\w$`])\$(?:global:|script:|local:)?(' + NAMES + r')\b\s*(?:[+\-*/%]?=)(?!=)')
LOOP_VARIABLE = re.compile(r'(?i)\bforeach\s*\(\s*\$(' + NAMES + r')\b\s+in\b')
CAPTURE_PARAMETER = re.compile(r'(?i)-(?:ErrorVariable|OutVariable|WarningVariable|InformationVariable|'
                               r'PipelineVariable|ev|ov|wv|iv|pv)\s+(' + NAMES + r')\b')
CAPTURE_PARAMETER_QUOTED = re.compile(r'(?i)-(?:ErrorVariable|OutVariable|WarningVariable|InformationVariable|'
                                      r'PipelineVariable|ev|ov|wv|iv|pv)\s+([\'"])(' + NAMES + r')\1')


def powershell_files():
    listed = subprocess.run(['git', 'ls-files', '*.ps1', '*.psm1'], cwd=ROOT, check=True,
                            capture_output=True, text=True).stdout.split()
    return [ROOT / name for name in listed]


def code_lines(text):
    """Yield (line number, code-only text, raw line): strings blanked, comments and here-strings dropped."""
    in_block_comment = False
    here_end = None
    for number, raw in enumerate(text.splitlines(), 1):
        if here_end:
            if raw.lstrip().startswith(here_end):
                here_end = None
            continue
        out, quote, i = [], None, 0
        while i < len(raw):
            char = raw[i]
            if in_block_comment:
                if raw.startswith('#>', i):
                    in_block_comment = False
                    i += 2
                else:
                    i += 1
                continue
            if quote:
                if quote == '"' and char == '`':
                    i += 2
                    continue
                if char == quote:
                    if quote == "'" and raw.startswith("''", i):
                        i += 2
                        continue
                    quote = None
                    out.append(char)
                else:
                    out.append(' ')
                i += 1
                continue
            if raw.startswith('<#', i):
                in_block_comment = True
                i += 2
                continue
            if char == '#':
                break
            if raw.startswith('@"', i) or raw.startswith("@'", i):
                if raw[i + 2:].strip() == '':
                    here_end = raw[i + 1] + '@'
                    break
            if char in ('"', "'"):
                quote = char
            out.append(char)
            i += 1
        yield number, ''.join(out), raw


def violations(text):
    found = []
    for number, code, raw in code_lines(text):
        for pattern, kind in ((ASSIGNMENT, 'assignment'), (LOOP_VARIABLE, 'foreach variable'),
                              (CAPTURE_PARAMETER, 'capture parameter')):
            for match in pattern.finditer(code):
                found.append((number, kind, match.group(1), raw.strip()[:160]))
        # Quoted capture names are blanked in `code`; check them on the raw line.
        for match in CAPTURE_PARAMETER_QUOTED.finditer(raw.split('#', 1)[0]):
            found.append((number, 'capture parameter', match.group(2), raw.strip()[:160]))
    return found


class ReadOnlyAutomaticVariableTests(unittest.TestCase):
    def test_the_scan_sees_the_shipped_setup_scripts(self):
        names = {path.relative_to(ROOT).as_posix() for path in powershell_files()}
        for required in ('scripts/release/bootstrap.ps1', 'scripts/release/console.ps1', 'run.ps1', 'usbipd.ps1'):
            self.assertIn(required, names)

    def test_detector_catches_the_reported_pattern(self):
        for line in ('            $error = New-Object Exception "USB handoff failed"',
                     'else { $error = New-Object TimeoutException $message; throw $error }',
                     '$ERROR = $null', 'foreach ($error in $items) { }', 'Get-Item x -ErrorVariable Error',
                     "Get-Item x -ErrorVariable 'Error'", '$script:host = 1', '$true = 0'):
            self.assertTrue(violations(line), line)

    def test_detector_ignores_safe_lookalikes(self):
        for line in ('$null = Invoke-Thing', '$failure = New-Object Exception "x"', '$ErrorActionPreference = "Stop"',
                     '$errorCount = 1', 'if ($Error.Count -eq 0) { }', 'Write-Host "$error = text"',
                     "Write-Host '$error = text'", '# $error = New-Object Exception', '$x = $Error[0]',
                     '$hostBinary = (Get-Process -Id $PID).Path', '$homeDir = $HOME', '<# $error = 1 #> $ok = 1',
                     "$text = @'\n$error = 1\n'@"):
            self.assertEqual(violations(line), [], line)

    def test_no_shipped_powershell_assigns_a_read_only_automatic_variable(self):
        problems = []
        for path in powershell_files():
            for number, kind, name, text in violations(path.read_text(encoding='utf-8-sig')):
                problems.append('%s:%d %s of $%s: %s' % (path.relative_to(ROOT).as_posix(), number, kind, name, text))
        self.assertEqual(problems, [], 'read-only automatic variables must never be assigned:\n' + '\n'.join(problems))


if __name__ == '__main__':
    unittest.main()
