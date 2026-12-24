"""HFSS report monitoring uses small, synthetic AEDT report fragments."""

import os
import shlex
import sys
import threading
import zipfile
from pathlib import Path
from unittest.mock import Mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from worker import worker


def monitor(tmp_path, events):
    return worker._HfssProgress(
        tmp_path, "nested/model.aedt", lambda line, stream: events.append((stream, line)), threading.Event()
    )


def test_hfss_snapshots_old_reports_and_follows_rewrites_and_temp_move(tmp_path):
    events = []
    folder = tmp_path / "nested/model.aedtresults/design/temp/DV7_S2_V9"
    folder.mkdir(parents=True)
    profile = folder / "profile.txt"
    convergence = folder / "convergence.txt"
    profile.write_text("Name='Initial Meshing'\n")
    tracker = monitor(tmp_path, events)
    tracker.scan()
    assert not events
    profile.write_text("Name='Initial Meshing'\nName='Adaptive Meshing'\nName='Adaptive Pass 1")
    tracker.scan()
    assert events == [("hfss:design/DV7_S2_V9", "[HFSS profile] Name='Adaptive Meshing'")]
    with profile.open("a") as f:
        f.write("'\nName='APIPms'\nName='Adaptive Pass 2'\n"
                r"ProfileFootnote('I(1, 3, \'Max Mag. Delta S\', 0.012, \'%.5f\')', 0)" "\n")
    convergence.write_text("MaxPasses='16'\nConvTarget='0.02'\nIsConverged=false\nc(pn=1, t=111)\n")
    tracker.scan()
    assert len(events) == 8
    convergence.write_text("MaxPasses='16'\nConvTarget='0.02'\nIsConverged=true\nc(pn=1, t=111)\n"
                           "c(pn=2, t=222, dn=0.012)\n")
    tracker.scan()
    assert events[-2:] == [
        ("hfss:design/DV7_S2_V9", "[HFSS convergence] IsConverged=true"),
        ("hfss:design/DV7_S2_V9", "[HFSS convergence] c(pn=2, t=222, dn=0.012)"),
    ]
    moved = folder.rename(folder.parent.parent / folder.name)
    tracker.scan()
    tracker.scan(final=True)
    assert len(events) == 10
    sweep = [
        r"ProfileFootnote('I(1, 0, \'Adaptive Passes converged\')', 0)",
        "Name='Frequency Sweep'", "Name='Solution - Sweep1'",
        "I(0, 'Interpolating HFSS Frequency Sweep, Solving Distributed')",
        r"ProfileItem('', 0, 'I(1, 0, \'Basis Element # 3, Frequency: 1GHz; S Matrix Error = 12.3%\')', false, true)",
        "I(0, 'Discrete HFSS Frequency Sweep')",
        "Name='Frequency - 2.5GHz'",
    ]
    (moved / "profile.txt").write_text("\n".join(sweep))
    tracker.scan()
    assert len(events) == 10 + len(sweep) - 1
    tracker.scan(final=True)
    assert [line for _, line in events[10:]] == [f"[HFSS profile] {line}" for line in sweep]


def test_hfss_scopes_same_variant_to_design_and_retries_locks(tmp_path, monkeypatch):
    events = []
    tracker = monitor(tmp_path, events)
    root = tmp_path / "nested/model.aedtresults"
    for design in ("first", "second"):
        folder = root / design / "DV1_S2_V3"
        folder.mkdir(parents=True)
        (folder / "convergence.txt").write_text("c(dn=2.5e-3, pn=2, t=1001)\n")
    with monkeypatch.context() as m:
        m.setattr(Path, "open", Mock(side_effect=PermissionError))
        tracker.scan()
    assert not events
    tracker.scan()
    assert {stream for stream, _ in events} == {"hfss:first/DV1_S2_V3", "hfss:second/DV1_S2_V3"}
    with monkeypatch.context() as m:
        m.setattr(Path, "open", Mock(side_effect=AssertionError("unchanged reports should not be reopened")))
        tracker.scan()
    assert len(events) == 2


def test_hfss_3d_sibling_files_emit_only_complete_aggregate_passes(tmp_path):
    events = []
    tracker = monitor(tmp_path, events)
    design = tmp_path / "nested/model.aedtresults/Board.results"
    design.mkdir(parents=True)
    stream = "hfss:Board.results/DV7_S2_V9"
    profile = design / "DV7_S2_V9.profile"
    profile.write_text("Name='Initial Meshing'\nName='Adaptive Pass 1'\nName='Adaptive Pass 2'\n")
    conv = design / "DV7_S2_V9.EMConvData"
    conv.write_text(
        "MaxPasses='12'\nConvTarget='0.015'\nIsConverged=false\n"
        "$begin 'QuantityValues'\nPassNo=1\nIntrinsics=''\n"
        "SolvedElements(5.0746e+04, 0.0)\n$end 'QuantityValues'\n"
        "$begin 'QuantityValues'\nPassNo=2\nIntrinsics='Freq=60GHz'\n"
        "SolvedElements(3.0e+04, 0.0)\nMaxMagDeltaS(0.721, 0)\n$end 'QuantityValues'\n"
        "$begin 'QuantityValues'\nPassNo=2\nIntrinsics=''\n"
        "SolvedElements(6.3199e+04, 0.0)\nMaxMagDeltaS(3.00719e-01, 0.0)\n"
    )
    (design / "other.profile").write_text("Name='Adaptive Pass 8'\n")
    tracker.scan()
    assert {s for s, _ in events} == {stream}
    assert (stream, "[HFSS profile] Name='Initial Meshing'") in events
    assert (stream, "[HFSS convergence] ConvTarget='0.015'") in events
    assert [line for _, line in events if "c(pn=" in line] == ["[HFSS convergence] c(pn=1, t=50746)"]
    assert not any("Pass 8" in line for _, line in events)
    with conv.open("a") as f:
        f.write("$end 'QuantityValues'\n")
    tracker.scan()
    assert events[-1] == (stream, "[HFSS convergence] c(pn=2, t=63199, dn=3.00719e-01)")
    count = len(events)
    tracker.scan(final=True)
    assert len(events) == count


