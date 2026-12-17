"""Dynamic LAN onboarding kits (worker_kit.zip, cli_kit.zip, install_worker.ps1)."""

from __future__ import annotations

import io
import json
import zipfile

from .config import CLI_SCRIPT_PATH, WORKER_SCRIPT_PATH


def build_worker_kit_zip(master_url: str) -> bytes:
    """Build a zero-dependency Windows Compute Worker zip pre-configured with master_url."""
    buf = io.BytesIO()
    worker_code = WORKER_SCRIPT_PATH.read_text(encoding="utf-8")

    default_cfg = {
        "server_url": master_url,
        "poll_interval_sec": 1.5,
        "heartbeat_interval_sec": 2.0,
        "tags": ["windows", "lan", "eda"],
        "solvers": {
            "ansys": {
                "exe": "",
                "env_prefixes": ["ANSYSEM_ROOT", "AWP_ROOT", "ANSYS"],
                "env_vars": ["ANSYSEM_ROOT261", "ANSYSEM_ROOT252", "ANSYSEM_ROOT251", "ANSYSEM_ROOT242", "ANSYSEM_ROOT241", "AWP_ROOT261"],
                "rel_candidates": [
                    "ansysedt.exe",
                    "Win64/ansysedt.exe",
                    "AnsysEM/ansysedt.exe",
                    "AnsysEM/Win64/ansysedt.exe",
                    "ansysedtng.exe",
                    "Win64/ansysedtng.exe",
                    "AnsysEM/ansysedtng.exe",
                    "AnsysEM/Win64/ansysedtng.exe",
                ],
                "glob_patterns": [
                    "Program Files/ANSYS Inc/v*/AnsysEM/ansysedt.exe",
                    "Program Files/AnsysEM/v*/Win64/ansysedt.exe",
                    "*/ANSYS Inc/v*/AnsysEM/ansysedt.exe",
                    "ANSYS Inc/v*/AnsysEM/ansysedt.exe",
                    "Program Files/ANSYS Inc/v*/AnsysEM/ansysedtng.exe",
                    "Program Files/AnsysEM/v*/Win64/ansysedtng.exe",
                ],
                "cmd_template": "\"{exe}\" -Ng -WaitForLicense -AutoExtract -LogFile \"_aedt_batch.log\" -Auto -BatchSolve \"{entry_file}\"",
            },
            "sigrity": {
                "exe": "",
                "env_prefixes": ["SIGRITY_EDA_DIR", "SIGRITY", "CDSROOT"],
                "env_vars": ["SIGRITY_EDA_DIR", "CDSROOT"],
                "rel_candidates": ["tools/bin/PowerSI.exe", "tools/bin/Speed2000.exe", "bin/PowerSI.exe"],
                "glob_patterns": ["Cadence/Sigrity*/tools/bin/PowerSI.exe"],
                "cmd_template": "\"{exe}\" -b \"{entry_file}\"",
            },
            "ads": {
                "exe": "",
                "env_prefixes": ["HPEESOF_DIR", "ADS_"],
                "env_vars": ["HPEESOF_DIR"],
                "rel_candidates": ["bin/hpeesofsim.exe", "bin/ads.exe"],
                "glob_patterns": ["Program Files/Keysight/ADS*/bin/hpeesofsim.exe"],
                "cmd_template": "\"{exe}\" \"{entry_file}\"",
            },
            "hspice": {
                "exe": "",
                "env_prefixes": ["HSPICE", "SYNOPSYS"],
                "env_vars": ["HSPICE_HOME", "SYNOPSYS_HSPICE"],
                "rel_candidates": ["WIN64/hspice.exe", "bin/hspice.exe", "hspice.exe"],
                "glob_patterns": ["synopsys/Hspice*/WIN64/hspice.exe"],
                "cmd_template": "\"{exe}\" -i \"{entry_file}\" -o \"{entry_stem}\" -mt {cores}",
            },
        },
    }

    start_bat = (
        "@echo off\r\n"
        "setlocal\r\n"
        "cd /d \"%~dp0\"\r\n"
        "echo ======================================================\r\n"
        f"echo   JobQueue LAN Compute Worker - Master: {master_url}\r\n"
        "echo   Zero-Residue Mode: ON (scratch wiped after every job)\r\n"
        "echo ======================================================\r\n"
        "where python >nul 2>&1\r\n"
        "if %ERRORLEVEL%==0 (\r\n"
        f"    python worker.py --server \"{master_url}\" %*\r\n"
        "    goto :done\r\n"
        ")\r\n"
        "where py >nul 2>&1\r\n"
        "if %ERRORLEVEL%==0 (\r\n"
        f"    py -3 worker.py --server \"{master_url}\" %*\r\n"
        "    goto :done\r\n"
        ")\r\n"
        "echo [ERROR] Python 3 not found in PATH. Please install Python 3.10+.\r\n"
        "pause\r\n"
        ":done\r\n"
    )

    readme_txt = (
        "JobQueue Windows LAN Compute Worker Kit\r\n"
        "========================================\r\n"
        f"Master Server: {master_url}\r\n\r\n"
        "1. Unzip this folder on any Windows machine in the LAN.\r\n"
        "2. (Optional) Edit worker_config.json to fill real executable paths for Ansys/Sigrity/ADS/HSPICE.\r\n"
        "   If left empty, built-in prototype simulation engines run automatically for end-to-end testing.\r\n"
        "3. Double-click start_worker.bat to join the cluster!\r\n"
        "   All simulation files run in an isolated temp folder and are completely erased after results return.\r\n"
    )

    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("jobqueue_worker/worker.py", worker_code)
        zf.writestr("jobqueue_worker/worker_config.json", json.dumps(default_cfg, indent=2, ensure_ascii=False))
        zf.writestr("jobqueue_worker/start_worker.bat", start_bat)
        zf.writestr("jobqueue_worker/README.txt", readme_txt)

    return buf.getvalue()


