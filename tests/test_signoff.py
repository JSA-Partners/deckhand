from __future__ import annotations

from deckhand import features, signoff
from deckhand.records import Record
from tests.test_mirror import signed
from tests.test_step_hand import ME, building


def sign_off(by: str | None) -> Record:
    data = {"answer": signoff.SIGN, "nonce": "n1"} | ({"by": by} if by is not None else {})
    return Record(signoff.KIND, "s1", "c2:digest", "person:sess", data)


def test_an_old_owners_sign_off_does_not_count():
    store = building()
    held = signed(store)
    store.assign("s1", "bob")
    feature = features.current(store, "ACME")
    assert feature is not None
    assert signoff.signed(feature.records["s1"], "s1") is None
    assert signoff.standing(feature.records["s1"], "s1", "c2") == "the person has not signed off"
    store.assign("s1", ME)
    feature = features.current(store, "ACME")
    assert feature is not None and signoff.signed(feature.records["s1"], "s1") == held


def test_by_owner_keeps_the_owners_and_an_unsigned_by_and_drops_only_sign_offs():
    second = Record(signoff.SECOND, "s1", "c2:digest:n1", "person:sess", {"answer": signoff.SIGN, "by": "bob"})
    records = [sign_off("ann"), sign_off(None), second]
    assert signoff.by_owner(records, "bob") == [sign_off(None), second]
    assert signoff.by_owner(records, "ann") == records
