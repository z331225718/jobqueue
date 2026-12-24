"""Exercise the Worker without a production Master or an AEDT installation."""

import os
import shlex
import sys
import time
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from worker import worker


def test_cancel_on_dispatch_skips_download_and_solver(tmp_path):
    client = Mock(spec=worker.MasterClient)
    client.json_request.side_effect = lambda method, url, payload: (
        {"job": {"cancel_requested": True}} if url.endswith("/started") else {}
    )
    worker.execute_job(client, "node", tmp_path, {}, {"job_id": 1, "solver": "ansys", "solver_mode": "mock"})
    client.download_file.assert_not_called()
    client.upload_file.assert_not_called()
    method, url, payload = client.json_request.call_args.args
    assert (method, url) == ("POST", "/api/jobs/1/complete")
    assert payload["status"] == "CANCELLED" and payload["exit_code"] == 130
    assert payload["cleanup_verified"] and not list(tmp_path.iterdir())


@pytest.mark.parametrize("cancel,force_fallback", [
    (False, False),
    (True, False),
    pytest.param(True, True, marks=pytest.mark.skipif(os.name != "nt", reason="Windows PID tree fallback")),
])
def test_silent_aedt_ignores_legacy_deadline_but_still_accepts_cancel(tmp_path, monkeypatch, cancel, force_fallback):
    # Use the same command path and batch log as AEDT. No solver is installed
    # or discovered here. The normal run stays silent past the legacy limit.
    monkeypatch.setattr(worker, "system_volume", lambda _: False)
    scratch = tmp_path / "scratch"
    if force_fallback:
        monkeypatch.setattr(worker.WinJobObject, "attach", lambda self, pid: False)
    fake = tmp_path / ("ansysedtng.cmd" if os.name == "nt" else "ansysedtng")
    if os.name == "nt":
        fake.write_text(f'@echo off\n@"{sys.executable}" silent.py\n')
    else:
        fake.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} silent.py\n")
        fake.chmod(0o700)
    logs = []

    def download(url, dest, cancelled):
        with zipfile.ZipFile(dest, "w") as zf:
            zf.writestr("project.aedt", "")
            zf.writestr("silent.py", (
                "import time\n"
                "from pathlib import Path\n"
                "Path('_aedt_batch.log').write_text('ready\\n')\n"
                f"time.sleep({12 if cancel else 2})\n"
            ))

    def request(method, url, payload):
        if url.endswith("/started"):
            return {"job": {"cancel_requested": False}}
        if url.endswith("/logs"):
            quiet_after_start = not payload["lines"] and "[AEDT] ready" in logs
            logs.extend(item["line"] for item in payload["lines"])
            return {"cancel_requested": cancel and quiet_after_start}
        return {}

    client = Mock(spec=worker.MasterClient)
    client.download_file.side_effect = download
    client.json_request.side_effect = request
    start = time.monotonic()
    worker.execute_job(client, "node", scratch, {"ansys": {"installed": True, "exe": str(fake)}}, {
        "job_id": 2, "solver": "ansys", "solver_mode": "real", "entry_file": "project.aedt",
        "timeout_sec": 1,
    })
    assert time.monotonic() - start < 9
    method, url, payload = client.json_request.call_args.args
    assert (method, url) == ("POST", "/api/jobs/2/complete")
    assert "[AEDT] ready" in logs
    if force_fallback:
        assert any("PID tree fallback" in line for line in logs)
        assert not any("PID tree termination failed" in line for line in logs)
    assert payload["cleanup_verified"] and not list(scratch.iterdir())
    if cancel:
        assert payload["status"] == "CANCELLED" and payload["exit_code"] == 130
        client.upload_file.assert_not_called()
    else:
        assert payload["status"] == "SUCCEEDED" and payload["exit_code"] == 0
        assert not any("Timeout, stopping solver" in line for line in logs)
        client.upload_file.assert_called_once()
