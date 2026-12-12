"""Text-only contamination check for synthetic development and holdout prompts."""

from difflib import SequenceMatcher
import re
from unicodedata import normalize

from .phase1b_approval import GateRejected, digest


def _prepare(text: str):
    if not isinstance(text, str) or not 1 <= len(text) <= 2048:
        raise GateRejected("invalid overlap-check prompt")
    tokens = re.findall(r"[^\W_]+", normalize("NFKC", text).casefold())
    if not tokens:
        raise GateRejected("empty overlap-check prompt")
    normalized = " ".join(tokens)
    shingles = frozenset(zip(tokens, tokens[1:], tokens[2:]))
    return normalized, digest(normalized.encode("utf-8")), tuple(tokens), shingles


def require_disjoint(dev_prompts: tuple[str, ...], holdout_prompts: tuple[str, ...]) -> None:
    """Reject exact normalization matches and conservative lexical near-duplicates."""
    if not dev_prompts or not holdout_prompts:
        raise GateRejected("both prompt sets are required for overlap checking")
    holdout = tuple(_prepare(prompt) for prompt in holdout_prompts)
    for di, prompt in enumerate(dev_prompts, 1):
        normalized, key, tokens, shingles = _prepare(prompt)
        for hi, (other, other_key, other_tokens, other_shingles) in enumerate(holdout, 1):
            if key == other_key:
                raise GateRejected(f"exact overlap between dev item {di} and holdout item {hi}")
            common = len(shingles & other_shingles)
            union = len(shingles | other_shingles)
            jaccard_match = common >= 4 and common * 5 >= union * 4
            token_match = (min(len(tokens), len(other_tokens)) >= 10
                           and SequenceMatcher(None, tokens, other_tokens, autojunk=False).ratio() >= 0.90)
            character_match = (min(len(normalized), len(other)) >= 12
                               and SequenceMatcher(None, normalized, other, autojunk=False).ratio() >= 0.92)
            if jaccard_match or token_match or character_match:
                raise GateRejected(f"near-duplicate overlap between dev item {di} and holdout item {hi}")
