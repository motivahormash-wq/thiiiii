"""USDT restock helpers for NEW advertiser level (SELL ads only).

Supports two independently toggleable strategies (both in .env and on Telegram):
  - Option 1 (restock_alerts): smart alerts when Bybit USDT drops low, showing
    your average SELL price and the maximum buy-back price that preserves NEW_MIN_SPREAD.
  - Option 4 (taker_assist): scans other merchants' online SELL ads on Bybit and
    alerts you immediately (including right after each finished trade) whenever
    a merchant offers USDT cheap enough to hit your NEW_MIN_SPREAD. Once you open
    the BUY order on Bybit, the existing bot checks KYC (if enabled) and pays from Nomba.
"""

import logging
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import requests

from .bybit_client import SIDE_SELL, BybitError, BybitP2PClient
from .config import NewModeSettings
from .db import Database

log = logging.getLogger(__name__)

OPT1_KEY = "toggle:option1"
OPT4_KEY = "toggle:option4"
CENT = Decimal("0.01")


@dataclass(frozen=True)
class TakerOpportunity:
    merchant: str
    price: Decimal
    quantity: Decimal
    min_amount: Decimal
    max_amount: Decimal
    spread_profit: Decimal


def find_taker_opportunities(items: list[dict[str, Any]], my_user_id: str, min_usdt: Decimal,
                             reference_sell_price: Decimal, min_spread: Decimal,
                             free_naira: Decimal | None = None,
                             limit: int = 3) -> list[TakerOpportunity]:
    """Find other merchants' SELL ads priced at or below (reference_sell_price - min_spread)."""
    max_buy = reference_sell_price - min_spread
    found: list[TakerOpportunity] = []
    for item in items:
        if my_user_id and str(item.get("userId", "")) == my_user_id:
            continue
        qty = Decimal(str(item.get("lastQuantity") or item.get("quantity") or "0"))
        if qty < min_usdt:
            continue
        price = Decimal(str(item["price"]))
        if price > max_buy:
            continue
        min_amt = Decimal(str(item.get("minAmount") or "0"))
        max_amt = Decimal(str(item.get("maxAmount") or "0"))
        if free_naira is not None and min_amt > 0 and free_naira < min_amt:
            continue
        merchant = str(item.get("nickName") or item.get("userId") or "merchant")
        found.append(TakerOpportunity(
            merchant=merchant,
            price=price,
            quantity=qty,
            min_amount=min_amt,
            max_amount=max_amt,
            spread_profit=(reference_sell_price - price).quantize(CENT),
        ))
    found.sort(key=lambda o: o.price)
    return found[:limit]


