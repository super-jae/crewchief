#!/usr/bin/env python3
"""Bundle the engine into the app page: app/index.src.html -> dist/index.html."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
files = {"relay.py": (ROOT / "engine/relay.py").read_text(), "muse_bridge.py": (ROOT / "engine/muse_bridge.py").read_text()}
for t in sorted((ROOT / "engine/templates").glob("*.md")):
    files[f"templates/{t.name}"] = t.read_text()
blob = json.dumps(files).replace("<", "\\u003c")
version = hashlib.sha256(blob.encode()).hexdigest()[:12]
src = (ROOT / "app/index.src.html").read_text()
assert "__ENGINE_FILES__" in src and "__ENGINE_VERSION__" in src and "__FLAVOR__" in src
# Two apps from one page: Crew Chief, and Crew Chief Muse (Glimmer 1.5 on Muse Inference as the only local model).
for flavor, out_path, title in (("standard", "dist/index.html", "Crew Chief"), ("muse", "dist/muse/index.html", "Crew Chief Muse")):
    out = src.replace("__ENGINE_FILES__", blob).replace("__ENGINE_VERSION__", version).replace("__FLAVOR__", flavor)
    if flavor == "muse":
        out = out.replace("<title>Crew Chief</title>", f"<title>{title}</title>").replace("<h1>Crew Chief</h1>", f"<h1>{title}</h1>")
    (ROOT / out_path).parent.mkdir(parents=True, exist_ok=True)
    (ROOT / out_path).write_text(out)
    print(f"{out_path}  {len(out):,} bytes  engine {version}  ({title})")
