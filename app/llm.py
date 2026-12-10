"""LLM access for all agents.

- OpenAI-compatible client (Groq by default). Two models: "strong" for planning/resolution, "fast" for
  extraction/writing. Free tiers rate-limit per model, so on a 429 a call retries on the other model.
- If the LLM is disabled, missing or failing, functions return None and the calling agent uses its
  rule-based fallback. The fallback is logged in the trace, so a demo never silently breaks.
"""
import json
import re
import time

from . import config, db, events

_client = None


def _get_client():
    global _client
    if _client is None:
        from openai import OpenAI
        _client = OpenAI(base_url=config.LLM_BASE_URL, api_key=config.LLM_API_KEY, timeout=40, max_retries=0)
    return _client


def available() -> bool:
    if config.MOCK_LLM == "1" or not config.LLM_API_KEY:
        return False
    return db.get_setting("llm_enabled") == "1"


def mode_label() -> str:
    if available():
        short = lambda m: m.split("/")[-1]
        return f"LLM · {short(config.LLM_MODEL_STRONG)} + {short(config.LLM_MODEL_FAST)}"
    return "Mock (rule-based agents)"


def parse_json(text: str | None) -> dict | None:
    if not text:
        return None
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                return None
    return None


def _models(tier: str, with_tools: bool = False) -> list[str]:
    a, b = (config.LLM_MODEL_STRONG, config.LLM_MODEL_FAST) if tier == "strong" else \
        (config.LLM_MODEL_FAST, config.LLM_MODEL_STRONG)
    out = [a, b] if a != b else [a]
    if config.LLM_MODEL_EXTRA and not with_tools and config.LLM_MODEL_EXTRA not in out:
        out.append(config.LLM_MODEL_EXTRA)
    return out


def _complete(case_id: str, agent: str, purpose: str, tier: str, **kwargs):
    """One chat completion with model fallback. Returns the message object or None."""
    from openai import APIError, RateLimitError
    last_err = None
    waited = 0.0
    models = _models(tier, with_tools="tools" in kwargs)
    for attempt, model in enumerate(models * 3):  # rotate models, up to 3 rounds
        t0 = time.time()
        try:
            extra = {"reasoning_effort": "low"} if "gpt-oss" in model else \
                {"reasoning_effort": "none"} if "qwen" in model else {}
            resp = _get_client().chat.completions.create(model=model, extra_body=extra, **kwargs)
            msg = resp.choices[0].message
            usage = getattr(resp, "usage", None)
            db.bump_case(case_id, "llm_calls")
            events.emit(case_id, agent, "llm", f"LLM · {purpose}", {
                "model": model, "seconds": round(time.time() - t0, 2),
                "tokens": getattr(usage, "total_tokens", None),
            })
            return msg
        except RateLimitError as e:
            last_err = f"rate limited on {model}"
            if attempt % len(models) == len(models) - 1:  # all models limited: wait as told (bounded)
                try:
                    wait = float(e.response.headers.get("retry-after", "4"))
                except (TypeError, ValueError, AttributeError):
                    wait = 4.0
                wait = min(max(wait, 1.0), 15.0)
                if waited + wait > 30:
                    break
                events.emit(case_id, agent, "warning", f"Rate limited on all models — waiting {wait:.0f}s")
                time.sleep(wait)
                waited += wait
        except (APIError, Exception) as e:  # network, 5xx, bad request
            last_err = f"{type(e).__name__}: {str(e)[:160]}"
            if "tool" in str(e).lower() and "failed" in str(e).lower():
                break  # malformed tool call; let caller fall back
    events.emit(case_id, agent, "fallback", f"LLM unavailable for {purpose} — using rule-based fallback",
                {"error": last_err})
    return None


def chat_json(case_id: str, agent: str, purpose: str, system: str, user: str, tier: str = "fast",
              max_tokens: int = 900) -> dict | None:
    if not available():
        return None
    msg = _complete(case_id, agent, purpose, tier,
                    messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                    response_format={"type": "json_object"}, max_tokens=max_tokens, temperature=0.2)
    data = parse_json(msg.content if msg else None)
    if msg is not None and data is None:
        events.emit(case_id, agent, "fallback", f"LLM returned invalid JSON for {purpose} — using fallback")
    return data


def chat_text(case_id: str, agent: str, purpose: str, system: str, user: str, tier: str = "fast",
              max_tokens: int = 600) -> str | None:
    if not available():
        return None
    msg = _complete(case_id, agent, purpose, tier,
                    messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                    max_tokens=max_tokens, temperature=0.4)
    if msg is None:
        return None
    return (msg.content or "").strip() or None


def tool_loop(case_id: str, agent: str, purpose: str, system: str, user: str, tools: list[dict],
              call_tool, tier: str = "strong", max_steps: int = 5, max_tokens: int = 900) -> dict | None:
    """Let the model decide which tools to call (OpenAI function calling) until it answers with JSON.

    call_tool(name, args) -> dict runs a tool (already logged/guarded by app.tools).
    Returns the final parsed JSON, or None if the LLM is unavailable (caller falls back to rules).
    """
    if not available():
        return None
    messages = [{"role": "system", "content": system + "\nWhen you have enough information, reply with ONLY the "
                 "final JSON object (no tool call)."}, {"role": "user", "content": user}]
    for step in range(max_steps):
        msg = _complete(case_id, agent, f"{purpose} (step {step + 1})", tier, messages=messages, tools=tools,
                        tool_choice="auto", max_tokens=max_tokens, temperature=0.1)
        if msg is None:
            return None
        if not msg.tool_calls:
            data = parse_json(msg.content)
            if data is None:
                messages.append({"role": "assistant", "content": msg.content or ""})
                messages.append({"role": "user", "content": "Reply with the final JSON object only."})
                continue
            return data
        messages.append({"role": "assistant", "content": msg.content or "",
                         "tool_calls": [{"id": tc.id, "type": "function",
                                         "function": {"name": tc.function.name,
                                                      "arguments": tc.function.arguments}}
                                        for tc in msg.tool_calls]})
        for tc in msg.tool_calls:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            result = call_tool(tc.function.name, args)
            messages.append({"role": "tool", "tool_call_id": tc.id,
                             "content": json.dumps(result, default=str)[:3500]})
    messages.append({"role": "user", "content": "Stop calling tools. Reply with the final JSON object now."})
    msg = _complete(case_id, agent, f"{purpose} (final)", tier, messages=messages, max_tokens=max_tokens,
                    temperature=0.1)
    return parse_json(msg.content) if msg else None
