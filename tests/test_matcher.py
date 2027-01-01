from decimal import Decimal

from p2pbot.matcher import Credit, Decision, NameMatch, compare_names, match_sell_order

ORDER_AT = 1_700_000_000.0
WINDOW = 30 * 60


def credit(txn: str, amount: str, name: str, offset: float = 60, used: str | None = None) -> Credit:
    return Credit(txn, Decimal(amount), name, ORDER_AT + offset, used)


def test_names_in_any_order_and_case_match_exactly():
    assert compare_names("DOE JOHN", "John Doe") == NameMatch.EXACT


def test_bank_prefixes_titles_and_punctuation_are_ignored():
    assert compare_names("SAMPLE/JOHN DOE", "John Doe") == NameMatch.STRONG
    assert compare_names("MR. DOE, JOHN", "John Doe") == NameMatch.EXACT


def test_missing_middle_name_is_strong():
    assert compare_names("John Ade Doe", "John Doe") == NameMatch.STRONG


def test_one_shared_word_is_weak_and_none_is_none():
    assert compare_names("John Smith", "John Doe") == NameMatch.WEAK
    assert compare_names("Mary Jane", "John Doe") == NameMatch.NONE
    assert compare_names("", "John Doe") == NameMatch.NONE


def test_matching_credit_is_paid():
    result = match_sell_order(Decimal("640000"), "John Doe", ORDER_AT, WINDOW,
                              [credit("t1", "640000", "DOE JOHN")])
    assert result.decision == Decision.PAID
    assert result.credit.txn_id == "t1"


def test_third_party_payment_goes_to_review():
    result = match_sell_order(Decimal("640000"), "John Doe", ORDER_AT, WINDOW,
                              [credit("t1", "640000", "Mary Jane Stores")])
    assert result.decision == Decision.REVIEW
    assert "third-party" in result.reason


def test_wrong_amount_late_or_used_credits_are_ignored():
    credits = [
        credit("short", "639999", "John Doe"),
        credit("late", "640000", "John Doe", offset=WINDOW + 1),
        credit("early", "640000", "John Doe", offset=-3600),
        credit("used", "640000", "John Doe", used="other-order"),
    ]
    result = match_sell_order(Decimal("640000"), "John Doe", ORDER_AT, WINDOW, credits)
    assert result.decision == Decision.NOT_PAID


def test_name_match_is_preferred_over_earlier_stranger():
    credits = [credit("stranger", "640000", "Mary Jane", offset=30),
               credit("buyer", "640000", "John Doe", offset=90)]
    result = match_sell_order(Decimal("640000"), "John Doe", ORDER_AT, WINDOW, credits)
    assert result.decision == Decision.PAID
    assert result.credit.txn_id == "buyer"


def test_kobo_rounding_matches_within_tolerance_and_prefers_exact():
    # ₦7,582.71 matches rounded up (₦7,583) or rounded down (₦7,582).
    up = match_sell_order(Decimal("7582.71"), "Lukman Abubakar", ORDER_AT, WINDOW,
                          [credit("t_up", "7583.00", "LUKMAN ABUBAKAR")])
    assert up.decision == Decision.PAID
    assert up.credit.txn_id == "t_up"
    assert "rounded +₦0.29" in up.reason

    down = match_sell_order(Decimal("7582.71"), "Lukman Abubakar", ORDER_AT, WINDOW,
                            [credit("t_dn", "7582.00", "LUKMAN ABUBAKAR")])
    assert down.decision == Decision.PAID
    assert down.credit.txn_id == "t_dn"
    assert "rounded -₦0.71" in down.reason

    # More than ₦0.99 off is rejected.
    far = match_sell_order(Decimal("7582.71"), "Lukman Abubakar", ORDER_AT, WINDOW,
                           [credit("t_low", "7581.00", "LUKMAN ABUBAKAR"),
                            credit("t_high", "7584.00", "LUKMAN ABUBAKAR")])
    assert far.decision == Decision.NOT_PAID

    # Setting amount_tolerance=0 enforces strict exact kobo matching.
    strict = match_sell_order(Decimal("7582.71"), "Lukman Abubakar", ORDER_AT, WINDOW,
                              [credit("t_up", "7583.00", "LUKMAN ABUBAKAR")],
                              amount_tolerance=Decimal("0"))
    assert strict.decision == Decision.NOT_PAID

    # When both rounded (earlier) and exact (later) credits exist, exact wins.
    both = match_sell_order(Decimal("7582.71"), "Lukman Abubakar", ORDER_AT, WINDOW,
                            [credit("rounded", "7583.00", "LUKMAN ABUBAKAR", offset=20),
                             credit("exact", "7582.71", "LUKMAN ABUBAKAR", offset=60)])
    assert both.decision == Decision.PAID
    assert both.credit.txn_id == "exact"

