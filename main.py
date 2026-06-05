import sys
import os
from pathlib import Path

# Allow running as `python main.py` from the inventory-sync directory
sys.path.insert(0, str(Path(__file__).parent))

# Load .env if present (local dev only — GitHub Actions uses Secrets)
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / '.env')
except ImportError:
    pass

from src.sync import run_sync

if __name__ == '__main__':
    run_sync()
