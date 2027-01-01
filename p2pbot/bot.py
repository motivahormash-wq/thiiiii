"""The bot: watch Bybit P2P orders and Nomba credits, match them, act or alert on Telegram.

While MONITOR_ONLY is on (the default) it never releases crypto or sends
money: the clients refuse to. With MONITOR_ONLY=false, AUTO_RELEASE /
AUTO_PAY / AUTO_REFILL each switch on one kind of automatic action, inside
the limits in autopilot.py and refill.py.
"""

import logging
import threading
import time
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from . import webhook
from .ads import AdManager
from .autopilot import Autopilot, find_bank_code
from .bybit_client import (SIDE_BUY, SIDE_SELL, STATUS_APPEALING, STATUS_CANCELLED, STATUS_FINISHED,
                           STATUS_WAITING_BUYER_PAY, STATUS_WAITING_SELLER_RELEASE, BybitError,
                           BybitP2PClient, P2POrder, mask_proxy, validate_proxy_url)
from .config import Settings, load_settings
from .db import Database
from .matcher import Decision, match_sell_order
from .new_restock import NewModeRestocker
from .nomba_client import NombaClient, NombaError
from .refill import Refiller
from .telegram import Telegram

log = logging.getLogger("p2pbot")

BALANCE_CHECK_SECONDS = 60
ERROR_REPEAT_SECONDS = 10 * 60
CONFIRMED_STATUSES = {"SUCCESS", "PAYMENT_SUCCESSFUL"}

__all__ = ["Bot", "find_bank_code", "main"]


