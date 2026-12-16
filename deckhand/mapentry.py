from __future__ import annotations

from deckhand import features, tiers
from deckhand.step import Refusal

MISSED_BY = ("rule", "example", "invariant", "spike", "external")
_LISTS = ("depends_on", "unknowns", "new_here")
_REQUIRED = ("key", "title", "outcome", "repository", "tier")
_OPTIONAL = ("state_chart", "algorithm", "after_merge", "missed_by", "cuts", "blocks", "decisions")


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
    for name in ("after_merge", "blocks"):
        value = entry.get(name, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise Refusal(f"entry {index} field {name} must be a list of strings")
    _check_decisions(index, entry.get("decisions", []))
    if any(not item.strip() for item in entry.get("after_merge", [])):
        raise Refusal(f"entry {index} field after_merge holds an empty item")
    _check_tier(index, entry)
    if not isinstance(entry.get("algorithm", False), bool):
        raise Refusal(f"entry {index} field algorithm must be true or false")
    for name in ("missed_by", "cuts"):
        if name in entry and not isinstance(entry[name], str):
            raise Refusal(f"entry {index} field {name} must be a string")


DECISION = {
    "item": "the decision in plain words; keep its text, since the answer is kept by it",
    "draft": "the answer, yours or the one the person gave in chat",
    "customer_data": "true for customer data; its draft is only the person's answer, left out until they give it",
}
_SHAPE = "each decision item is an object with item and draft, and customer_data true where it is about customer data"


def _check_decisions(index: int, value: object) -> None:
    if not isinstance(value, list):
        raise Refusal(f"entry {index} field decisions must be a list; {_SHAPE}")
    for number, decision in enumerate(value):
        where = f"entry {index} item {number}"
        if not isinstance(decision, dict):
            raise Refusal(f"{where} is not an object; {_SHAPE}")
        _check_item(where, decision)
        if decision["item"] in (earlier["item"] for earlier in value[:number]):
            raise Refusal(f"{where} repeats the item {decision['item']}")


def _check_item(where: str, decision: dict) -> None:
    for name in decision:
        if name not in DECISION:
            raise Refusal(f"{where} has an unknown field {name}; {_SHAPE}")
    customer = "customer_data" in decision
    if customer and decision["customer_data"] is not True:
        raise Refusal(f"{where} has a customer_data that is not true; {_SHAPE}")
    for name in ("item", "draft"):
        if name not in decision:
            if name == "draft" and customer:
                continue
            raise Refusal(f"{where} needs {name}; {_SHAPE}")
        if not isinstance(decision[name], str) or not decision[name].strip():
            raise Refusal(f"{where} field {name} must be a non-empty string")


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
