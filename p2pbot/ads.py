"""Ad repricing and naira/USDT inventory.

Every REPRICE_SECONDS the manager:
  1. reads competitors' ads and your own,
  2. works out the price that puts you at TARGET_RANK, never past your limits,
  3. sizes the BUY ad to the naira you can actually pay,
  4. when naira runs low, pauses the BUY ad and pushes the SELL ad to the top
     (and the other way round when USDT runs low),
  5. applies the changes (AUTO_ADS on) or suggests them on Telegram (off).
"""

import json
import logging
import time
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from typing import Any

import requests

from .bybit_client import SIDE_BUY, SIDE_SELL, BybitError, BybitP2PClient
from .config import AdSettings, NewModeSettings

log = logging.getLogger(__name__)

CENT = Decimal("0.01")
# Bybit's fixed-price ads have priceType 0 (1 is floating).
FIXED_PRICE = "0"
SUGGESTION_GAP_SECONDS = 10 * 60


@dataclass
class Plan:
    sell_price: Decimal | None
    buy_price: Decimal | None
    buy_max_amount: Decimal | None   # naira; None = leave as is
    buy_online: bool
    sell_online: bool
    notes: list[str]


def competitor_prices(items: list[dict[str, Any]], my_user_id: str, min_usdt: Decimal,
                      side: int) -> list[Decimal]:
    """Other merchants' prices, best first. For SELL ads best = cheapest; for BUY ads best = highest."""
    prices = []
    for item in items:
        if str(item.get("userId", "")) == my_user_id:
            continue
        if Decimal(str(item.get("lastQuantity") or item.get("quantity") or "0")) < min_usdt:
            continue
        prices.append(Decimal(str(item["price"])))
    return sorted(prices, reverse=(side == SIDE_BUY))


def target_price(competitors: list[Decimal], side: int, rank: int, step: Decimal) -> Decimal | None:
    """Price that lands just ahead of the competitor currently at `rank`."""
    if not competitors:
        return None
    anchor = competitors[min(rank, len(competitors)) - 1]
    return anchor - step if side == SIDE_SELL else anchor + step


def plan(cfg: AdSettings, sell_competitors: list[Decimal], buy_competitors: list[Decimal],
         naira_balance: Decimal, naira_reserved: Decimal, usdt_balance: Decimal,
         naira_low: Decimal, usdt_low: Decimal, buy_min_amount: Decimal,
         new_cfg: NewModeSettings | None = None,
         use_option4_spread: bool | None = None) -> Plan:
    notes: list[str] = []
    naira_short = naira_balance - naira_reserved < naira_low
    usdt_short = usdt_balance < usdt_low

    # Whichever side refills what's running low goes to the top of the page.
    sell_rank = 1 if naira_short else cfg.target_rank
    sell = target_price(sell_competitors, SIDE_SELL, sell_rank, cfg.price_step)

    if cfg.is_new:
        nc = new_cfg or NewModeSettings(sell_min_price=cfg.sell_min_price, min_spread=cfg.min_spread)
        spread_on = nc.taker_assist if use_option4_spread is None else use_option4_spread
        effective_min = nc.sell_min_price
        spread_floor: Decimal | None = None
        if spread_on and sell_competitors:
            # Other merchants' SELL ads are the buy-back source for Option 4.
            spread_floor = sell_competitors[0] + nc.min_spread
            if spread_floor > effective_min:
                effective_min = spread_floor
        if sell is not None:
            if sell < effective_min:
                if spread_floor is not None and effective_min == spread_floor and spread_floor > nc.sell_min_price:
                    notes.append(
                        f"Option 4 spread guard: holding SELL at ₦{effective_min.quantize(CENT, ROUND_DOWN)} "
                        f"(cheapest merchant SELL is ₦{sell_competitors[0]} + ₦{nc.min_spread} spread)."
                    )
                sell = effective_min
            sell = sell.quantize(CENT, ROUND_DOWN)
        if naira_short:
            notes.append("Naira low: SELL ad pushed to #1 to bring naira in.")
        if usdt_short:
            notes.append("USDT low: check Option 1/4 alerts to buy USDT back (no BUY ad in NEW mode).")
        return Plan(sell_price=sell, buy_price=None, buy_max_amount=None, buy_online=False,
                    sell_online=True, notes=notes)

    if sell is not None:
        sell = max(sell, cfg.sell_min_price)

    buy_rank = 1 if usdt_short else cfg.target_rank
    buy = target_price(buy_competitors, SIDE_BUY, buy_rank, cfg.price_step)

    # Hard limits, then keep the spread so every round trip makes money.
    if buy is not None:
        buy = min(buy, cfg.buy_max_price)
    if buy is not None and sell is not None and sell - buy < cfg.min_spread:
        notes.append(f"Market spread is tighter than your ₦{cfg.min_spread} minimum; holding prices apart.")
        if naira_short:
            buy = sell - cfg.min_spread    # keep SELL competitive, give up on BUY
        else:
            sell = buy + cfg.min_spread
    if buy is not None:
        buy = buy.quantize(CENT, ROUND_DOWN)
    if sell is not None:
        sell = sell.quantize(CENT, ROUND_DOWN)

    # The BUY ad may only offer naira we really have.
    available = (naira_balance - naira_reserved - cfg.naira_buffer).quantize(Decimal("1"), ROUND_DOWN)
    buy_max = max(available, Decimal("0"))
    if cfg.buy_max_order > 0:
        buy_max = min(buy_max, cfg.buy_max_order)
    buy_online = buy_max >= buy_min_amount and not naira_short
    if naira_short:
        notes.append("Naira low: BUY ad paused, SELL ad pushed to #1 to bring naira in.")
    elif not buy_online:
        notes.append("Free naira is below the BUY ad minimum order: BUY ad paused.")
    if usdt_short:
        notes.append("USDT low: BUY ad pushed to #1 to bring USDT in.")

    return Plan(sell_price=sell, buy_price=buy, buy_max_amount=buy_max, buy_online=buy_online,
                sell_online=True, notes=notes)


