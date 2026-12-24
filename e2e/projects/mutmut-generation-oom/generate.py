"""Make one small source file whose many mutations exhaust the generation worker's memory."""

from pathlib import Path


Path("calc.py").write_text("def count():\n    total = 0\n" + "    total += 1\n" * 2400 + "    return total\n")
