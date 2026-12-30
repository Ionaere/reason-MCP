"""Add the 'reason' server to Claude Desktop's config, keeping everything else and a backup."""
import json
import os
import shutil
import sys
import time
from pathlib import Path

cfg = Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
data = {}
if cfg.exists():
    text = cfg.read_text(encoding="utf-8")
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError:
        sys.exit(f"ERROR: cannot read {cfg}; nothing was changed.")
    backup = cfg.with_name(cfg.name + time.strftime(".backup-%Y%m%d-%H%M%S"))
    shutil.copy2(cfg, backup)
    print("backup of the old settings:", backup)
data.setdefault("mcpServers", {})["reason"] = {"command": sys.executable, "args": ["-m", "reason_mcp"]}
cfg.parent.mkdir(parents=True, exist_ok=True)
tmp = cfg.with_name(cfg.name + ".tmp")
tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
if cfg.exists():
    shutil.copymode(cfg, tmp)
os.replace(tmp, cfg)
print("Claude servers:", ", ".join(data["mcpServers"]))