class Bot:
    def __init__(self, settings: Settings, bybit: BybitP2PClient, nomba: NombaClient,
                 db: Database, telegram: Telegram, withdrawer: BybitP2PClient | None = None):
        self.s = settings
        self.bybit = bybit
        self.nomba = nomba
        self.db = db
        self.tg = telegram
        self.naira_balance: Decimal | None = None
        self.usdt_balance: Decimal | None = None
        self._last_balance_check = 0.0
        # Set when a trade or payment changed the balances; the main loop then
        # re-checks balances, ads and refill straight away instead of waiting.
        self._balances_changed = threading.Event()
        self.webhook_tolerance: float | None = webhook.TOLERANCE_SECONDS
        self.new_restock = NewModeRestocker(
            settings.new_mode, settings.ads.is_new, settings.ads.min_competitor_usdt,
            bybit, db, telegram, settings.usdt_low_threshold,
        )
        self.ads = AdManager(settings.ads, bybit, db, telegram,
                             settings.naira_low_threshold, settings.usdt_low_threshold,
                             new_cfg=settings.new_mode,
                             option4_enabled=self.new_restock.option4_enabled)
        self.autopilot = Autopilot(settings.auto, settings.monitor_only, bybit, nomba, db)
        self.withdrawer = withdrawer
        self.refiller = Refiller(settings.refill, settings.monitor_only, nomba, db, telegram,
                                 settings.naira_low_threshold, settings.usdt_low_threshold, withdrawer)
        proxy_url, _ = self.active_proxy()
        if proxy_url:
            self._apply_proxy(proxy_url)

    def active_proxy(self) -> tuple[str, str]:
        """Return (proxy_url, source) where source is 'Telegram', '.env', or 'none'."""
        saved = self.db.get_flag("bybit:proxy")
        if saved is not None:
            return saved, "Telegram"
        if self.s.bybit_proxy:
            return self.s.bybit_proxy, ".env"
        return "", "none"

    def _apply_proxy(self, url: str) -> None:
        for client in (self.bybit, self.withdrawer):
            if client is not None and hasattr(client, "set_proxy"):
                client.set_proxy(url)

    # --- alerts ---

    def notify_once(self, order_id: str, notice: str, text: str) -> None:
        """Send `text` unless this order already got this exact notice."""
        if self.db.last_notice(order_id) == notice:
            return
        self.db.set_last_notice(order_id, notice)
        self.db.log("alert", text, order_id)
        self.tg.send(text)

    # --- incoming bank credits (called from the webhook thread) ---

    def on_webhook(self, raw_body: bytes, headers: dict[str, str]) -> int:
        try:
            event = webhook.verify(raw_body, headers, self.s.nomba_webhook_secret, self.webhook_tolerance)
        except webhook.WebhookError as exc:
            log.warning("Rejected webhook: %s", exc)
            self.db.log("webhook_rejected", str(exc))
            return 401
        credit = webhook.parse_incoming_credit(event)
        if credit is None:
            return 200
        # The signature doesn't cover the amount: ask Nomba what really arrived.
        try:
            txn = self.nomba.get_transaction(credit.transaction_id)
        except (NombaError, requests.RequestException) as exc:
            self.db.log("credit_unconfirmed", f"{credit.transaction_id}: {exc}")
            self.tg.send(f"⚠️ Webhook said ₦{credit.amount_hint} arrived from {credit.sender_name}, "
                         f"but Nomba could not confirm it ({exc}). Check the Nomba app.")
            return 500  # Nomba will retry the webhook
        status = str(txn.get("status", "")).upper()
        if status not in CONFIRMED_STATUSES:
            self.db.log("credit_not_successful", f"{credit.transaction_id} status={status}")
            return 200
        amount = Decimal(str(txn.get("amount", "0")))
        if amount != credit.amount_hint:
            self.db.log("credit_amount_mismatch",
                        f"{credit.transaction_id} webhook={credit.amount_hint} api={amount}")
        if self.db.add_credit(credit.transaction_id, amount, credit.sender_name, credit.sender_bank,
                              credit.received_at, event):
            self.db.log("credit", f"₦{amount} from {credit.sender_name} ({credit.sender_bank})")
            self.tg.send(f"💰 ₦{amount} received from {credit.sender_name} ({credit.sender_bank}).")
            self._balances_changed.set()
        return 200

    # --- orders ---

    def process_order(self, order: P2POrder) -> None:
        previous = self.db.upsert_order(order.order_id, order.side, order.status, order.amount, order.quantity,
                                        order.price, order.counterparty_real_name, order.created_ms)
        if previous is not None and previous != order.status and order.status in (STATUS_CANCELLED, STATUS_FINISHED):
            # A trade just closed: naira or USDT moved, and naira reserved for
            # it may be free again. Get ready for the next order now.
            self._balances_changed.set()
        oid = order.order_id
        who = order.counterparty_real_name or order.counterparty_nickname
        summary = f"{order.quantity} {order.token} @ ₦{order.price} = ₦{order.amount}"

        if order.status == STATUS_APPEALING:
            self.notify_once(oid, "appeal", f"🚨 Order {oid} is under APPEAL ({summary}, {who}). Handle it in Bybit.")
        elif order.status in (STATUS_CANCELLED, STATUS_FINISHED):
            label = "cancelled" if order.status == STATUS_CANCELLED else "completed"
            payout = self.db.payout(oid) if order.side == SIDE_BUY else None
            prepaid = self.db.credit_for_order(oid) if order.side == SIDE_SELL else None
            if order.status == STATUS_CANCELLED and payout and payout["status"] not in ("REFUND", "CANCELLED"):
                self.notify_once(oid, "cancelled_after_pay",
                                 f"🚨 BUY {oid} was CANCELLED but the bot sent ₦{payout['amount']} to "
                                 f"{payout['account_name']} (status {payout['status']}). Contact the seller / "
                                 f"Bybit support now to get the USDT or the money back.")
            elif order.status == STATUS_CANCELLED and prepaid and (self.db.last_notice(oid) or "").startswith("prepaid:"):
                self.notify_once(oid, "cancelled_after_credit",
                                 f"🚨 SELL {oid} was CANCELLED after ₦{prepaid.amount} arrived from "
                                 f"{prepaid.sender_name!r}. Check Nomba and refund/resolve with the buyer.")
            else:
                self.notify_once(oid, label, f"Order {oid} {label}.")
        elif order.side == SIDE_SELL:
            self._process_sell(order, who, summary)
        elif order.side == SIDE_BUY:
            self._process_buy(order, who, summary)

    def _process_sell(self, order: P2POrder, buyer: str, summary: str) -> None:
        oid = order.order_id
        last_notice = self.db.last_notice(oid) or ""

        # Release path once buyer clicks Paid on Bybit (status 20).
        if order.status == STATUS_WAITING_SELLER_RELEASE:
            if self.autopilot.approved("release", oid):
                message = self.autopilot.release(order, "Approved by you")
                self._balances_changed.set()
                if message:
                    self.notify_once(oid, "release_approved", message)
                return
            if last_notice.startswith("paid:"):
                return  # already matched and handled/released
            if last_notice.startswith("prepaid:"):
                prepaid = self.db.credit_for_order(oid)
                if prepaid is not None:
                    reason = f"₦{prepaid.amount} from {prepaid.sender_name!r} matches buyer {order.buyer_real_name!r}"
                    message = self.autopilot.release(order, reason)
                    self._balances_changed.set()
                    if message:
                        self.notify_once(oid, f"paid:{prepaid.txn_id}", message)
                    return
        elif order.status == STATUS_WAITING_BUYER_PAY:
            if last_notice.startswith("prepaid:") or last_notice.startswith("paid:"):
                return  # payment already received & claimed; waiting for buyer to mark paid
            self.notify_once(oid, "sell_new", f"🟡 SELL {oid}: {summary} to {buyer}. Waiting for buyer to pay.")
        else:
            return

        # Match incoming Nomba credits right away — even while status is still waiting for buyer to pay.
        window = self.s.payment_window_minutes * 60
        created = order.created_ms / 1000
        result = match_sell_order(order.amount, order.buyer_real_name, created, window,
                                  self.db.credits_since(created - 600),
                                  require_name_match=self.autopilot.kyc_enabled(),
                                  amount_tolerance=self.s.payment_amount_tolerance)
        if result.decision == Decision.PAID and result.credit:
            if not self.db.mark_credit_used(result.credit.txn_id, oid):
                return  # another order claimed it a moment ago; re-check next poll
            if order.status == STATUS_WAITING_BUYER_PAY:
                self.notify_once(
                    oid, f"prepaid:{result.credit.txn_id}",
                    f"✅ SELL {oid}: payment already received ({result.reason}) before buyer clicked Paid on Bybit. "
                    f"Claimed for this order — waiting for buyer to mark paid so I can release.",
                )
            else:
                message = self.autopilot.release(order, result.reason)
                self._balances_changed.set()
                if message:
                    self.notify_once(oid, f"paid:{result.credit.txn_id}", message)
        elif result.decision == Decision.REVIEW and result.credit:
            self.notify_once(oid, f"review:{result.credit.txn_id}",
                             f"⚠️ SELL {oid}: {result.reason}")
        elif order.status == STATUS_WAITING_SELLER_RELEASE:
            self.notify_once(oid, "sell_claimed_unpaid",
                             f"⏳ SELL {oid}: buyer {buyer} marked paid, but no matching ₦{order.amount} "
                             f"credit yet. Do NOT release.")

    def _process_buy(self, order: P2POrder, seller: str, summary: str) -> None:
        oid = order.order_id
        if order.status == STATUS_WAITING_SELLER_RELEASE:
            self.notify_once(oid, "buy_marked_paid", f"🔵 BUY {oid}: marked paid, waiting for {seller} to release.")
            return
        if order.status != STATUS_WAITING_BUYER_PAY:
            return
        outcome = self.autopilot.handle_buy(order)
        if outcome:
            if outcome[0] in ("paid_marked", "payout_pending", "payout_unclear"):
                self._balances_changed.set()  # naira just left Nomba
            self.notify_once(oid, *outcome)

    def poll_orders(self) -> None:
        pending = self.bybit.pending_order_ids()
        # Orders that dropped off the pending list finished or were cancelled:
        # fetch them once more so they stop counting as naira we owe.
        stale = [oid for oid in self.db.open_order_ids() if oid not in pending]
        for order_id in pending:
            self.process_order(self.bybit.order_detail(order_id))
        for order_id in stale:
            try:
                self.process_order(self.bybit.order_detail(order_id))
            except (BybitError, requests.RequestException) as exc:
                log.warning("Could not refresh order %s: %s", order_id, exc)

    # --- balances ---

    def check_balances(self, now: bool = False) -> None:
        if not now and time.time() - self._last_balance_check < BALANCE_CHECK_SECONDS:
            return
        self._last_balance_check = time.time()
        try:
            self.naira_balance = self.nomba.balance()
            # Free naira: what's left after paying sellers on orders already open.
            self._low_alert("free naira", self.naira_balance - self.db.naira_owed(),
                            self.s.naira_low_threshold, "₦")
        except (NombaError, requests.RequestException) as exc:
            log.warning("Nomba balance failed: %s", exc)
        try:
            self.usdt_balance = self.bybit.usdt_funding_balance()
            self._low_alert("usdt", self.usdt_balance, self.s.usdt_low_threshold, "USDT ")
        except (BybitError, requests.RequestException) as exc:
            log.warning("Bybit balance failed: %s", exc)

    def _low_alert(self, name: str, value: Decimal, threshold: Decimal, unit: str) -> None:
        key = f"low:{name}"
        is_low = value < threshold
        was_low = self.db.get_flag(key) == "1"
        if is_low and not was_low:
            self.tg.send(f"📉 {name.upper()} low: {unit}{value} (alert level {unit}{threshold}).")
        elif was_low and not is_low:
            self.tg.send(f"📈 {name.upper()} back above alert level: {unit}{value}.")
        self.db.set_flag(key, "1" if is_low else "0")

    def _report_error(self, exc: Exception) -> None:
        """Tell the owner about a loop error, but the same error at most every
        10 minutes: the loop retries every few seconds and would flood Telegram."""
        text = f"❗ Bot error: {exc}"
        last_text = self.db.get_flag("error:last_text")
        last_at = float(self.db.get_flag("error:last_at") or 0)
        if text == last_text and time.time() - last_at < ERROR_REPEAT_SECONDS:
            return
        self.db.set_flag("error:last_text", text)
        self.db.set_flag("error:last_at", str(time.time()))
        self.tg.send(text)

    def after_trade(self) -> None:
        """Right after money moved: re-read balances, then let the ad manager and
        the refiller react at once, so the bot is ready before the next order."""
        self._balances_changed.clear()
        self.check_balances(now=True)
        if self.naira_balance is not None:
            free = self.naira_balance - self.db.naira_owed()
            usdt = "unknown" if self.usdt_balance is None else f"{self.usdt_balance} USDT"
            self.db.log("after_trade", f"Nomba ₦{self.naira_balance} (free ₦{free}), Bybit {usdt}")
        self.ads.tick(self.naira_balance, self.usdt_balance, now=True)
        self.refiller.tick(self.naira_balance, self.usdt_balance, now=True)
        if self.s.ads.is_new:
            self.new_restock.tick(self.naira_balance, self.usdt_balance, now=True)

    # --- telegram commands ---

    def status_text(self, _args: str = "") -> str:
        counts = self.db.order_counts()
        naira = "unknown" if self.naira_balance is None else f"₦{self.naira_balance}"
        usdt = "unknown" if self.usdt_balance is None else f"{self.usdt_balance} USDT"
        a = self.s.auto
        if self.s.monitor_only:
            mode = "MONITOR ONLY (no money moves)"
        elif self.autopilot.stopped:
            mode = "LIVE, autopilot STOPPED (/go to resume)"
        else:
            on = [n for n, v in (("release", a.auto_release), ("pay", a.auto_pay),
                                 ("refill", self.s.refill.auto_refill)) if v]
            mode = f"LIVE, automatic: {', '.join(on) or 'nothing'}"
        level = "NEW (SELL ads only)" if self.s.ads.is_new else "REGULAR (BUY and SELL ads)"
        kyc = "ON" if self.autopilot.kyc_enabled() else "OFF"
        extra = ""
        if self.s.ads.is_new:
            opt1 = "ON" if self.new_restock.option1_enabled() else "OFF"
            opt4 = "ON" if self.new_restock.option4_enabled() else "OFF"
            extra = (f"\nOption 1 (restock alerts): {opt1}"
                     f"\nOption 4 (taker assist): {opt4}"
                     f"\nNew sell min: ₦{self.s.new_mode.sell_min_price} | New min spread: ₦{self.s.new_mode.min_spread}")
        today = self.db.auto_total_today(("release", "pay"))
        proxy_url, _ = self.active_proxy()
        return (f"Mode: {mode}\nAdvertiser level: {level}\nKYC name check: {kyc}{extra}\n"
                f"Bybit proxy: {mask_proxy(proxy_url)}\n"
                f"Nomba: {naira}\nBybit funding: {usdt}\n"
                f"Handled automatically today: ₦{today} of ₦{a.daily_limit}\n"
                f"Naira owed on open BUY orders: ₦{self.db.naira_owed()}\n"
                f"Orders seen by status: {counts or 'none yet'}")

    def stop_autopilot(self, _args: str = "") -> str:
        self.autopilot.stop()
        return "🛑 Autopilot STOPPED: no automatic releases, payments or refills. /go to resume."

    def start_autopilot(self, _args: str = "") -> str:
        self.autopilot.start()
        return "▶️ Autopilot running again."

    def approve_release(self, args: str) -> str:
        order_id = args.strip()
        if not order_id:
            return "Usage: /release ORDER_ID"
        if self.s.monitor_only:
            return "MONITOR_ONLY is on, so the bot can't release. Release it in Bybit."
        self.autopilot.approve("release", order_id)
        return f"OK: releasing SELL {order_id} on the next check (a few seconds) if it's waiting for release."

    def approve_pay(self, args: str) -> str:
        order_id = args.strip()
        if not order_id:
            return "Usage: /pay ORDER_ID"
        if self.s.monitor_only:
            return "MONITOR_ONLY is on, so the bot can't pay. Pay by hand."
        if self.db.payout(order_id):
            return f"BUY {order_id} already has a payment; it won't be sent twice."
        self.autopilot.approve("pay", order_id)
        self.db.set_last_notice(order_id, "")  # let the next check report the payment
        return f"OK: paying BUY {order_id} on the next check (a few seconds) if it's still waiting for payment."

    def refill_now(self, _args: str = "") -> str:
        return self.refiller.tick(self.naira_balance, self.usdt_balance, force=True) or "Nothing to refill."

    def pause_ads(self, _args: str = "") -> str:
        self.ads.paused = True
        self.db.log("ads_paused", "paused from Telegram")
        return "⏸ Ad changes paused. Your ads stay as they are now. /resume to restart."

    def resume_ads(self, _args: str = "") -> str:
        self.ads.paused = False
        self.db.log("ads_resumed", "resumed from Telegram")
        return "▶️ Ad management resumed."

    def toggle_option1(self, args: str = "") -> str:
        val = args.strip().lower()
        if not val:
            state = "ON" if self.new_restock.option1_enabled() else "OFF"
            return f"Option 1 (restock alerts) is {state}. Use /option1 on or /option1 off."
        if val not in ("on", "off"):
            return "Usage: /option1 on  or  /option1 off"
        self.new_restock.set_option1(val == "on")
        return f"Option 1 (restock alerts) turned {'ON' if val == 'on' else 'OFF'}."

    def toggle_option4(self, args: str = "") -> str:
        val = args.strip().lower()
        if not val:
            state = "ON" if self.new_restock.option4_enabled() else "OFF"
            return f"Option 4 (taker assist) is {state}. Use /option4 on or /option4 off."
        if val not in ("on", "off"):
            return "Usage: /option4 on  or  /option4 off"
        self.new_restock.set_option4(val == "on")
        return f"Option 4 (taker assist) turned {'ON' if val == 'on' else 'OFF'}."

    def toggle_kyc(self, args: str = "") -> str:
        val = args.strip().lower()
        if not val:
            state = "ON" if self.autopilot.kyc_enabled() else "OFF"
            return f"KYC name check is {state}. Use /kyc on or /kyc off."
        if val not in ("on", "off"):
            return "Usage: /kyc on  or  /kyc off"
        on = val == "on"
        self.autopilot.set_kyc(on)
        if on:
            return "🛡 KYC name check turned ON: bank account/sender name must match Bybit KYC name."
        return "⚠️ KYC name check turned OFF: name mismatches will warn instead of blocking (higher third-party fraud risk)."

    def find_buys_now(self, _args: str = "") -> str:
        return (self.new_restock.tick(self.naira_balance, self.usdt_balance, force=True)
                or "No restock report right now.")

    def edit_ad_cmd(self, args: str = "") -> str:
        usdt_override = None
        if args.strip():
            try:
                usdt_override = Decimal(args.strip())
                if usdt_override <= 0:
                    return "USDT amount must be greater than 0. Example: /editad 50"
            except Exception:
                return "Usage: /editad [USDT_AMOUNT]  (leave blank to use Funding balance)"
        return self.ads.edit_sell_ad(self.usdt_balance, usdt_override=usdt_override, relist=False)

    def relist_ad_cmd(self, args: str = "") -> str:
        usdt_override = None
        if args.strip():
            try:
                usdt_override = Decimal(args.strip())
                if usdt_override <= 0:
                    return "USDT amount must be greater than 0. Example: /relist 50"
            except Exception:
                return "Usage: /relist [USDT_AMOUNT]  (leave blank to use Funding balance)"
        return self.ads.edit_sell_ad(self.usdt_balance, usdt_override=usdt_override, relist=True)

    def proxy_status_text(self) -> str:
        proxy_url, source = self.active_proxy()
        src_note = f" (from {source})" if source != "none" else ""
        return (
            f"🌐 Bybit proxy: {mask_proxy(proxy_url)}{src_note}\n\n"
            "Set a proxy (saved across restarts):\n"
            "/proxy http://user:pass@host:port\n"
            "/proxy socks5h://user:pass@host:port\n\n"
            "Other commands:\n"
            "/proxy test — check outbound IP\n"
            "/proxy off — turn proxy off (direct)\n"
            "/proxy reset — use BYBIT_PROXY from .env\n\n"
            "Tip: whitelist the proxy IP in Bybit API Management."
        )

    def proxy_cmd(self, args: str = "") -> str:
        raw = args.strip()
        if not raw:
            return self.proxy_status_text()
        lower = raw.lower()
        if lower == "test":
            if self.bybit is None or not hasattr(self.bybit, "check_exit_ip"):
                return "Bybit client is not ready yet."
            try:
                ip = self.bybit.check_exit_ip()
            except (BybitError, requests.RequestException) as exc:
                return f"❗ Proxy IP check failed: {exc}"
            proxy_url, _ = self.active_proxy()
            return (f"🌐 Outbound IP for Bybit: {ip}\n"
                    f"Proxy: {mask_proxy(proxy_url)}\n"
                    "Make sure this IP is whitelisted on your Bybit API key.")
        if lower in ("off", "none", "disable", "delete", "clear"):
            self._apply_proxy("")
            self.db.set_flag("bybit:proxy", "")
            self.db.log("proxy_updated", "Bybit proxy deleted/turned OFF from Telegram")
            return "🗑 Bybit proxy deleted and turned OFF (connecting directly from VPS)."
        if lower == "reset":
            self.db.delete_flag("bybit:proxy")
            env_proxy = self.s.bybit_proxy
            try:
                self._apply_proxy(env_proxy)
            except ValueError as exc:
                return f"❗ BYBIT_PROXY in .env is invalid: {exc}"
            self.db.log("proxy_updated", f"Bybit proxy reset to .env: {mask_proxy(env_proxy)}")
            return f"🌐 Bybit proxy reset to .env: {mask_proxy(env_proxy)}"
        try:
            url = validate_proxy_url(raw)
        except ValueError as exc:
            return f"❗ {exc}"
        self._apply_proxy(url)
        self.db.set_flag("bybit:proxy", url)
        masked = mask_proxy(url)
        self.db.log("proxy_updated", f"Bybit proxy set to {masked} from Telegram")
        return (f"✅ Bybit proxy saved: {masked}\n"
                "It applies immediately and survives restarts.\n"
                "Send /proxy test to confirm the outbound IP, then whitelist that IP on your Bybit API key.")

    def dashboard_buttons(self) -> list[list[dict[str, str]]]:
        auto_label = "⏸ Autopilot: ON" if not self.autopilot.stopped else "▶️ Autopilot: STOPPED"
        kyc_label = "🛡 KYC: ON" if self.autopilot.kyc_enabled() else "⚠️ KYC: OFF"
        ads_label = "📢 Ads: ON" if not self.ads.paused else "⏸ Ads: PAUSED"
        rows: list[list[dict[str, str]]] = [
            [
                {"text": "🔄 Refresh", "callback_data": "dash:refresh"},
                {"text": "📊 Prices", "callback_data": "dash:prices"},
            ],
            [
                {"text": auto_label, "callback_data": "toggle:autopilot"},
                {"text": kyc_label, "callback_data": "toggle:kyc"},
            ],
            [
                {"text": ads_label, "callback_data": "toggle:ads"},
                {"text": "✏️ Edit Ad", "callback_data": "act:editad"},
            ],
        ]
        if self.s.ads.is_new:
            opt1_label = "📦 Opt 1: ON" if self.new_restock.option1_enabled() else "📦 Opt 1: OFF"
            opt4_label = "🛒 Opt 4: ON" if self.new_restock.option4_enabled() else "🛒 Opt 4: OFF"
            rows.append([
                {"text": opt1_label, "callback_data": "toggle:opt1"},
                {"text": opt4_label, "callback_data": "toggle:opt4"},
            ])
            rows.append([
                {"text": "🔍 Find Cheap Buys Now", "callback_data": "act:findbuys"},
                {"text": "🚀 Relist Ad", "callback_data": "act:relist"},
            ])
        else:
            rows.append([
                {"text": "🔄 Refill Naira Now", "callback_data": "act:refill"},
                {"text": "🚀 Relist Ad", "callback_data": "act:relist"},
            ])
        rows.append([
            {"text": "🌐 Proxy", "callback_data": "dash:proxy"},
        ])
        return rows

    def proxy_buttons(self, tested: bool = False) -> list[list[dict[str, str]]]:
        proxy_url, source = self.active_proxy()
        rows: list[list[dict[str, str]]] = [
            [{"text": "🔎 Test Again" if tested else "🔎 Test Proxy IP", "callback_data": "act:proxytest"}],
        ]
        if proxy_url or source == "Telegram":
            rows.append([{"text": "🗑 Delete Proxy", "callback_data": "act:proxydelete"}])
        rows.append([{"text": "⬅ Back to Dashboard", "callback_data": "dash:home"}])
        return rows

    def dashboard(self, _args: str = "") -> tuple[str, list[list[dict[str, str]]]]:
        return f"🤖 P2P Bot Dashboard\n\n{self.status_text()}", self.dashboard_buttons()

    def handle_callback(self, data: str, message_id: int) -> str:
        back_btn = [[{"text": "⬅ Back to Dashboard", "callback_data": "dash:home"}]]
        if data in ("dash:refresh", "dash:home"):
            if data == "dash:refresh":
                self.check_balances(now=True)
            text, buttons = self.dashboard()
            if message_id:
                self.tg.edit_message(message_id, text, buttons)
            return "Dashboard refreshed" if data == "dash:refresh" else ""
        if data == "dash:prices":
            if message_id:
                self.tg.edit_message(message_id, self.ads.describe(), back_btn)
            return "Showing ad prices"
        if data == "toggle:autopilot":
            if self.autopilot.stopped:
                self.autopilot.start()
                toast = "Autopilot resumed"
            else:
                self.autopilot.stop()
                toast = "Autopilot stopped"
            text, buttons = self.dashboard()
            if message_id:
                self.tg.edit_message(message_id, text, buttons)
            return toast
        if data == "toggle:kyc":
            new_state = not self.autopilot.kyc_enabled()
            self.autopilot.set_kyc(new_state)
            text, buttons = self.dashboard()
            if message_id:
                self.tg.edit_message(message_id, text, buttons)
            return "KYC check ON" if new_state else "KYC check OFF (mismatch warning only)"
        if data == "toggle:ads":
            if self.ads.paused:
                self.resume_ads()
                toast = "Ads resumed"
            else:
                self.pause_ads()
                toast = "Ads paused"
            text, buttons = self.dashboard()
            if message_id:
                self.tg.edit_message(message_id, text, buttons)
            return toast
        if data == "toggle:opt1":
            new_state = not self.new_restock.option1_enabled()
            self.new_restock.set_option1(new_state)
            text, buttons = self.dashboard()
            if message_id:
                self.tg.edit_message(message_id, text, buttons)
            return f"Option 1 {'ON' if new_state else 'OFF'}"
        if data == "toggle:opt4":
            new_state = not self.new_restock.option4_enabled()
            self.new_restock.set_option4(new_state)
            text, buttons = self.dashboard()
            if message_id:
                self.tg.edit_message(message_id, text, buttons)
            return f"Option 4 {'ON' if new_state else 'OFF'}"
        if data == "act:editad":
            report = self.edit_ad_cmd()
            if message_id:
                self.tg.edit_message(message_id, report, back_btn)
            return "Edited SELL ad"
        if data == "act:relist":
            report = self.relist_ad_cmd()
            if message_id:
                self.tg.edit_message(message_id, report, back_btn)
            return "Updated & relisted SELL ad"
        if data == "act:findbuys":
            report = self.find_buys_now()
            if message_id:
                self.tg.edit_message(message_id, report, back_btn)
            return "Scanned merchant SELL ads"
        if data == "act:refill":
            report = self.refill_now()
            if message_id:
                self.tg.edit_message(message_id, report, back_btn)
            return "Checked naira refill"
        if data == "dash:proxy":
            if message_id:
                self.tg.edit_message(message_id, self.proxy_status_text(), self.proxy_buttons())
            return "Proxy settings"
        if data == "act:proxytest":
            report = self.proxy_cmd("test")
            if message_id:
                self.tg.edit_message(message_id, report, self.proxy_buttons(tested=True))
            return "Tested proxy IP"
        if data == "act:proxydelete":
            report = self.proxy_cmd("delete")
            if message_id:
                self.tg.edit_message(message_id, f"{report}\n\n{self.proxy_status_text()}", self.proxy_buttons())
            return "Proxy deleted"
        return ""

    def run_forever(self) -> None:
        self.tg.send(f"🤖 Bot started.\n\n{self.status_text()}", buttons=self.dashboard_buttons())
        commands = {
            "/start": self.dashboard,
            "/menu": self.dashboard,
            "/status": self.dashboard,
            "/balance": self.dashboard,
            "/prices": lambda _args="": self.ads.describe(),
            "/pause": self.pause_ads,
            "/resume": self.resume_ads,
            "/editad": self.edit_ad_cmd,
            "/relist": self.relist_ad_cmd,
            "/stop": self.stop_autopilot,
            "/go": self.start_autopilot,
            "/release": self.approve_release,
            "/pay": self.approve_pay,
            "/refill": self.refill_now,
            "/option1": self.toggle_option1,
            "/option4": self.toggle_option4,
            "/kyc": self.toggle_kyc,
            "/findbuys": self.find_buys_now,
            "/proxy": self.proxy_cmd,
            "/help": lambda _args="": (
                "/start, /menu: interactive dashboard with inline buttons\n"
                "/status: balances, mode, advertiser level, toggles\n"
                "/editad [USDT]: edit SELL ad price & USDT qty (keeps hidden if hidden)\n"
                "/relist [USDT]: edit SELL ad price & USDT qty and bring it online\n"
                "/proxy [URL|test|off|reset]: set, test, or clear the Bybit proxy\n"
                "/stop, /go: halt or resume ALL automatic releases, payments and refills\n"
                "/release ID: release a SELL order the bot held back\n"
                "/pay ID: pay a BUY order the bot held back\n"
                "/refill: try a naira refill now (REGULAR mode)\n"
                "/option1 on|off: smart restock alerts (NEW mode)\n"
                "/option4 on|off: taker restock assist & spread guard (NEW mode)\n"
                "/findbuys: scan other merchants' SELL ads now (NEW mode)\n"
                "/kyc on|off: toggle strict KYC name matching\n"
                "/prices: ad pricing plan; /pause, /resume: ad changes"),
        }
        while True:
            try:
                self.poll_orders()
                self.check_balances()
                if self._balances_changed.is_set():
                    self.after_trade()
                self.ads.tick(self.naira_balance, self.usdt_balance)
                self.refiller.tick(self.naira_balance, self.usdt_balance)
                if self.s.ads.is_new:
                    self.new_restock.tick(self.naira_balance, self.usdt_balance)
            except Exception as exc:  # keep running; tell the owner
                log.exception("Loop error")
                self.db.log("error", repr(exc))
                self._report_error(exc)
            # Always poll Telegram so /proxy off (and Delete Proxy) still works if Bybit is unreachable.
            try:
                self.tg.handle_commands(commands, on_callback=self.handle_callback)
            except Exception as exc:
                log.exception("Telegram command loop error")
                self.db.log("error", repr(exc))
                self._report_error(exc)
            time.sleep(self.s.poll_seconds)