class NewModeRestocker:
    def __init__(self, cfg: NewModeSettings, is_new_level: bool, min_competitor_usdt: Decimal,
                 bybit: BybitP2PClient, db: Database, telegram, usdt_low_threshold: Decimal):
        self.cfg = cfg
        self.is_new_level = is_new_level
        self.min_competitor_usdt = min_competitor_usdt
        self.bybit = bybit
        self.db = db
        self.tg = telegram
        self.usdt_low_threshold = usdt_low_threshold
        self._last_run = 0.0
        self._user_id: str | None = None

    # --- live toggles (SQLite overrides .env so Telegram toggles survive restarts) ---

    def option1_enabled(self) -> bool:
        flag = self.db.get_flag(OPT1_KEY)
        if flag is not None:
            return flag == "1"
        return self.cfg.restock_alerts

    def set_option1(self, on: bool) -> None:
        self.db.set_flag(OPT1_KEY, "1" if on else "0")
        self.db.log("option1", "on" if on else "off")

    def option4_enabled(self) -> bool:
        flag = self.db.get_flag(OPT4_KEY)
        if flag is not None:
            return flag == "1"
        return self.cfg.taker_assist

    def set_option4(self, on: bool) -> None:
        self.db.set_flag(OPT4_KEY, "1" if on else "0")
        self.db.log("option4", "on" if on else "off")

    def _reference_sell_price(self, fallback_sell_price: Decimal | None) -> tuple[Decimal | None, str]:
        avg = self.db.recent_avg_sell_price(statuses=(50,))
        if avg is not None:
            return avg, "avg completed SELL"
        active = self.db.recent_avg_sell_price(statuses=(10, 20))
        if active is not None:
            return active, "recent SELL order"
        if self.cfg.sell_min_price > 0:
            return self.cfg.sell_min_price, "NEW_SELL_MIN_PRICE"
        if fallback_sell_price is not None and fallback_sell_price > 0:
            return fallback_sell_price, "current SELL ad target"
        return None, ""

    def _send_once(self, key: str, text: str, force: bool = False) -> None:
        if force or self.db.get_flag(key) != text:
            self.db.set_flag(key, text)
            self.tg.send(text)

    def tick(self, naira_balance: Decimal | None, usdt_balance: Decimal | None,
             fallback_sell_price: Decimal | None = None,
             now: bool = False, force: bool = False) -> str:
        """Check Option 1 / Option 4 restock triggers.

        `now=True` runs immediately (called right after a finished P2P trade).
        `force=True` also sends the report back to the caller (Telegram /findbuys).
        """
        if not self.is_new_level:
            return "Option 1 and Option 4 are for ADVERTISER_LEVEL=new."
        if not (force or now) and time.time() - self._last_run < self.cfg.check_seconds:
            return ""
        self._last_run = time.time()

        opt1 = self.option1_enabled()
        opt4 = self.option4_enabled()
        if not (opt1 or opt4 or force):
            return ""

        ref_price, ref_source = self._reference_sell_price(fallback_sell_price)
        if ref_price is None:
            msg = "Set NEW_SELL_MIN_PRICE (or complete a SELL trade) so Option 1/4 can calculate your max buy price."
            if force:
                return msg
            self._send_once("new_restock:no_ref", f"ℹ️ {msg}")
            return ""

        max_buy = (ref_price - self.cfg.min_spread).quantize(CENT)
        free_naira = (naira_balance - self.db.naira_owed()) if naira_balance is not None else None
        usdt_low = usdt_balance is not None and usdt_balance < self.usdt_low_threshold

        sections: list[str] = []
        opps: list[TakerOpportunity] = []
        if opt4 or force:
            opps = self._scan_option4(ref_price, free_naira)
            if opps:
                lines = [
                    f"🛒 Option 4 (taker restock) — merchants selling USDT ≤ ₦{max_buy} "
                    f"(vs ₦{ref_price} {ref_source}, min spread ₦{self.cfg.min_spread}):"
                ]
                for o in opps:
                    rng = f"₦{o.min_amount}–₦{o.max_amount}" if o.max_amount > 0 else "check ad"
                    lines.append(
                        f"• {o.merchant}: ₦{o.price} ({o.quantity} USDT, {rng}) → +₦{o.spread_profit}/USDT"
                    )
                if free_naira is not None:
                    lines.append(f"Free naira in Nomba: ₦{free_naira}")
                lines.append("Open the BUY order on Bybit; the bot will verify & pay from Nomba once it appears.")
                msg4 = "\n".join(lines)
                sections.append(msg4)
                if not force:
                    self._send_once("new_restock:opt4", msg4, force=now)
            elif force:
                sections.append(
                    f"No merchant SELL ads at or below ₦{max_buy} right now "
                    f"(reference ₦{ref_price} {ref_source}, min spread ₦{self.cfg.min_spread})."
                )
            else:
                self.db.set_flag("new_restock:opt4", "")

        if opt1 and usdt_low:
            naira_note = f" Free naira in Nomba: ₦{free_naira}." if free_naira is not None else ""
            match_note = (
                "Option 4 found cheap SELL ads above — open one on Bybit to restock."
                if opps
                else f"Waiting for a merchant SELL ad at or below ₦{max_buy} (or restock manually)."
            )
            msg1 = (
                f"📦 Option 1 (restock alert): Bybit USDT is low ({usdt_balance} USDT < {self.usdt_low_threshold}).\n"
                f"Reference sell price: ₦{ref_price} ({ref_source}).\n"
                f"Max buy-back price for ₦{self.cfg.min_spread} spread: ₦{max_buy}/USDT.{naira_note}\n"
                f"{match_note}"
            )
            sections.append(msg1)
            if not force:
                self._send_once("new_restock:opt1", msg1, force=now)
        elif not usdt_low:
            self.db.set_flag("new_restock:opt1", "")

        return "\n\n".join(sections)

    def _scan_option4(self, ref_price: Decimal, free_naira: Decimal | None) -> list[TakerOpportunity]:
        try:
            if self._user_id is None:
                self._user_id = self.bybit.my_user_id()
            items = self.bybit.online_ads(self.cfg.token, self.cfg.currency, SIDE_SELL)
            return find_taker_opportunities(
                items, self._user_id, self.min_competitor_usdt, ref_price, self.cfg.min_spread, free_naira
            )
        except (BybitError, requests.RequestException, KeyError) as exc:
            log.warning("Option 4 scan failed: %s", exc)
            self.db.log("opt4_error", repr(exc))
            return []