def _num(value: Decimal) -> str:
    """1601.00 -> "1601", 1600.50 -> "1600.5" (never scientific notation)."""
    return f"{value.normalize():f}"


# Bybit personal ad status codes: 10 = online, 20 = offline/hidden, 30 = completed.
AD_STATUS_ONLINE = "10"
AD_STATUS_HIDDEN = "20"


_TRADING_PREF_KEYS = (
    "hasUnPostAd",
    "isKyc",
    "isEmail",
    "isMobile",
    "hasRegisterTime",
    "registerTimeThreshold",
    "orderFinishNumberDay30",
    "completeRateDay30",
    "nationalLimit",
    "hasOrderFinishNumberDay30",
    "hasCompleteRateDay30",
    "hasNationalLimit",
    "hasSingleUserOrderLimit",
    "singleUserOrderLimit",
)


def _clean_payment_ids(detail: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for term in detail.get("paymentTerms") or []:
        if isinstance(term, dict) and term.get("id") is not None:
            pid = str(term["id"]).strip()
            if pid and pid not in ids:
                ids.append(pid)
    if not ids:
        for raw in detail.get("payments") or detail.get("paymentIds") or []:
            if raw is None:
                continue
            pid = str(raw.get("id") if isinstance(raw, dict) else raw).strip()
            if pid and pid not in ids:
                ids.append(pid)
    return ids


def _clean_trading_preferences(raw: Any) -> dict[str, str]:
    """Bybit /v5/p2p/item/update validates tradingPreferenceSet values as strings."""
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, str] = {}
    for key in _TRADING_PREF_KEYS:
        if key not in raw or raw[key] is None:
            continue
        val = raw[key]
        cleaned[key] = str(int(val)) if isinstance(val, bool) else str(val)
    return cleaned


def _str_or(value: Any, default: str = "") -> str:
    return default if value is None else str(value)


