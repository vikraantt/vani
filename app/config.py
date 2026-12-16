"""Central configuration. Secrets come from .env (never commit it)."""
import os
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)

CLIENTS_FILE = ROOT / "clients.yaml"
CLIENT_SECRET_FILE = ROOT / os.getenv("GOOGLE_CLIENT_SECRET_FILE", "client_secret.json")
TOKEN_FILE = ROOT / "token.json"

if not CLIENT_SECRET_FILE.exists() and os.getenv("GOOGLE_CLIENT_SECRET_JSON", "").strip():
    CLIENT_SECRET_FILE.write_text(os.getenv("GOOGLE_CLIENT_SECRET_JSON", "").strip(), encoding="utf-8")
if not TOKEN_FILE.exists() and os.getenv("GOOGLE_TOKEN_JSON", "").strip():
    TOKEN_FILE.write_text(os.getenv("GOOGLE_TOKEN_JSON", "").strip(), encoding="utf-8")

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_CHAT_MODEL = os.getenv("GROQ_CHAT_MODEL", "openai/gpt-oss-120b")
GROQ_FALLBACK_MODEL = os.getenv("GROQ_FALLBACK_MODEL", "openai/gpt-oss-20b")
GROQ_NOTES_MODEL = os.getenv("GROQ_NOTES_MODEL", "qwen/qwen3.8-27b")  # meeting notes + MoM (own rate budget)
GROQ_STT_MODEL = os.getenv("GROQ_STT_MODEL", "whisper-large-v3-turbo")            # English-only mode
GROQ_STT_ACCURATE_MODEL = os.getenv("GROQ_STT_ACCURATE_MODEL", "whisper-large-v3")  # Hindi + English mode
LANG_MODE = os.getenv("LANG_MODE", "hi-en")  # hi-en = Hindi+English in, English out; en = English only

PORT = int(os.getenv("PORT", "8765"))

DEMO_CLIENT = "Demo Client (synthetic)"
INTERNAL_CLIENT = "Internal Call (our team)"


def is_internal(name: str | None) -> bool:
    return name == INTERNAL_CLIENT


def load_clients() -> list[dict]:
    """The Internal Call entry, clients from clients.yaml, plus the built-in synthetic demo client."""
    clients: list[dict] = [{"name": INTERNAL_CLIENT, "internal": True, "brand_terms": []}]
    if CLIENTS_FILE.exists():
        raw = yaml.safe_load(CLIENTS_FILE.read_text(encoding="utf-8")) or {}
        for c in raw.get("clients") or []:
            if c and c.get("name"):
                c.setdefault("brand_terms", [])
                clients.append(c)
    clients.append({"name": DEMO_CLIENT, "demo": True, "brand_terms": ["northpeak"]})
    return clients


def get_client(name: str) -> dict | None:
    return next((c for c in load_clients() if c["name"] == name), None)


def snapshot_path(name: str) -> Path:
    safe = "".join(ch if ch.isalnum() else "_" for ch in name).strip("_").lower()
    return DATA_DIR / f"{safe}.json"
