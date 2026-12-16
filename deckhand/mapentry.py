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


ASK, NAME, WHY = 80, 30, 100
DECISION = {
    "item": "the decision in plain words; an answer is kept by it, so reword the ask, never the item",
    "draft": "your answer; left out for customer data",
    "ask": f'the choice as one question ending in "?", at most {ASK} characters, e.g. "Accept heights from 0 m?"',
    "name": f"a short name for the approval summary, at most {NAME} characters",
    "why": f"the one-line reason for your draft, at most {WHY} characters; left out for customer data",
    "customer_data": "true for anything about customer data, with no draft and no why",
}
_DRAFTED = ("item", "draft", "ask", "name", "why")
_CUSTOMER = ("item", "customer_data", "ask", "name")
_LIMITS = {"ask": ASK, "name": NAME, "why": WHY}
_WORDING = tuple(_LIMITS)
_SHAPE = (
    "each decision item is an object with item, draft, ask, name and why,"
    " or with item, customer_data true, ask and name for anything about customer data"
)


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
    customer = "customer_data" in decision
    fields = _CUSTOMER if customer else _DRAFTED
    for name in decision:
        if name not in fields:
            if customer and name in _DRAFTED:
                raise Refusal(f"{where} is about customer data, so it takes no {name}; {_SHAPE}")
            raise Refusal(f"{where} has an unknown field {name}; {_SHAPE}")
    for name in (f for f in fields if f not in _WORDING):
        if name not in decision:
            raise Refusal(f"{where} needs {name}; {_SHAPE}")
    if customer and decision["customer_data"] is not True:
        raise Refusal(f"{where} has a customer_data that is not true; {_SHAPE}")
    for name in (f for f in fields if f != "customer_data" and f in decision):
        text = decision[name]
        if not isinstance(text, str) or not text.strip():
            raise Refusal(f"{where} field {name} must be a non-empty string")
    ask = decision.get("ask", "?")
    if "\n" in ask.strip() or not ask.rstrip().endswith("?"):
        raise Refusal(f'{where} ask is one question ending in "?", on one line')
    for name, limit in _LIMITS.items():
        if name in decision and len(decision[name]) > limit:
            raise Refusal(f"{where} {name} is {len(decision[name])} characters; at most {limit}")


# A map saved before items took their wording re-saves without it, so an item it already holds keeps what it has.
def worded(index: int, decisions: list[dict], held: object) -> list[dict]:
    saved = [e for e in held if isinstance(e, dict)] if isinstance(held, list) else []
    found = []
    for number, decision in enumerate(decisions):
        same = (decision["item"], decision.get("draft"), decision.get("customer_data"))
        match = next((e for e in saved if (e.get("item"), e.get("draft"), e.get("customer_data")) == same), None)
        kept = {name: match[name] for name in _WORDING if match is not None and name in match}
        whole = kept | decision
        fields = _CUSTOMER if "customer_data" in whole else _DRAFTED
        missing = next((name for name in fields if name not in whole), None)
        if missing is not None and match is None:
            raise Refusal(f"entry {index} item {number} needs {missing}; {_SHAPE}")
        found.append(whole)
    return found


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
