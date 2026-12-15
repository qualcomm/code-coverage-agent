# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

# Install CodeCoverageAgent from this package with a Python 3.11 or newer.
# Set $env:PYTHON to choose the interpreter; options are passed to install.py
# (run with --help to list them).
$installer = Join-Path $PSScriptRoot 'install.py'
$check = 'import sys; sys.exit(sys.version_info < (3, 11))'
$candidates = @(
    @{ Exe = 'py'; Prefix = @('-3') },
    @{ Exe = 'python'; Prefix = @() },
    @{ Exe = 'python3'; Prefix = @() }
)
if ($env:PYTHON) {
    $candidates = @(@{ Exe = $env:PYTHON; Prefix = @() })
}
foreach ($candidate in $candidates) {
    $exe = $candidate.Exe
    $prefix = $candidate.Prefix
    if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) {
        continue
    }
    & $exe @prefix -c $check 2>$null
    if ($LASTEXITCODE -eq 0) {
        & $exe @prefix $installer @args
        exit $LASTEXITCODE
    }
}
Write-Host 'CodeCoverageAgent needs Python 3.11 or newer; install it or set PYTHON to its path.'
exit 1
