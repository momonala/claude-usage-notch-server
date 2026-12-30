"""Anthropic API list prices: the only price table, shared by the analytics API and the weekly report.

Source: https://platform.claude.com/docs/en/about-claude/pricing
"""

import re
from dataclasses import dataclass
from functools import cache

LONG_PROMPT_TOKENS = 100_000


@dataclass(frozen=True)
class Rates:
    """USD per million tokens. Output and cache writes are fixed multiples of the input price."""

    input: float
    cache_read: float

    @property
    def output(self) -> float:
        return self.input * 5

    @property
    def cache_write_5m(self) -> float:
        return self.input * 1.25

    @property
    def cache_write_1h(self) -> float:
        return self.input * 2


_RATES: dict[str, Rates] = {
    "claude-fable-5-2": Rates(input=8.0, cache_read=0.20),
    "claude-mythos-5-2": Rates(input=8.0, cache_read=0.20),
    "claude-fable-5-1": Rates(input=10.0, cache_read=0.25),
    "claude-mythos-5-1": Rates(input=10.0, cache_read=0.25),
    "claude-fable-5": Rates(input=10.0, cache_read=1.0),
    "claude-opus-5-6": Rates(input=4.0, cache_read=0.20),
    "claude-opus-5-5": Rates(input=4.0, cache_read=0.20),
    "claude-opus-5": Rates(input=5.0, cache_read=0.50),
    "claude-opus-4-8": Rates(input=5.0, cache_read=0.50),
    "claude-opus-4-7": Rates(input=5.0, cache_read=0.50),
    "claude-opus-4-6": Rates(input=5.0, cache_read=0.50),
    "claude-sonnet-5-6": Rates(input=2.0, cache_read=0.10),
    "claude-sonnet-5-5": Rates(input=2.0, cache_read=0.10),
    "claude-sonnet-5": Rates(input=2.0, cache_read=0.20),
    "claude-sonnet-4-6": Rates(input=3.0, cache_read=0.30),
    "claude-haiku-5-5": Rates(input=0.10, cache_read=0.01),
    "claude-haiku-4-5": Rates(input=1.0, cache_read=0.10),
}
_LONG_PROMPT_RATES = {"claude-haiku-5-5": Rates(input=0.50, cache_read=0.05)}


@dataclass(frozen=True)
class Tokens:
    """`cache_write` counts every cache write; `cache_write_1h` is the part kept for an hour."""

    input: int
    output: int
    cache_write: int
    cache_write_1h: int
    cache_read: int

    @property
    def total(self) -> int:
        return self.input + self.output + self.cache_write + self.cache_read

    @property
    def prompt(self) -> int:
        return self.input + self.cache_write + self.cache_read

    def by_category(self) -> dict[str, int]:
        return {
            "input": self.input,
            "output": self.output,
            "cache_write": self.cache_write,
            "cache_read": self.cache_read,
        }


CATEGORIES = ("input", "output", "cache_write", "cache_read")


@cache
def rates_for(model: str, long_prompt: bool = False) -> Rates | None:
    """The model's rates, or None when it isn't in the table. Dated snapshots share their model's price."""
    model = re.sub(r"-\d{8}$", "", model)
    if long_prompt and model in _LONG_PROMPT_RATES:
        return _LONG_PROMPT_RATES[model]
    return _RATES.get(model)


def cost_by_category(model: str, tokens: Tokens, long_prompt: bool = False) -> dict[str, float]:
    """USD per token category. A model without a price costs 0; report it with `rates_for`."""
    rates = rates_for(model, long_prompt)
    if rates is None:
        return dict.fromkeys(CATEGORIES, 0.0)
    written_1h = min(tokens.cache_write_1h, tokens.cache_write)
    written_5m = tokens.cache_write - written_1h
    cache_write_usd = written_5m * rates.cache_write_5m + written_1h * rates.cache_write_1h
    return {
        "input": tokens.input * rates.input / 1e6,
        "output": tokens.output * rates.output / 1e6,
        "cache_write": cache_write_usd / 1e6,
        "cache_read": tokens.cache_read * rates.cache_read / 1e6,
    }


@cache
def model_label(model: str) -> str:
    """'claude-opus-5-5' -> 'Opus 5.5', 'claude-haiku-4-5-20251001' -> 'Haiku 4.5'."""
    match = re.fullmatch(r"claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?", model)
    if not match:
        return model
    family, major, minor = match.groups()
    return f"{family.title()} {major}{'.' + minor if minor else ''}"
