from __future__ import annotations

from deckhand import close, deadline, dialogs, signoff


def test_every_shown_label_is_an_option_of_its_kind():
    assert dialogs.SHOWN
    for kind, shown in dialogs.SHOWN.items():
        assert set(shown) <= set(dialogs.OPTIONS[kind]), kind


def test_every_kind_has_options_or_takes_them_from_the_pin():
    assert [k for k in dialogs.KINDS if k not in dialogs.OPTIONS and k not in dialogs.PIN_OPTIONS] == []
    assert set(dialogs.OPTIONS) <= set(dialogs.KINDS)
    assert set(dialogs.PIN_OPTIONS) <= set(dialogs.KINDS)


def test_a_description_row_matches_the_options_it_describes():
    assert dialogs.DESCRIPTIONS
    for kind, held in {**dialogs.DESCRIPTIONS, **dialogs.FEATURE_DESCRIPTIONS}.items():
        assert kind in dialogs.OPTIONS, kind
        assert len(held) == len(dialogs.OPTIONS[kind]), kind


def test_every_sign_off_option_is_described():
    assert set(dialogs.SIGN_OFF) >= set(dialogs.OPTIONS[signoff.KIND])


def test_every_option_a_described_kind_offers_is_described():
    assert set(dialogs.BY_OPTION) <= set(dialogs.PIN_OPTIONS)
    assert set(dialogs.CUT) == {*deadline.OPTIONS_DUE, *deadline.OPTIONS_EARLY}


def test_recorded_and_chosen_kinds_are_kinds():
    assert dialogs.RECORDED and dialogs.CHOSEN
    assert set(dialogs.RECORDED) <= set(dialogs.KINDS)
    assert set(dialogs.CHOSEN) <= set(dialogs.KINDS)


def test_an_own_words_or_positive_kind_is_a_kind():
    assert set(dialogs.OWN_WORDS) <= set(dialogs.KINDS)
    assert set(dialogs.POSITIVE) <= set(dialogs.KINDS)
    assert set(dialogs.MIRRORED) <= set(dialogs.KINDS)


def test_no_retired_kind_remains():
    assert {"quiz", "sitting", "tier", "state-chart", "contract", "invariants"}.isdisjoint(dialogs.KINDS)


def test_make_a_story_on_a_check_offer_names_the_parked_feature_in_one_clause():
    made = dict(zip(dialogs.OPTIONS[close.OFFER], dialogs.DESCRIPTIONS[close.OFFER], strict=True))
    said = made[dialogs.MAKE_STORY]
    assert said.startswith("the check becomes its own parked feature")
    assert "else" not in said and ";" not in said


def test_quoted_chat_words_carry_no_markup_or_inner_double_quote():
    assert dialogs.tuicr_words('Use `a` "matrix" | job')[1] == "sends \"Use a 'matrix' job\" with your tuicr comments"


def test_the_option_shows_the_exact_words_of_every_message_it_sends():
    said = "The word total story is for Priya at four.\nAnd would longest.sh behave the same under dash?"
    sends = 'sends "The word total story is for Priya at four. / And would longest.sh behave the same under dash?"'
    assert dialogs.tuicr_words(said)[1] == f"{sends} with your tuicr comments"
    assert dialogs.sends(said) == sends


def test_words_too_long_for_an_option_say_how_many_are_left_out():
    sends = dialogs.sends("word " * 200)
    kept = sends.split('"')[1].count("word")
    assert 0 < kept < 200 and sends.endswith(f'..." and {200 - kept} more words, all shown above')
