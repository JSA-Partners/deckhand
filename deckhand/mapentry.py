from __future__ import annotations

from deckhand import features, tiers
from deckhand.step import Refusal

MISSED_BY = ("rule", "example", "invariant", "spike", "external")
_LISTS = ("depends_on", "unknowns", "new_here")
_REQUIRED = ("key", "title", "outcome", "repository", "tier")
_OPTIONAL = ("state_chart", "algorithm", "after_merge", "missed_by", "cuts", "decisions")


def check(index: int, entry: object) -> None:
    if not isinstance(entry, dict):
        raise Refusal(f"entry {index} is not an object")
    for name in entry:
        if name not in (*_REQUIRED, *_LISTS, *_OPTIONAL):
            raise Refusal(f"entry {index} has an unknown field {name}")
    for name in _REQUIRED:
        value = entry.get(name)
        if not isinstance(value, str) or not value.strip():
            raise Refusal(f"entry {index} field {name} must be a non-empty string")
    for name in _LISTS:
        value = entry.get(name)
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise Refusal(f"entry {index} field {name} must be a list of strings")
    value = entry.get("after_merge", [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise Refusal(f"entry {index} field after_merge must be a list of strings")
    _check_decisions(index, entry.get("decisions", []))
    if any(not item.strip() for item in entry.get("after_merge", [])):
        raise Refusal(f"entry {index} field after_merge holds an empty item")
    _check_tier(index, entry)
    if not isinstance(entry.get("algorithm", False), bool):
        raise Refusal(f"entry {index} field algorithm must be true or false")
    for name in ("missed_by", "cuts"):
        if name in entry and not isinstance(entry[name], str):
            raise Refusal(f"entry {index} field {name} must be a string")


def _check_decisions(index: int, value: object) -> None:
    shape = (
        'each decision is an object {"item": text, "draft": text}, or {"item": text, "customer_data": true}'
        " with no draft for anything about customer data"
    )
    if not isinstance(value, list):
        raise Refusal(f"entry {index} field decisions must be a list; {shape}")
    for number, decision in enumerate(value):
        where = f"entry {index} decision {number}"
        if not isinstance(decision, dict) or set(decision) not in ({"item", "draft"}, {"item", "customer_data"}):
            raise Refusal(f"{where} is not an object with item and draft, or item and customer_data; {shape}")
        if "customer_data" in decision and decision["customer_data"] is not True:
            raise Refusal(f"{where} has a customer_data that is not true; {shape}")
        texts = [text for key, text in decision.items() if key != "customer_data"]
        if not all(isinstance(text, str) and text.strip() for text in texts):
            raise Refusal(f"{where} needs a non-empty item and draft; {shape}")
        if decision["item"] in (earlier["item"] for earlier in value[:number]):
            raise Refusal(f"{where} repeats the item {decision['item']}")


def _check_tier(index: int, entry: dict) -> None:
    tier = tiers.named(entry.get("tier"))
    if tier is None:
        raise Refusal(f"entry {index} field tier must be one of {', '.join(tiers.FACTS)}")
    chart = entry.get("state_chart", "")
    if not isinstance(chart, str):
        raise Refusal(f"entry {index} field state_chart must be a string")
    if tier.level in features.STATE_CHART_TIERS and not chart.strip():
        raise Refusal(f"entry {index} at tier {tier.level} needs a state_chart")
    if tier.level not in features.STATE_CHART_TIERS and chart.strip():
        raise Refusal(f"entry {index} has a state_chart at tier {tier.level}; only tiers 2 and 3 take one")