def update_body(detail: dict[str, Any], price: Decimal | None, max_amount: Decimal | None,
                action: str = "MODIFY", quantity: Decimal | None = None) -> dict[str, Any]:
    """Re-send the ad as it is, changing only price, max amount, and/or USDT quantity."""
    payment_ids = _clean_payment_ids(detail)
    raw_qty = detail.get("lastQuantity") if detail.get("lastQuantity") not in (None, "") else detail.get("quantity")
    qty = _num(quantity) if quantity is not None else _str_or(raw_qty, "0")
    price_type = _str_or(detail.get("priceType"), FIXED_PRICE) or FIXED_PRICE
    premium = _str_or(detail.get("premium"), "")
    remark = _str_or(detail.get("remark"), "")
    period = _str_or(detail.get("paymentPeriod"), "15") or "15"
    min_amt = _str_or(detail.get("minAmount"), "0")
    max_amt = _num(max_amount) if max_amount is not None else _str_or(detail.get("maxAmount"), "0")
    return {
        "id": str(detail["id"]),
        "priceType": price_type,
        "premium": premium,
        "price": _num(price) if price is not None else _str_or(detail.get("price"), "0"),
        "minAmount": min_amt,
        "maxAmount": max_amt,
        "remark": remark,
        "tradingPreferenceSet": _clean_trading_preferences(detail.get("tradingPreferenceSet")),
        "paymentIds": payment_ids,
        "actionType": action,
        "quantity": qty,
        "paymentPeriod": period,
    }


def _clamp_sell_max_amount(detail: dict[str, Any], price: Decimal, quantity: Decimal | None) -> tuple[Decimal | None, str | None]:
    """Ensure a SELL ad's maxAmount does not exceed quantity * price."""
    if quantity is None or price <= 0:
        return None, None
    total_fiat = (quantity * price).quantize(Decimal("1"), ROUND_DOWN)
    min_amt = Decimal(str(detail.get("minAmount") or "0"))
    max_amt = Decimal(str(detail.get("maxAmount") or "0"))
    if total_fiat < min_amt:
        return None, (
            f"SELL ad USDT value (₦{total_fiat}) is below your ad's minAmount (₦{min_amt}). "
            f"Lower the ad minimum or add more USDT in Bybit Funding."
        )
    if max_amt > total_fiat:
        return total_fiat, None
    return None, None


def target_sell_quantity(usdt_balance: Decimal, configured: Decimal) -> Decimal | None:
    """USDT quantity to set in Transaction settings when editing a SELL ad."""
    if usdt_balance <= 0:
        return None
    qty = min(configured, usdt_balance) if configured > 0 else usdt_balance
    qty = qty.quantize(CENT, ROUND_DOWN)
    return qty if qty > 0 else None


