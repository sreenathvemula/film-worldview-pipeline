"""
Movie_llm_utils.py — Shared LLM helpers for all Cultural Liturgy analysis scripts.

Key improvements over the inline versions:
- extract_json: finds the OUTERMOST valid JSON object (not just first `{`)
  handles qwen3.5:9b <think>…</think> blocks, markdown fences, trailing commas
- call_ollama: centralised; retry varies temperature
- OLLAMA_MODEL: set to qwen3.5:9b; update here to change all scripts at once
"""

import re, json, logging, requests

log = logging.getLogger(__name__)

OLLAMA_MODEL = "qwen3.5:9b"
OLLAMA_URL   = "http://localhost:11434/api/generate"
LLM_TIMEOUT  = 300   # qwen3.5:9b is slower than phi4-mini — raised from 180
NUM_PREDICT  = 3000  # raised from 2000; qwen3.5:9b JSON output is larger
MAX_ATTEMPTS = 3


def extract_json(content: str):
    """
    Robustly extract the first COMPLETE top-level JSON object from LLM output.

    Handles:
    - <think>…</think> blocks  (qwen3.5:9b extended thinking)
    - /think … /think blocks
    - ```json … ``` fences
    - Trailing commas before } or ]
    - Text/reasoning preambles before the JSON object
    """
    # 1. Strip think blocks
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL | re.IGNORECASE)
    content = re.sub(r"/think.*?/think",   "", content, flags=re.DOTALL | re.IGNORECASE)
    # 2. Strip markdown fences
    content = re.sub(r"^```(?:json)?\s*", "", content.strip(), flags=re.MULTILINE)
    content = re.sub(r"```\s*$",          "", content.strip(), flags=re.MULTILINE)

    # 3. Find outermost balanced JSON object
    best = None
    for start in [m.start() for m in re.finditer(r'\{', content)]:
        depth, i = 0, start
        while i < len(content):
            if content[i] == '{':
                depth += 1
            elif content[i] == '}':
                depth -= 1
                if depth == 0:
                    candidate = content[start:i+1]
                    candidate = re.sub(r",(\s*[}\]])", r"\1", candidate)
                    try:
                        obj = json.loads(candidate)
                        if isinstance(obj, dict) and len(obj) > 0:
                            if best is None or len(obj) > len(best):
                                best = obj
                    except json.JSONDecodeError:
                        pass
                    break
            i += 1
    return best


def call_ollama(prompt: str, model: str = OLLAMA_MODEL, attempt: int = 0):
    """
    Call the Ollama /api/generate endpoint. Returns response text or None on failure.
    Temperature steps up each attempt to break out of deterministic failure modes.
    """
    temperature = round(0.1 + attempt * 0.15, 2)  # 0.10 → 0.25 → 0.40
    payload = {
        "model":  model,
        "prompt": prompt,
        "stream": False,
        "think":  False,
        "options": {
            "temperature":    temperature,
            "top_p":          0.9,
            "num_predict":    NUM_PREDICT,
            "repeat_penalty": 1.1,
        },
    }
    try:
        r = requests.post(OLLAMA_URL, json=payload, timeout=LLM_TIMEOUT)
        if r.status_code != 200:
            log.warning("Ollama HTTP %s (attempt %d)", r.status_code, attempt + 1)
            return None
        return r.json().get("response", "").strip()
    except Exception as e:
        log.warning("Ollama request error (attempt %d): %s", attempt + 1, e)
        return None


def check_ollama() -> bool:
    """Return True if Ollama is reachable and log available models."""
    try:
        r = requests.get("http://localhost:11434/api/tags", timeout=5)
        if r.status_code == 200:
            models = [m["name"] for m in r.json().get("models", [])]
            log.info("Ollama running. Models: %s", models)
            return True
    except Exception:
        pass
    log.error(
        "Ollama is NOT running!\n"
        "  Windows : open the Ollama app OR run `ollama serve` in a terminal\n"
        "  Mac/Linux: run `ollama serve`\n"
        "Then re-run this script."
    )
    return False