def test_hfss_3d_reads_successful_pass_and_frequency_summaries_before_profile(tmp_path):
    events = []
    design = tmp_path / "nested/model.aedtresults/Board.results"
    design.mkdir(parents=True)
    header = "    VersionID HFSS2025\n    NumberFrequencies 1\n    Frequency 26350000000.000000\n"
    summary = header + "    Success 1\n    NumTets 187935\n"
    (design / "DV7_S4_SD1_V9.su").write_text(summary)
    tracker = monitor(tmp_path, events)
    (design / "DV7_S4_SD2_V9.su").write_text(summary)
    (design / "DV7_S4_SD3_V9.su").write_text(header + "    Success 0\n    NumTets 222\n")
    freq = design / "DV7_S8_V9_F17_SU.txt"
    freq.write_text(header)
    tracker.scan()
    assert events == [("hfss:Board.results/DV7_S4_V9", "[HFSS convergence] c(pn=2, t=187935)")]
    freq.write_text(summary)
    tracker.scan()
    assert events[-1] == ("hfss:Board.results/DV7_S8_V9", "[HFSS frequency] 26.35GHz")
    (design / "DV7_S8_V9_F18_SU.txt").write_text(summary)
    (design / "DV7_S8_V9_F19_SU.txt").write_text(summary.replace("26350000000.000000", "NaN"))
    tracker.scan(final=True)
    assert len(events) == 2


def test_hfss_3d_reused_input_replays_only_the_new_sweep(tmp_path):
    events = []
    design = tmp_path / "nested/model.aedtresults/Board.results"
    design.mkdir(parents=True)
    profile = design / "DV7_S2_V9.profile"
    sweep = ("Name='Frequency Sweep'\nName='Solution - Sweep1'\n"
             "I(0, 'Interpolating HFSS Frequency Sweep')\n"
             "ProfileItem('Basis Element # 1, Frequency: 1GHz')\n")
    profile.write_text("Name='Adaptive Pass 1'\n" + sweep)
    tracker = monitor(tmp_path, events)
    tracker.scan()
    assert not events
    with profile.open("a") as f:
        f.write(sweep)
    tracker.scan()
    tracker.scan(final=True)
    assert [line for _, line in events] == ["[HFSS profile] " + line for line in sweep.splitlines()]


def test_hfss_ignores_out_of_workspace_entry(tmp_path):
    events = []
    work = tmp_path / "work"
    work.mkdir()
    outside = tmp_path / "model.aedtresults/design/DV1_S2_V3"
    outside.mkdir(parents=True)
    tracker = worker._HfssProgress(work, "../model.aedt", lambda *args: events.append(args), threading.Event())
    (outside / "profile.txt").write_text("Name='Adaptive Pass 3'\n")
    tracker.scan(final=True)
    assert not events


def test_hfss_locked_input_and_oversized_lines_do_not_create_events(tmp_path, monkeypatch):
    events = []
    folder = tmp_path / "nested/model.aedtresults/design/DV1_S2_V3"
    folder.mkdir(parents=True)
    profile = folder / "profile.txt"
    profile.write_text("Name='Initial Meshing'\n")
    with monkeypatch.context() as m:
        m.setattr(Path, "open", Mock(side_effect=PermissionError))
        tracker = monitor(tmp_path, events)
    tracker.scan(final=True)
    assert not events
    profile.write_text("x" * 4097 + "Name='Initial Meshing'\nName='Adaptive Pass 1'\n")
    tracker.scan()
    assert events == [("hfss:design/DV1_S2_V3", "[HFSS profile] Name='Adaptive Pass 1'")]


def test_hfss_job_flushes_report_written_on_exit(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "system_volume", lambda _: False)
    fake = tmp_path / ("ansysedt.cmd" if os.name == "nt" else "ansysedt")
    if os.name == "nt":
        fake.write_text(f'@echo off\n@"{sys.executable}" report.py\n')
    else:
        fake.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} report.py\n")
        fake.chmod(0o700)
    client = Mock(spec=worker.MasterClient)
    logs = []

    def download(url, dest, cancelled):
        with zipfile.ZipFile(dest, "w") as zf:
            zf.writestr("model.aedt", "")
            zf.writestr("report.py", (
                "from pathlib import Path\n"
                "p = Path('model.aedtresults/design/temp/DV2_S4_V7')\n"
                "p.mkdir(parents=True)\n"
                "(p / 'convergence.txt').write_text('c(pn=2, t=121, dn=0.01)')\n"
            ))

    def request(method, url, payload):
        if url.endswith("/logs"):
            logs.extend(payload["lines"])
        return {"job": {}}

    client.download_file.side_effect = download
    client.json_request.side_effect = request
    worker.execute_job(client, "test", tmp_path / "scratch", {"ansys": {"installed": True, "exe": str(fake)}}, {
        "job_id": 1, "solver": "ansys", "solver_mode": "real", "entry_file": "model.aedt", "timeout_sec": 10,
    })
    assert client.json_request.call_args.args[-1]["status"] == "SUCCEEDED"
    assert [log["line"] for log in logs if log["stream"] == "hfss:design/DV2_S4_V7"] == [
        "[HFSS convergence] c(pn=2, t=121, dn=0.01)"
    ]
