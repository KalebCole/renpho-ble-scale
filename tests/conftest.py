import json
from pathlib import Path

CASES = json.loads((Path(__file__).parent / "fixtures" / "frames.json").read_text())
FRAMES = {case["name"]: bytes.fromhex(case["hex"]) for case in CASES}
