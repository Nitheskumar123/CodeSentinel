import json
import logging
import time
from abc import ABC, abstractmethod

from groq import BadRequestError, Groq, RateLimitError

log = logging.getLogger(__name__)


def extract_json(raw: str) -> dict:
    """Tolerates code fences or extra text around the JSON object."""
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end < start:
        raise ValueError("no JSON object in LLM output")
    return json.loads(raw[start:end + 1])


class LLMClient(ABC):
    @abstractmethod
    def complete(self, system: str, user: str, *, json_mode: bool = False,
                 temperature: float = 0.1, max_tokens: int = 2048, effort: str = "low") -> str: ...


class GroqLLM(LLMClient):
    def __init__(self, api_key: str, model: str, max_retries: int = 4):
        self._client = Groq(api_key=api_key)
        self._model = model
        self._retries = max_retries
        self._reasoning = "gpt-oss" in model

    def complete(self, system: str, user: str, *, json_mode: bool = False,
                 temperature: float = 0.1, max_tokens: int = 2048, effort: str = "low") -> str:
        use_json = json_mode
        for attempt in range(self._retries):
            kwargs = {}
            if self._reasoning:
                kwargs["reasoning_effort"] = effort
                max_tokens = max(max_tokens, 1500)      # reasoning tokens count against this limit
            if use_json:
                kwargs["response_format"] = {"type": "json_object"}
            try:
                resp = self._client.chat.completions.create(
                    model=self._model,
                    messages=[{"role": "system", "content": system},
                              {"role": "user", "content": user}],
                    temperature=temperature, max_tokens=max_tokens, **kwargs)
                text = resp.choices[0].message.content or ""
                if json_mode and not text.strip():
                    log.warning("Empty JSON output, retrying")
                    continue
                return text
            except RateLimitError:
                wait = 2 ** (attempt + 1)
                log.warning("Groq rate limit, retrying in %ss", wait)
                time.sleep(wait)
            except BadRequestError as exc:
                if use_json and "json_validate_failed" in str(exc):
                    log.warning("Strict JSON mode failed, retrying without it")
                    use_json = False               # the prompt still demands JSON; extract_json parses it
                    continue
                raise
        raise RuntimeError("Groq call failed after retries")