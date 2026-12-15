"""Thin OpenAI Responses API wrapper: disk cache, usage accounting, spend cap, retries.

The API key is read by the SDK from the OPENAI_API_KEY environment variable; this module
never reads or logs it.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import threading
from pathlib import Path

from openai import APIConnectionError, APIStatusError, AsyncOpenAI, RateLimitError

CACHE_DIR = Path(__file__).resolve().parents[1] / ".cache" / "llm"

# USD per 1M tokens (input, output). Cached input reads bill at CACHED_READ x input.
PRICES = {
    "gpt-6.1-terra": (1.00, 5.00),
    "gpt-6.2-sol": (2.00, 10.00),
    "gpt-6.1-sol": (2.00, 10.00),
    "gpt-6.3-astra": (8.00, 40.00),
    "gpt-6-luna": (0.10, 0.50),
}
CACHED_READ = {"gpt-6.1-terra": 0.05, "gpt-6.2-sol": 0.05, "gpt-6.1-sol": 0.05, "gpt-6.3-astra": 0.05}


class SpendCapExceeded(RuntimeError):
    pass


class Ledger:
    """Token and cost totals for one run, split by model and by purpose."""

    def __init__(self, cap_usd: float):
        self.cap = cap_usd
        self.lock = threading.Lock()
        self.rows: list[dict] = []

    def cost(self, model: str, usage: dict) -> float:
        pin, pout = PRICES.get(model, (0.0, 0.0))
        cached = usage.get("cached_tokens", 0) or 0
        fresh = usage["input_tokens"] - cached
        return (fresh * pin + cached * pin * CACHED_READ.get(model, 0.1) + usage["output_tokens"] * pout) / 1e6

    def add(self, model: str, purpose: str, usage: dict, from_cache: bool):
        with self.lock:
            self.rows.append({"model": model, "purpose": purpose, "from_cache": from_cache,
                              "cost_usd": self.cost(model, usage), **usage})

    def spent_live(self) -> float:
        return sum(r["cost_usd"] for r in self.rows if not r["from_cache"])

    def check(self):
        if self.spent_live() >= self.cap:
            raise SpendCapExceeded(f"spend cap ${self.cap:.2f} reached (${self.spent_live():.2f})")


def _usage(resp) -> dict:
    u = resp.usage
    return {
        "input_tokens": u.input_tokens,
        "cached_tokens": (u.input_tokens_details.cached_tokens if u.input_tokens_details else 0) or 0,
        "output_tokens": u.output_tokens,
        "reasoning_tokens": (u.output_tokens_details.reasoning_tokens if u.output_tokens_details else 0) or 0,
    }


class LLM:
    def __init__(self, ledger: Ledger, concurrency: int = 12, use_cache: bool = True):
        self.client = AsyncOpenAI(max_retries=0, timeout=300)
        self.ledger = ledger
        self.sem = asyncio.Semaphore(concurrency)
        self.use_cache = use_cache
        CACHE_DIR.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _key(kwargs: dict, schema_name: str | None) -> str:
        blob = json.dumps({"k": kwargs, "s": schema_name}, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()

    async def call(self, *, purpose: str, text_format=None, **kwargs):
        """Returns (output_items_as_dicts, parsed_or_None, usage). Cached by request content."""
        schema_name = text_format.__name__ if text_format else None
        key = self._key(kwargs, schema_name and json.dumps(text_format.model_json_schema(), sort_keys=True))
        path = CACHE_DIR / f"{key}.json"
        if self.use_cache and path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            self.ledger.add(kwargs["model"], purpose, data["usage"], from_cache=True)
            parsed = text_format.model_validate(data["parsed"]) if (text_format and data["parsed"] is not None) else None
            return data["output"], parsed, data["usage"]

        self.ledger.check()
        last_err = None
        for attempt in range(5):
            try:
                async with self.sem:
                    if text_format is not None:
                        resp = await self.client.responses.parse(text_format=text_format, **kwargs)
                    else:
                        resp = await self.client.responses.create(**kwargs)
                break
            except RateLimitError as e:
                if getattr(e, "code", None) == "credit_balance_exhausted":
                    raise
                last_err = e
            except (APIConnectionError,) as e:
                last_err = e
            except APIStatusError as e:
                if e.status_code < 500:
                    raise
                last_err = e
            await asyncio.sleep(min(60, 2 ** attempt + random.random() * 2))
        else:
            raise RuntimeError(f"OpenAI call failed after retries: {last_err}")

        usage = _usage(resp)
        self.ledger.add(kwargs["model"], purpose, usage, from_cache=False)
        output = [item.model_dump(mode="json", exclude_none=True) for item in resp.output]
        parsed = getattr(resp, "output_parsed", None)
        data = {"output": output, "usage": usage, "status": resp.status,
                "parsed": parsed.model_dump(mode="json") if parsed is not None else None}
        if resp.status == "completed":
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, path)
        return output, parsed, usage