def build_cli_kit_zip(master_url: str, api_token: str = "", username: str = "") -> bytes:
    """Build a zero-dependency LSF bsub/bjobs/bhosts/bkill/bpeek CLI kit for Windows Server operator PCs."""
    buf = io.BytesIO()
    cli_code = CLI_SCRIPT_PATH.read_text(encoding="utf-8")

    cfg: dict[str, str] = {"server_url": master_url}
    if api_token:
        cfg["api_token"] = api_token
    if username:
        cfg["username"] = username

    def _bat(subcmd: str) -> str:
        return (
            "@echo off\r\n"
            "setlocal\r\n"
            f"set \"JOBQUEUE_SERVER={master_url}\"\r\n"
            "where python >nul 2>&1\r\n"
            "if %ERRORLEVEL%==0 (\r\n"
            f"    python \"%~dp0bsub.py\" {subcmd} %*\r\n"
            "    exit /b %ERRORLEVEL%\r\n"
            ")\r\n"
            f"py -3 \"%~dp0bsub.py\" {subcmd} %*\r\n"
        )

    readme = (
        "JobQueue Operator Server CLI Kit (LSF bsub compatible)\r\n"
        "======================================================\r\n"
        f"Master Server: {master_url}\r\n\r\n"
        "Examples:\r\n"
        "  bsub -s hspice -d D:\\sims\\ddr5 -e top.sp -n 4 --wait\r\n"
        "  bjobs\r\n"
        "  bhosts\r\n"
        "  bpeek -f 1001\r\n"
        "  bkill 1001\r\n"
    )

    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("jobqueue_cli/bsub.py", cli_code)
        zf.writestr("jobqueue_cli/cli_config.json", json.dumps(cfg, indent=2))
        zf.writestr("jobqueue_cli/bsub.bat", _bat("submit"))
        zf.writestr("jobqueue_cli/bjobs.bat", _bat("jobs"))
        zf.writestr("jobqueue_cli/bhosts.bat", _bat("hosts"))
        zf.writestr("jobqueue_cli/bkill.bat", _bat("kill"))
        zf.writestr("jobqueue_cli/bpeek.bat", _bat("peek"))
        zf.writestr("jobqueue_cli/README.txt", readme)

    return buf.getvalue()


def build_install_worker_ps1(master_url: str) -> str:
    """Return a PowerShell one-liner bootstrap script that downloads worker_kit.zip and starts the worker."""
    return (
        "$ErrorActionPreference = 'Stop'\r\n"
        f"$MasterUrl = '{master_url}'\r\n"
        "$Dest = Join-Path $env:LOCALAPPDATA 'JobQueueWorker'\r\n"
        "$ZipPath = Join-Path $env:TEMP 'jobqueue_worker_kit.zip'\r\n"
        "Write-Host \"[JobQueue] Downloading LAN worker kit from $MasterUrl ...\" -ForegroundColor Cyan\r\n"
        "Invoke-WebRequest -Uri \"$MasterUrl/api/bootstrap/worker_kit.zip\" -OutFile $ZipPath -UseBasicParsing\r\n"
        "if (Test-Path $Dest) { Remove-Item -Recurse -Force $Dest }\r\n"
        "Expand-Archive -Path $ZipPath -DestinationPath $Dest -Force\r\n"
        "Remove-Item $ZipPath -Force\r\n"
        "$WorkerDir = Join-Path $Dest 'jobqueue_worker'\r\n"
        "Write-Host \"[JobQueue] Starting Zero-Residue Compute Worker in $WorkerDir ...\" -ForegroundColor Green\r\n"
        "Set-Location $WorkerDir\r\n"
        "& python worker.py --server $MasterUrl\r\n"
    )
