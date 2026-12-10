"""Central configuration. Values come from environment variables (.env locally, or the container's environment)."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

DATA_DIR = Path(os.getenv("DATA_DIR", str(ROOT / "var"))).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "herondesk.db"
CHROMA_DIR = DATA_DIR / "chroma"
KB_DIR = ROOT / "kb"
EVAL_DIR = ROOT / "eval"

LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1")
# Two models so the per-model rate limits of free tiers add up; each falls back to the other on 429.
LLM_MODEL_STRONG = os.getenv("LLM_MODEL_STRONG", "openai/gpt-oss-120b")
LLM_MODEL_FAST = os.getenv("LLM_MODEL_FAST", "openai/gpt-oss-20b")
# Optional third model for JSON/text calls only (not tool calling); empty to disable.
LLM_MODEL_EXTRA = os.getenv("LLM_MODEL_EXTRA", "qwen/qwen3.8-27b")
MOCK_LLM = os.getenv("MOCK_LLM", "auto").strip().lower()  # auto | 1 | 0

COMPANY = "Blue Heron Logistics"
ASSISTANT_NAME = "Heron Assist"

# Defaults for runtime settings (editable from the supervisor console, stored in the settings table)
DEFAULT_SETTINGS = {
    "auto_approve_limit": "500",      # ₹ of refunds+vouchers the AI may issue without a human (POL-REF v3 §6)
    "auto_reship_limit": "2000",      # declared value up to which a reship is auto-allowed
    "min_confidence": "0.6",          # below this the QA agent routes to a human
    "llm_enabled": "1",               # console toggle; 0 = rule-based mock agents
    "chaos_tracking": "ok",           # ok | down | stale
    "chaos_partner_app": "ok",        # ok | down
    "chaos_payments": "ok",           # ok | down
}

MAX_GRAPH_STEPS = 45
MAX_QA_REVISIONS = 2