def make_webhook_handler(bot: Bot) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            if self.path != "/webhooks/nomba":
                self.send_response(404)
                self.end_headers()
                return
            length = min(int(self.headers.get("Content-Length", 0)), 1_000_000)
            body = self.rfile.read(length)
            code = bot.on_webhook(body, dict(self.headers.items()))
            self.send_response(code)
            self.end_headers()

        def log_message(self, fmt: str, *args) -> None:
            log.info("webhook %s", fmt % args)

    return Handler


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings()
    db = Database(settings.db_path)
    r = settings.refill
    withdrawer = (BybitP2PClient(r.bybit_withdraw_key, r.bybit_withdraw_secret, settings.bybit_base_url,
                                 monitor_only=settings.monitor_only)
                  if r.bybit_withdraw_key and r.bybit_withdraw_secret else None)
    bot = Bot(
        settings,
        BybitP2PClient(settings.bybit_api_key, settings.bybit_api_secret, settings.bybit_base_url,
                       monitor_only=settings.monitor_only),
        NombaClient(settings.nomba_client_id, settings.nomba_client_secret, settings.nomba_account_id,
                    settings.nomba_base_url, monitor_only=settings.monitor_only),
        db,
        Telegram(settings.telegram_bot_token, settings.telegram_chat_id),
        withdrawer=withdrawer,
    )
    server = ThreadingHTTPServer((settings.webhook_host, settings.webhook_port), make_webhook_handler(bot))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("Webhook listener on %s:%s/webhooks/nomba", settings.webhook_host, settings.webhook_port)
    bot.run_forever()


if __name__ == "__main__":
    main()
