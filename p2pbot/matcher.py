"""Decide whether a bank credit pays a SELL order, and whether names match.

The rule that protects you from triangulation fraud: the person who sent the
naira must be the same person as the buyer's Bybit KYC name. Anything else
goes to a human.
"""

import re
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum

# Words that appear in bank account names but say nothing about who the person is.
_IGNORED_WORDS = {"MR", "MRS", "MS", "MISS", "DR", "CHIEF", "ALHAJI", "ALHAJA", "ENGR", "PROF"}

# A credit can arrive slightly before Bybit records the order (clock skew).
CLOCK_SKEW_SECONDS = 120
# Allow rounding kobo up or down to the nearest naira (e.g. ₦7582.71 ↔ ₦7582 or ₦7583).
DEFAULT_AMOUNT_TOLERANCE = Decimal("0.99")


class NameMatch(Enum):
    EXACT = "exact"    # same words, any order
    STRONG = "strong"  # at least two words in common (e.g. middle name missing)
    WEAK = "weak"      # only one word in common
    NONE = "none"


class Decision(Enum):
    PAID = "paid"                  # amount, time and name all check out
    REVIEW = "review"              # money arrived but something is off: a human decides
    NOT_PAID = "not_paid"          # no credit for this order yet


@dataclass
class Credit:
    txn_id: str
    amount: Decimal
    sender_name: str
    received_at: float  # unix seconds
    used_by_order: str | None = None


@dataclass
class MatchResult:
    decision: Decision
    credit: Credit | None
    reason: str


def name_words(name: str) -> set[str]:
    # Bank names often look like "SAMPLE/JOHN DOE" or "DOE, JOHN A."
    words = re.split(r"[^A-Z]+", name.upper())
    return {w for w in words if len(w) > 1 and w not in _IGNORED_WORDS}


def compare_names(a: str, b: str) -> NameMatch:
    wa, wb = name_words(a), name_words(b)
    if not wa or not wb:
        return NameMatch.NONE
    if wa == wb:
        return NameMatch.EXACT
    common = len(wa & wb)
    if common >= 2:
        return NameMatch.STRONG
    if common == 1:
        return NameMatch.WEAK
    return NameMatch.NONE


def _amount_note(credit_amount: Decimal, order_amount: Decimal) -> str:
    diff = credit_amount - order_amount
    if diff == 0:
        return ""
    sign = "+" if diff > 0 else "-"
    return f" (for ₦{order_amount} order, rounded {sign}₦{abs(diff)})"


def match_sell_order(order_amount: Decimal, buyer_name: str, order_created_at: float,
                     window_seconds: int, credits: list[Credit],
                     require_name_match: bool = True,
                     amount_tolerance: Decimal = DEFAULT_AMOUNT_TOLERANCE) -> MatchResult:
    """Find the credit that pays this order.

    Only unused credits within `amount_tolerance` of the order amount (default
    ₦0.99 to handle kobo rounding), received after the order was opened and
    inside the payment window, are considered.
    """
    tol = max(amount_tolerance, Decimal("0"))
    earliest = order_created_at - CLOCK_SKEW_SECONDS
    latest = order_created_at + window_seconds
    candidates = sorted(
        (c for c in credits
         if c.used_by_order is None and abs(c.amount - order_amount) <= tol and earliest <= c.received_at <= latest),
        key=lambda c: (abs(c.amount - order_amount), c.received_at),
    )
    if not candidates:
        return MatchResult(Decision.NOT_PAID, None, "no unused credit matching this amount in the payment window")

    for credit in candidates:
        if compare_names(credit.sender_name, buyer_name) in (NameMatch.EXACT, NameMatch.STRONG):
            note = _amount_note(credit.amount, order_amount)
            return MatchResult(Decision.PAID, credit,
                               f"₦{credit.amount} from {credit.sender_name!r} matches buyer {buyer_name!r}{note}")

    first = candidates[0]
    level = compare_names(first.sender_name, buyer_name)
    note = _amount_note(first.amount, order_amount)
    if not require_name_match:
        return MatchResult(
            Decision.PAID,
            first,
            f"₦{first.amount} from {first.sender_name!r}{note} (KYC name check OFF; buyer is {buyer_name!r}, "
            f"match: {level.value})",
        )
    return MatchResult(
        Decision.REVIEW,
        first,
        f"₦{first.amount} arrived from {first.sender_name!r}{note} but buyer is {buyer_name!r} "
        f"(name match: {level.value}). Possible third-party payment: do not release without checking.",
    )
