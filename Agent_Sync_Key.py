from pathlib import Path
from dotenv import dotenv_values, set_key

ROOT = Path(__file__).resolve().parent
key = dotenv_values(ROOT / ".env").get("LLM_API_KEY")

if not key:
    raise SystemExit("Root .env has no LLM_API_KEY")

paths = [
    ROOT / ".agentengine" / name
    for name in ("aer.env", "tool-boot.env")
]

for path in paths:
    if not path.is_file():
        raise SystemExit(f"Missing: {path}")

for path in paths:
    set_key(str(path), "LLM_API_KEY", key, quote_mode="always")
    print(f"Updated {path.name}")

print("Key synced. Restart the app container to apply.")
