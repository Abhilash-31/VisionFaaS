"""O3: 0 -> N -> 0 autoscaling, as a test. Takes about 3 minutes, so it only runs when asked:

    VF_E2E_SCALING=1 .venv/bin/python -m pytest tests/e2e/test_scaling.py -v -s

It runs bench/o3_scaling.py with its defaults (yolo-m, 500 uploads at 50/s, target 10 pods)
and passes when all of that script's checks pass. Run the script directly for the full report.
"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest
from conftest import ROOT

pytestmark = pytest.mark.skipif(os.environ.get("VF_E2E_SCALING") != "1", reason="set VF_E2E_SCALING=1 (takes ~3 min)")


def test_scales_from_zero_to_target_and_back(platform):
    p = subprocess.run([sys.executable, str(ROOT / "bench" / "o3_scaling.py")], cwd=ROOT, text=True,
                       capture_output=True, timeout=1500)
    print(p.stdout)
    assert p.returncode == 0, p.stdout[-3000:] + p.stderr[-2000:]
