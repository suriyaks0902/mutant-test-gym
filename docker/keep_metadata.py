"""keep_metadata.py save|restore DIST: keep a package's dist-info (METADATA, entry_points.txt)
after `pip uninstall`, without RECORD, so importlib.metadata.version() and entry points work
while the code itself is imported from the mounted source. No package files are kept."""
import shutil
import sys
from importlib.metadata import distribution
from pathlib import Path

SAVE = Path("/tmp/kept-dist-info")
cmd, dist = sys.argv[1], sys.argv[2]
if cmd == "save":
    d = Path(distribution(dist)._path)  # the .dist-info directory
    keep = {"METADATA", "entry_points.txt", "top_level.txt"}
    SAVE.mkdir()
    (SAVE / "name").write_text(d.name)
    (SAVE / "parent").write_text(str(d.parent))
    for f in d.iterdir():
        if f.name in keep:
            shutil.copy(f, SAVE / f.name)
else:
    dst = Path((SAVE / "parent").read_text()) / (SAVE / "name").read_text()
    dst.mkdir()
    for f in SAVE.iterdir():
        if f.name not in ("name", "parent"):
            shutil.copy(f, dst / f.name)
    shutil.rmtree(SAVE)