class AdManager:
    def __init__(self, cfg: AdSettings, bybit: BybitP2PClient, db, telegram,
                 naira_low: Decimal, usdt_low: Decimal,
                 new_cfg: NewModeSettings | None = None,
                 option4_enabled=None):
        self.cfg = cfg
        self.new_cfg = new_cfg or NewModeSettings(sell_min_price=cfg.sell_min_price, min_spread=cfg.min_spread)
        self._option4_enabled = option4_enabled
        self.bybit = bybit
        self.db = db
        self.tg = telegram
        self.naira_low = naira_low
        self.usdt_low = usdt_low
        self.paused = False
        self.last_plan: Plan | None = None
        self._last_run = 0.0
        self._user_id: str | None = None

    def _use_option4_spread(self) -> bool:
        if self._option4_enabled is not None:
            return bool(self._option4_enabled())
        return self.new_cfg.taker_assist

    def enabled(self) -> tuple[bool, str]:
        if self.cfg.is_new:
            if self.new_cfg.sell_min_price <= 0:
                return False, "Set NEW_SELL_MIN_PRICE in .env to turn on ad pricing (NEW mode)."
        else:
            if self.cfg.sell_min_price <= 0 or self.cfg.buy_max_price <= 0:
                return False, "Set SELL_MIN_PRICE and BUY_MAX_PRICE in .env to turn on ad pricing."
            if self.cfg.sell_min_price - self.cfg.buy_max_price < self.cfg.min_spread:
                return False, "SELL_MIN_PRICE must be at least MIN_SPREAD above BUY_MAX_PRICE."
        if self.paused:
            return False, "Ad management paused (/resume to restart)."
        return True, ""

    def _my_ads(self) -> dict[int, dict[str, Any]]:
        """Pick one ad per side, preferring online (10), then hidden/offline (20)."""
        ads: dict[int, dict[str, Any]] = {}
        priority = {AD_STATUS_ONLINE: 0, AD_STATUS_HIDDEN: 1}
        for ad in self.bybit.my_ads():
            if ad.get("tokenId") != self.cfg.token or ad.get("currencyId") != self.cfg.currency:
                continue
            status = str(ad.get("status", AD_STATUS_ONLINE))
            rank = priority.get(status, 2)
            if rank == 2 and "status" in ad:
                continue  # skip completed/deleted ads
            side = int(ad["side"])
            if side not in ads or rank < priority.get(str(ads[side].get("status", AD_STATUS_ONLINE)), 2):
                ads[side] = ad
        return ads

    def tick(self, naira_balance: Decimal | None, usdt_balance: Decimal | None, now: bool = False) -> None:
        """`now` skips the timer: used right after a trade changes the balances."""
        if not now and time.time() - self._last_run < self.cfg.reprice_seconds:
            return
        self._last_run = time.time()
        ok, why = self.enabled()
        if not ok:
            if self.db.get_flag("ads:disabled") != why:
                self.db.set_flag("ads:disabled", why)
                self.tg.send(f"ℹ️ {why}")
            return
        self.db.set_flag("ads:disabled", "")
        if naira_balance is None or usdt_balance is None:
            return  # wait for the first balance check
        try:
            self._run(naira_balance, usdt_balance)
        except (BybitError, requests.RequestException, KeyError) as exc:
            log.warning("Ad update failed: %s", exc)
            self.db.log("ads_error", repr(exc))

    def edit_sell_ad(self, usdt_balance: Decimal | None, usdt_override: Decimal | None = None,
                     relist: bool = False) -> str:
        """Edit the current SELL ad (online or hidden) with the latest fixed price and USDT quantity."""
        ok, why = self.enabled()
        if not ok:
            return why
        if usdt_balance is None:
            return "Waiting for the first Bybit USDT balance check."
        try:
            if self._user_id is None:
                self._user_id = self.bybit.my_user_id()
            mine = self._my_ads()
            if SIDE_SELL not in mine:
                return f"No online or hidden SELL ad found for {self.cfg.token}/{self.cfg.currency}."
            sell_detail = self.bybit.ad_detail(str(mine[SIDE_SELL]["id"]))
            sell_items = self.bybit.online_ads(self.cfg.token, self.cfg.currency, SIDE_SELL)
            p = plan(
                self.cfg,
                competitor_prices(sell_items, self._user_id, self.cfg.min_competitor_usdt, SIDE_SELL),
                [],
                self.naira_low, Decimal("0"), usdt_balance, self.naira_low, self.usdt_low,
                Decimal("0"),
                new_cfg=self.new_cfg,
                use_option4_spread=self._use_option4_spread() if self.cfg.is_new else None,
            )
            qty_target = (usdt_override.quantize(CENT, ROUND_DOWN)
                          if usdt_override is not None and usdt_override > 0
                          else target_sell_quantity(usdt_balance, self.cfg.sell_ad_usdt))
            if str(sell_detail.get("priceType", FIXED_PRICE)) != FIXED_PRICE:
                return "SELL ad uses a floating price; switch it to a fixed price for editing."
            is_hidden = str(sell_detail.get("status", AD_STATUS_ONLINE)) == AD_STATUS_HIDDEN
            action = "ACTIVE" if (relist and is_hidden) else "MODIFY"
            new_price = p.sell_price if p.sell_price is not None else Decimal(str(sell_detail["price"]))
            clamped_max, max_err = _clamp_sell_max_amount(sell_detail, new_price, qty_target)
            if max_err:
                return f"⚠️ {max_err}"
            body = update_body(sell_detail, new_price, clamped_max, action=action, quantity=qty_target)
            try:
                self.bybit.update_ad(body)
            except BybitError as exc:
                log.warning("Manual SELL ad update rejected (%s); sent=%s detail_keys=%s",
                            exc, json.dumps(body, separators=(",", ":")), sorted(sell_detail.keys()))
                return f"❗ Failed to edit SELL ad: {exc}"
            if relist and is_hidden:
                self.db.set_flag(f"ads:offline:{sell_detail['id']}", "0")
            state_note = "relisted → online" if action == "ACTIVE" else ("kept hidden" if is_hidden else "online")
            qty_note = _num(qty_target) if qty_target is not None else "unchanged"
            max_note = f", max ₦{_num(clamped_max)}" if clamped_max is not None else ""
            msg = f"✏️ SELL ad {sell_detail['id']} updated: price ₦{_num(new_price)}, USDT {qty_note}{max_note} ({state_note})."
            self.db.log("ad_update", msg)
            return msg
        except (BybitError, requests.RequestException, KeyError) as exc:
            log.warning("Manual SELL ad edit failed: %s", exc)
            return f"❗ Failed to edit SELL ad: {exc}"

    def _run(self, naira_balance: Decimal, usdt_balance: Decimal) -> None:
        if self._user_id is None:
            self._user_id = self.bybit.my_user_id()
        mine = self._my_ads()
        sell_items = self.bybit.online_ads(self.cfg.token, self.cfg.currency, SIDE_SELL)
        sell_detail = self.bybit.ad_detail(str(mine[SIDE_SELL]["id"])) if SIDE_SELL in mine else None
        if self.cfg.is_new:
            buy_items = []
            buy_detail = None
        else:
            buy_items = self.bybit.online_ads(self.cfg.token, self.cfg.currency, SIDE_BUY)
            buy_detail = self.bybit.ad_detail(str(mine[SIDE_BUY]["id"])) if SIDE_BUY in mine else None

        p = plan(
            self.cfg,
            competitor_prices(sell_items, self._user_id, self.cfg.min_competitor_usdt, SIDE_SELL),
            competitor_prices(buy_items, self._user_id, self.cfg.min_competitor_usdt, SIDE_BUY),
            naira_balance, self.db.naira_owed(), usdt_balance, self.naira_low, self.usdt_low,
            Decimal(str(buy_detail["minAmount"])) if buy_detail else Decimal("0"),
            new_cfg=self.new_cfg,
            use_option4_spread=self._use_option4_spread() if self.cfg.is_new else None,
        )
        self.last_plan = p
        sell_qty = target_sell_quantity(usdt_balance, self.cfg.sell_ad_usdt) if sell_detail else None
        changes = []
        if sell_detail:
            changes += self._apply(SIDE_SELL, sell_detail, p.sell_price, None, p.sell_online, quantity=sell_qty)
        elif self.cfg.is_new:
            changes.append(f"No SELL ad found on your Bybit account for {self.cfg.token}/{self.cfg.currency}.")
        if buy_detail:
            changes += self._apply(SIDE_BUY, buy_detail, p.buy_price, p.buy_max_amount, p.buy_online)
        message = "\n".join(changes + p.notes)
        if not message or self.db.get_flag("ads:last_message") == message:
            return
        if not self.cfg.auto_ads:
            # Suggestions change with every market move; don't flood the chat.
            last = float(self.db.get_flag("ads:last_suggestion_at") or 0)
            if time.time() - last < SUGGESTION_GAP_SECONDS:
                return
            self.db.set_flag("ads:last_suggestion_at", str(time.time()))
        self.db.set_flag("ads:last_message", message)
        prefix = "🛠 Ads updated:" if self.cfg.auto_ads else "💡 Suggested ad changes (AUTO_ADS is off):"
        self.tg.send(f"{prefix}\n{message}")

    def _apply(self, side: int, detail: dict[str, Any], price: Decimal | None,
               max_amount: Decimal | None, online: bool,
               quantity: Decimal | None = None) -> list[str]:
        name = "SELL" if side == SIDE_SELL else "BUY"
        ad_id = str(detail["id"])
        if str(detail.get("priceType", FIXED_PRICE)) != FIXED_PRICE:
            return [f"{name} ad uses a floating price; switch it to a fixed price for repricing."]
        offline_key = f"ads:offline:{ad_id}"
        bot_offline = self.db.get_flag(offline_key) == "1"
        bybit_hidden = str(detail.get("status", AD_STATUS_ONLINE)) == AD_STATUS_HIDDEN
        is_offline = bot_offline or bybit_hidden

        if not online:
            if is_offline:
                return []
            if self.cfg.auto_ads:
                self.bybit.take_ad_offline(ad_id)
                self.db.set_flag(offline_key, "1")
                self.db.log("ad_offline", f"{name} ad {ad_id} taken offline")
            return [f"{name} ad → offline"]

        current_price = Decimal(str(detail["price"]))
        current_max = Decimal(str(detail["maxAmount"]))
        current_qty = Decimal(str(detail.get("lastQuantity") or detail.get("quantity") or "0"))
        new_price = price if price is not None and abs(price - current_price) >= self.cfg.price_step else None
        new_max = max_amount if max_amount is not None and max_amount != current_max else None
        new_qty = (quantity if quantity is not None and abs(quantity - current_qty) >= CENT else None)

        if side == SIDE_SELL and (new_qty is not None or new_price is not None) and new_max is None:
            effective_price = new_price if new_price is not None else current_price
            effective_qty = new_qty if new_qty is not None else current_qty
            clamped_max, max_err = _clamp_sell_max_amount(detail, effective_price, effective_qty)
            if max_err:
                return [f"⚠️ {max_err}"]
            if clamped_max is not None and clamped_max != current_max:
                new_max = clamped_max

        # Relist automatically if the bot itself took it offline, or if AUTO_RELIST_HIDDEN=true.
        should_relist = bot_offline or (bybit_hidden and self.cfg.auto_relist_hidden)
        if not should_relist and new_price is None and new_max is None and new_qty is None:
            return []

        lines = []
        if should_relist:
            lines.append(f"{name} ad → back online")
        elif bybit_hidden:
            lines.append(f"{name} ad is hidden (updating while hidden; /relist to go live)")
        if new_price is not None:
            lines.append(f"{name} price ₦{current_price} → ₦{new_price}")
        if new_max is not None:
            lines.append(f"{name} max order ₦{current_max} → ₦{new_max}")
        if new_qty is not None:
            lines.append(f"{name} USDT quantity {current_qty} → {_num(new_qty)}")
        if self.cfg.auto_ads:
            action = "ACTIVE" if should_relist else "MODIFY"
            body = update_body(detail, new_price, new_max, action, quantity=new_qty)
            try:
                self.bybit.update_ad(body)
            except BybitError:
                log.warning("%s ad update rejected; sent=%s detail_keys=%s",
                            name, json.dumps(body, separators=(",", ":")), sorted(detail.keys()))
                raise
            if should_relist:
                self.db.set_flag(offline_key, "0")
            self.db.log("ad_update", "; ".join(lines))
        return lines

    def describe(self) -> str:
        ok, why = self.enabled()
        if not ok:
            return why
        p = self.last_plan
        if p is None:
            return "No pricing plan yet; wait a minute."
        mode = "applying automatically" if self.cfg.auto_ads else "suggesting only (AUTO_ADS off)"
        if self.cfg.is_new:
            spread_state = "ON" if self._use_option4_spread() else "OFF"
            qty_mode = f"{self.cfg.sell_ad_usdt} USDT max" if self.cfg.sell_ad_usdt > 0 else "auto (Funding balance)"
            return (f"Ads (NEW advertiser): {mode}\n"
                    f"SELL target ₦{p.sell_price} ({'online' if p.sell_online else 'paused'})\n"
                    f"SELL USDT qty: {qty_mode}\n"
                    f"SELL min: ₦{self.new_cfg.sell_min_price} | Option 4 spread: ₦{self.new_cfg.min_spread} ({spread_state})\n"
                    f"BUY ad: disabled (NEW advertiser level)\n" + "\n".join(p.notes))
        return (f"Ads (REGULAR advertiser): {mode}\nSELL target ₦{p.sell_price}\nBUY target ₦{p.buy_price} "
                f"({'online' if p.buy_online else 'paused'}, max ₦{p.buy_max_amount})\n" + "\n".join(p.notes))
