"""Optional native factory fixtures are never distributed in the source tree."""

from pathlib import Path
import unittest


def requires_templates(*families):
    root = Path(__file__).resolve().parents[1] / "assets/pro-3.5-cli/assets"
    names = {"Pro": "blank-project.json", "Stu": "blank-project-stu.json"}
    missing = [names[family] for family in families if not (root / names[family]).exists()]
    return unittest.skipIf(bool(missing), "Requires external factory template(s): " + ", ".join(missing))
