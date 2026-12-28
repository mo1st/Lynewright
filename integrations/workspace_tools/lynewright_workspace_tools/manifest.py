import json
from importlib.resources import files

WORKSPACE_TOOLS_MANIFEST = json.loads(files(__package__).joinpath("lynewright-manifest.json").read_text(encoding="utf-8"))
