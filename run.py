"""Run the Instagram Reel Scheduler backend."""
import os
import sys
from pathlib import Path
import uvicorn

# Add project root to path
BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

if __name__ == "__main__":
    env_path = BASE_DIR / ".env"
    if env_path.exists():
        print(f"[INFO] Loading .env from {env_path}")

    req_path = BASE_DIR / "requirements.txt"
    if req_path.exists():
        print(f"[INFO] Requirements: {req_path}")

    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))
    reload = os.getenv("RELOAD", "false").lower() == "true"

    print("=" * 50)
    print("Starting Instagram Reel Scheduler Backend")
    print("=" * 50)
    print(f"Listening on: http://{host}:{port}")
    print("=" * 50)

    uvicorn.run(
        "backend.app:app",
        host=host,
        port=port,
        reload=reload,
        access_log=True,
    )