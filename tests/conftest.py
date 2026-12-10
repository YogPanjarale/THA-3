"""Run every test against a throwaway data dir and the rule-based (mock) agents — no API key or network needed."""
import os
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="herondesk-test-")
os.environ["MOCK_LLM"] = "1"
