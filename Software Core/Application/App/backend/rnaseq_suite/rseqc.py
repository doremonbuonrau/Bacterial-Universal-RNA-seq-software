"""Resolve the pinned Portable gene-body tool or a separately installed RSeQC."""
from pathlib import Path
import shutil
import sys


def gene_body_command(*, coverage_only: bool = False, workers: int = 1) -> list[str]:
    bundled = Path(__file__).resolve().parents[2] / "tools" / "RSeQC-5.0.5" / "geneBody_coverage.py"
    if bundled.is_file():
        return [sys.executable, str(bundled)] + (["--bra-coverage-only", "--bra-workers", str(max(1, workers))] if coverage_only else [])
    installed = shutil.which("geneBody_coverage.py")
    return [installed] if installed else []
