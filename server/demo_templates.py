"""Realistic EDA/CAE demo simulation project generator for instant LAN testing."""

from __future__ import annotations

import re
import tempfile
import time
from pathlib import Path

from .config import DEMO_ROOT
from .storage import normalize_relative_path, validate_operator_path, validate_path_under_root


def _sanitize_name(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", (raw or "engineer").strip())[:64].strip(".") or "engineer"
    try:
        return normalize_relative_path(cleaned)
    except ValueError:
        return f"_{cleaned}"


def create_demo_project(
    solver: str, submit_user: str, *, root: Path | None = None,
) -> tuple[Path, str, str, str]:
    """Create a realistic input directory for the chosen solver and return (dir, entry_file, extra_args, job_name)."""
    solver_l = solver.lower().strip()
    prefix = {
        "hspice": "hspice_ddr5_dq",
        "ansys": "ansys_pcie5_via",
        "sigrity": "sigrity_vdd_pdn",
        "ads": "ads_lna_28ghz",
    }.get(solver_l)
    if prefix is None:
        raise ValueError(f"Unsupported demo solver: {solver}")

    demo_root = validate_operator_path(root if root is not None else DEMO_ROOT, allow_create=True)
    user_dir = validate_path_under_root(demo_root / _sanitize_name(submit_user), demo_root, allow_create=True)
    ts = time.strftime("%H%M%S")
    proj_dir = Path(tempfile.mkdtemp(dir=user_dir, prefix=f"{prefix}_{ts}_"))

    if solver_l == "hspice":
        (proj_dir / "models").mkdir()
        (proj_dir / "models" / "tx_driver.inc").write_text(
            "* DDR5 DQ Driver IBIS-like behavioral macro\n"
            ".subckt ddr5_drv in out vdd vss\n"
            "Rdrv in out 34.0\n"
            "Cpad out vss 0.45p\n"
            ".ends ddr5_drv\n",
            encoding="utf-8",
        )
        (proj_dir / "ddr5_dq_channel.sp").write_text(
            "* DDR5 6400MT/s DQ Channel Transient & Eye Margin Deck\n"
            ".option post=2 probe=1 accurate=1\n"
            ".include 'models/tx_driver.inc'\n"
            "Vdd vdd 0 1.1\n"
            "Vin in 0 pulse(0 1.1 0 35p 35p 120p 312.5p)\n"
            "Xtx in dq_tx vdd 0 ddr5_drv\n"
            "Wline dq_tx 0 dq_rx 0 N=1 L=0.085\n"
            "Crx dq_rx 0 0.38p\n"
            ".tran 2p 10n\n"
            ".measure tran eye_height_mv find v(dq_rx) at=2.5n\n"
            ".end\n",
            encoding="utf-8",
        )
        return proj_dir, "ddr5_dq_channel.sp", "", f"DDR5_DQ_Eye_{ts}"

    if solver_l == "ansys":
        (proj_dir / "stackup.xml").write_text(
            "<stackup name='Megtron7_12L'>\n"
            "  <layer name='TOP' type='signal' thickness_mm='0.035' dk='3.42'/>\n"
            "  <layer name='L2_GND' type='plane' thickness_mm='0.035'/>\n"
            "  <dielectric er='3.38' df='0.0021' thickness_mm='0.100'/>\n"
            "</stackup>\n",
            encoding="utf-8",
        )
        (proj_dir / "pcie_gen5_via_transition.aedt").write_text(
            "$begin 'AnsoftProject'\n"
            "  Name='pcie_gen5_via_transition'\n"
            "  Product='HFSS'\n"
            "  SolutionType='DrivenTerminal'\n"
            "  MaxFreqGHz=40.0\n"
            "  DeltaS=0.015\n"
            "$end 'AnsoftProject'\n",
            encoding="utf-8",
        )
        return proj_dir, "pcie_gen5_via_transition.aedt", "Setup1:Sweep", f"HFSS_PCIe5_Via_{ts}"

    if solver_l == "sigrity":
        (proj_dir / "run_powersi.tcl").write_text(
            "# Cadence Sigrity PowerSI Batch TCL\n"
            "sigrity::set_freq_range -start 1e6 -stop 5e9 -points 201\n"
            "sigrity::run_pdn_impedance -net VDD_CORE\n"
            "sigrity::export_touchstone -file vdd_core_pdn.snp\n",
            encoding="utf-8",
        )
        (proj_dir / "vdd_core_pdn.spd").write_text(
            "[SigritySPD]\n"
            "Board=AI_Accelerator_Mainboard_RevC\n"
            "TargetNet=VDD_CORE\n"
            "RefNet=GND\n"
            "TargetImpedance_mOhm=0.85\n",
            encoding="utf-8",
        )
        return proj_dir, "vdd_core_pdn.spd", "-tcl run_powersi.tcl", f"Sigrity_PDN_Sweep_{ts}"

    (proj_dir / "substrate.subst").write_text(
        "<Substrate name='RO4350B'>\n"
        "  <Dielectric er='3.48' tand='0.0037' h_mil='10'/>\n"
        "</Substrate>\n",
        encoding="utf-8",
    )
    (proj_dir / "lna_28ghz_sparam.net").write_text(
        "; Keysight ADS Netlist - 28GHz mmWave LNA\n"
        "Options ResourceUsage=yes\n"
        "S_Param:SP1 Start=20 GHz Stop=36 GHz Step=0.25 GHz\n"
        "Port:P1 n_in 0 Num=1 Z=50 Ohm\n"
        "Port:P2 n_out 0 Num=2 Z=50 Ohm\n",
        encoding="utf-8",
    )
    return proj_dir, "lna_28ghz_sparam.net", "", f"ADS_28GHz_LNA_{ts}"
