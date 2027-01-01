import json
from decimal import Decimal
from pathlib import Path

import pytest

from p2pbot.bot import Bot, find_bank_code
from p2pbot.bybit_client import (SIDE_BUY, SIDE_SELL, STATUS_WAITING_BUYER_PAY, STATUS_WAITING_SELLER_RELEASE,
                                 BybitError, BybitP2PClient, P2POrder, PaymentTerm, sign)
from p2pbot.config import Settings
from p2pbot.db import Database
from p2pbot.nomba_client import NombaClient, NombaError
from p2pbot.webhook import compute_signature

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "nomba-webhook.json").read_text())
KEY = "test-signing-key"
ORDER_MS = 1_759_142_000_000  # shortly before the fixture's 2025-09-29T10:51:44Z credit


class FakeTelegram:
    def __init__(self):
        self.sent: list[str] = []

    def send(self, text):
        self.sent.append(text)


class FakeNomba:
    def __init__(self, txn_amount="10", status="SUCCESS"):
        self.txn = {"amount": txn_amount, "status": status}

    def get_transaction(self, ref):
        return self.txn

    def banks(self):
        return [{"code": "058", "name": "Guaranty Trust Bank"}, {"code": "044", "name": "Access Bank"}]

    def lookup_account_name(self, account_no, code):
        return {"0123456789": "ADEBAYO TUNDE"}.get(account_no, "SOMEONE ELSE")


def settings(**overrides):
    base = dict(bybit_api_key="k", bybit_api_secret="s", bybit_base_url="https://x", nomba_client_id="c",
                nomba_client_secret="s", nomba_account_id="a", nomba_base_url="https://x",
                nomba_webhook_secret=KEY, telegram_bot_token="t", telegram_chat_id="1", db_path=":memory:",
                poll_seconds=1, webhook_host="127.0.0.1", webhook_port=0, payment_window_minutes=30,
                naira_low_threshold=Decimal("500000"), usdt_low_threshold=Decimal("300"), monitor_only=True)
    base.update(overrides)
    return Settings(**base)


def make_bot(nomba=None):
    bot = Bot(settings(), bybit=None, nomba=nomba or FakeNomba(), db=Database(":memory:"), telegram=FakeTelegram())
    bot.webhook_tolerance = None  # the fixture's timestamp is in the past
    return bot


def deliver(bot, event):
    ts = "2025-09-29T10:51:44Z"
    hdrs = {"nomba-signature": compute_signature(event, ts, KEY), "nomba-timestamp": ts}
    return bot.on_webhook(json.dumps(event).encode(), hdrs)


def sell_order(status, amount="10", buyer="John Doe"):
    return P2POrder("o1", SIDE_SELL, status, "USDT", "NGN", Decimal("1600"), Decimal("0.00625"),
                    Decimal(amount), buyer, "Me", "buyer_nick", ORDER_MS, [])


def test_confirmed_credit_is_stored_and_announced():
    bot = make_bot()
    assert deliver(bot, FIXTURE) == 200
    assert any("₦10 received from John Doe" in m for m in bot.tg.sent)
    # The same webhook again is not stored or announced twice.
    deliver(bot, FIXTURE)
    assert sum("received from" in m for m in bot.tg.sent) == 1


def test_amount_comes_from_nomba_not_the_webhook():
    bot = make_bot(FakeNomba(txn_amount="999999"))
    deliver(bot, FIXTURE)
    assert any("₦999999 received" in m for m in bot.tg.sent)


def test_unsuccessful_transaction_is_not_stored():
    bot = make_bot(FakeNomba(status="PAYMENT_FAILED"))
    deliver(bot, FIXTURE)
    assert bot.db.credits_since(0) == []


def test_bad_signature_returns_401():
    bot = make_bot()
    assert bot.on_webhook(json.dumps(FIXTURE).encode(), {"nomba-signature": "x", "nomba-timestamp": "y"}) == 401


def test_sell_order_paid_by_buyer_is_confirmed_once():
    bot = make_bot()
    deliver(bot, FIXTURE)
    bot.process_order(sell_order(STATUS_WAITING_SELLER_RELEASE))
    bot.process_order(sell_order(STATUS_WAITING_SELLER_RELEASE))
    confirmations = [m for m in bot.tg.sent if "payment confirmed" in m]
    assert len(confirmations) == 1
    assert "Release in Bybit or send /release o1" in confirmations[0]


def test_sell_order_paid_by_stranger_needs_review():
    bot = make_bot()
    deliver(bot, FIXTURE)
    bot.process_order(sell_order(STATUS_WAITING_SELLER_RELEASE, buyer="Mary Jane"))
    assert any("third-party" in m for m in bot.tg.sent)
    assert not any("payment confirmed" in m for m in bot.tg.sent)


def test_sell_order_marked_paid_without_money_warns_not_to_release():
    bot = make_bot()
    bot.process_order(sell_order(STATUS_WAITING_SELLER_RELEASE))
    assert any("Do NOT release" in m for m in bot.tg.sent)


def test_one_credit_cannot_pay_two_orders():
    bot = make_bot()
    deliver(bot, FIXTURE)
    bot.process_order(sell_order(STATUS_WAITING_SELLER_RELEASE))
    second = sell_order(STATUS_WAITING_SELLER_RELEASE)
    second.order_id = "o2"
    bot.process_order(second)
    assert sum("payment confirmed" in m for m in bot.tg.sent) == 1
    assert any("SELL o2" in m and "Do NOT release" in m for m in bot.tg.sent)


def test_buy_order_checks_seller_account_name():
    bot = make_bot()
    order = P2POrder("b1", SIDE_BUY, STATUS_WAITING_BUYER_PAY, "USDT", "NGN", Decimal("1580"), Decimal("400"),
                     Decimal("632000"), "Me", "Tunde Adebayo", "seller_nick", ORDER_MS,
                     [PaymentTerm("Tunde Adebayo", "0123456789", "GTBank Guaranty Trust")])
    bot.process_order(order)
    assert any("ADEBAYO TUNDE" in m and "→ OK" in m for m in bot.tg.sent)

    order.order_id = "b2"
    order.payment_terms = [PaymentTerm("Tunde Adebayo", "9999999999", "Access Bank")]
    bot.process_order(order)
    assert any("SOMEONE ELSE" in m and "MISMATCH" in m for m in bot.tg.sent)


def test_find_bank_code():
    banks = FakeNomba().banks()
    assert find_bank_code("GTBank Guaranty Trust", banks) == "058"
    assert find_bank_code("access", banks) == "044"
    assert find_bank_code("Unknown Microfinance", banks) is None


def test_low_balance_alerts_once_and_on_recovery():
    bot = make_bot()
    bot._low_alert("naira", Decimal("100"), Decimal("500000"), "₦")
    bot._low_alert("naira", Decimal("90"), Decimal("500000"), "₦")
    bot._low_alert("naira", Decimal("900000"), Decimal("500000"), "₦")
    assert sum("low" in m for m in bot.tg.sent) == 1
    assert sum("back above" in m for m in bot.tg.sent) == 1


def test_money_moving_calls_refuse_in_monitor_only_mode():
    with pytest.raises(BybitError):
        BybitP2PClient("k", "s", "https://x").release_assets("o1")
    with pytest.raises(BybitError):
        BybitP2PClient("k", "s", "https://x").mark_paid("o1", "14", "p1")
    with pytest.raises(NombaError):
        NombaClient("c", "s", "a", "https://x").transfer_to_bank(Decimal("1"), "0", "n", "058", "r", "x")


def test_bybit_signature():
    import hashlib, hmac
    expected = hmac.new(b"secret", b"1700000000000key5000{}", hashlib.sha256).hexdigest()
    assert sign("secret", "1700000000000", "key", "5000", "{}") == expected


class FakeBybit:
    def __init__(self, pending, details):
        self.pending, self.details = pending, details

    def pending_order_ids(self):
        return self.pending

    def order_detail(self, order_id):
        return self.details[order_id]


def buy_order(order_id, status, amount):
    return P2POrder(order_id, SIDE_BUY, status, "USDT", "NGN", Decimal("1580"), Decimal("1"),
                    Decimal(amount), "Me", "Seller", "nick", ORDER_MS, [])


def test_naira_owed_counts_unpaid_buy_orders_and_clears_when_they_close():
    bot = make_bot()
    bot.bybit = FakeBybit(["b1", "b2"], {"b1": buy_order("b1", STATUS_WAITING_BUYER_PAY, "300000"),
                                         "b2": buy_order("b2", STATUS_WAITING_BUYER_PAY, "200000")})
    bot.poll_orders()
    assert bot.db.naira_owed() == Decimal("500000")
    # b2 is cancelled and drops off the pending list: it must stop counting.
    from p2pbot.bybit_client import STATUS_CANCELLED
    bot.bybit = FakeBybit(["b1"], {"b1": buy_order("b1", STATUS_WAITING_BUYER_PAY, "300000"),
                                   "b2": buy_order("b2", STATUS_CANCELLED, "200000")})
    bot.poll_orders()
    assert bot.db.naira_owed() == Decimal("300000")


def test_bybit_reply_codes_in_both_spellings():
    from p2pbot.bybit_client import unwrap
    # P2P endpoints use ret_code / ret_msg
    assert unwrap("/v5/p2p/x", {"ret_code": 0, "ret_msg": "SUCCESS", "result": {"items": []}}) == {"items": []}
    # other endpoints use retCode / retMsg
    assert unwrap("/v5/asset/x", {"retCode": 0, "retMsg": "OK", "result": {"a": 1}}) == {"a": 1}
    with pytest.raises(BybitError, match="error 10010: Unmatched IP"):
        unwrap("/v5/p2p/x", {"ret_code": 10010, "ret_msg": "Unmatched IP"})
    with pytest.raises(BybitError, match="unexpected reply"):
        unwrap("/v5/p2p/x", {"something": "else"})


def test_same_error_is_reported_once_not_every_loop():
    bot = make_bot()
    for _ in range(5):
        bot._report_error(RuntimeError("Bybit is down"))
    bot._report_error(RuntimeError("Nomba is down"))
    assert sum("Bybit is down" in m for m in bot.tg.sent) == 1
    assert sum("Nomba is down" in m for m in bot.tg.sent) == 1


def test_status_confirms_advertiser_level_and_toggles():
    from p2pbot.config import AdSettings, NewModeSettings
    regular = Bot(settings(), bybit=None, nomba=FakeNomba(), db=Database(":memory:"), telegram=FakeTelegram())
    st = regular.status_text()
    assert "Advertiser level: REGULAR (BUY and SELL ads)" in st
    assert "KYC name check: ON" in st

    new_bot = Bot(
        settings(ads=AdSettings(advertiser_level="new"),
                 new_mode=NewModeSettings(sell_min_price=Decimal("1620"), min_spread=Decimal("20"))),
        bybit=None, nomba=FakeNomba(), db=Database(":memory:"), telegram=FakeTelegram(),
    )
    st_new = new_bot.status_text()
    assert "Advertiser level: NEW (SELL ads only)" in st_new
    assert "Option 1 (restock alerts): ON" in st_new
    assert "Option 4 (taker assist): ON" in st_new
    assert "New sell min: ₦1620 | New min spread: ₦20" in st_new

    assert "OFF" in new_bot.toggle_option1("off")
    assert new_bot.new_restock.option1_enabled() is False
    assert "OFF" in new_bot.toggle_option4("off")
    assert new_bot.new_restock.option4_enabled() is False
    assert "OFF" in new_bot.toggle_kyc("off")
    assert new_bot.autopilot.kyc_enabled() is False
    assert "ON" in new_bot.toggle_kyc("on")
    assert new_bot.autopilot.kyc_enabled() is True


def test_kyc_toggle_allows_stranger_sell_match_when_off():
    bot = make_bot()
    deliver(bot, FIXTURE)
    # Default ON: blocks third-party payment for review.
    bot.process_order(sell_order(STATUS_WAITING_SELLER_RELEASE, buyer="Mary Jane"))
    assert any("third-party" in m for m in bot.tg.sent)

    # Turned OFF: allows match with explicit warning note.
    bot2 = make_bot()
    bot2.toggle_kyc("off")
    deliver(bot2, FIXTURE)
    bot2.process_order(sell_order(STATUS_WAITING_SELLER_RELEASE, buyer="Mary Jane"))
    assert any("KYC name check OFF" in m for m in bot2.tg.sent)


def test_dashboard_inline_buttons_and_callbacks():
    from p2pbot.config import AdSettings, NewModeSettings

    class RecordingTelegram(FakeTelegram):
        def __init__(self):
            super().__init__()
            self.edits = []
            self.answers = []

        def send(self, text, buttons=None):
            self.sent.append((text, buttons))

        def edit_message(self, message_id, text, buttons=None):
            self.edits.append((message_id, text, buttons))

        def answer_callback(self, callback_query_id, text=""):
            self.answers.append((callback_query_id, text))

    tg = RecordingTelegram()
    bot = Bot(
        settings(ads=AdSettings(advertiser_level="new"),
                 new_mode=NewModeSettings(sell_min_price=Decimal("1620"), min_spread=Decimal("20"))),
        bybit=None, nomba=FakeNomba(), db=Database(":memory:"), telegram=tg,
    )
    text, buttons = bot.dashboard()
    assert "P2P Bot Dashboard" in text
    all_callbacks = [b["callback_data"] for row in buttons for b in row]
    assert "dash:refresh" in all_callbacks
    assert "toggle:kyc" in all_callbacks
    assert "toggle:opt1" in all_callbacks
    assert "toggle:opt4" in all_callbacks
    assert "act:findbuys" in all_callbacks

    # Tapping toggles updates state and edits dashboard in place.
    assert "OFF" in bot.handle_callback("toggle:kyc", 42)
    assert bot.autopilot.kyc_enabled() is False
    assert "OFF" in bot.handle_callback("toggle:opt1", 42)
    assert bot.new_restock.option1_enabled() is False
    assert "OFF" in bot.handle_callback("toggle:opt4", 42)
    assert bot.new_restock.option4_enabled() is False
    assert "paused" in bot.handle_callback("toggle:ads", 42).lower()
    assert bot.ads.paused is True
    assert "stopped" in bot.handle_callback("toggle:autopilot", 42).lower()
    assert bot.autopilot.stopped is True
    assert len(tg.edits) == 5

    # REGULAR dashboard shows Refill Naira instead of Option 1/4 buttons.
    reg = Bot(settings(), bybit=None, nomba=FakeNomba(), db=Database(":memory:"), telegram=RecordingTelegram())
    _, reg_buttons = reg.dashboard()
    reg_cbs = [b["callback_data"] for row in reg_buttons for b in row]
    assert "act:refill" in reg_cbs
    assert "toggle:opt1" not in reg_cbs


def test_telegram_handle_commands_ignores_other_chats_and_handles_callbacks():
    from p2pbot.telegram import Telegram

    class FakeResp:
        def __init__(self, data, status_code=200, text=""):
            self._data = data
            self.status_code = status_code
            self.text = text

        def raise_for_status(self):
            pass

        def json(self):
            return self._data

    class FakeSession:
        def __init__(self, updates):
            self.updates = updates
            self.posts = []

        def get(self, url, params=None, timeout=15):
            return FakeResp({"result": self.updates})

        def post(self, url, json=None, timeout=15):
            self.posts.append((url.rsplit("/", 1)[-1], json))
            return FakeResp({"ok": True})

    updates = [
        {"update_id": 1, "message": {"chat": {"id": 999}, "text": "/start"}},
        {"update_id": 2, "callback_query": {"id": "cb_bad", "data": "toggle:kyc", "message": {"message_id": 5, "chat": {"id": 999}}}},
        {"update_id": 3, "message": {"chat": {"id": 123}, "text": "/start"}},
        {"update_id": 4, "callback_query": {"id": "cb_ok", "data": "toggle:kyc", "message": {"message_id": 9, "chat": {"id": 123}}}},
    ]
    sess = FakeSession(updates)
    tg = Telegram("tok", "123", session=sess)
    seen_cb = []
    tg.handle_commands(
        {"/start": lambda _a="": ("Dashboard", [[{"text": "Refresh", "callback_data": "dash:refresh"}]])},
        on_callback=lambda d, mid: (seen_cb.append((d, mid)) or "Done"),
    )
    assert seen_cb == [("toggle:kyc", 9)]
    assert [p[0] for p in sess.posts] == ["sendMessage", "answerCallbackQuery"]
    assert sess.posts[0][1]["reply_markup"]["inline_keyboard"][0][0]["text"] == "Refresh"
    assert sess.posts[1][1] == {"callback_query_id": "cb_ok", "text": "Done"}


def test_edit_and_relist_commands_and_callbacks():
    from p2pbot.config import AdSettings, NewModeSettings

    class RecordingTelegram(FakeTelegram):
        def __init__(self):
            super().__init__()
            self.edits = []

        def send(self, text, buttons=None):
            self.sent.append((text, buttons))

        def edit_message(self, message_id, text, buttons=None):
            self.edits.append((message_id, text, buttons))

    class FakeAdBybit:
        def __init__(self):
            self.updates = []
            self.ad = {"id": "s1", "side": 1, "tokenId": "USDT", "currencyId": "NGN", "status": "20",
                       "priceType": 0, "price": "1600", "minAmount": "10000", "maxAmount": "500000",
                       "paymentTerms": [{"id": "1"}], "lastQuantity": "50", "paymentPeriod": 15}

        def my_user_id(self):
            return "me"

        def my_ads(self):
            return [self.ad]

        def ad_detail(self, item_id):
            return self.ad

        def online_ads(self, token, currency, side):
            return [{"userId": "u1", "price": "1610", "lastQuantity": "500"}]

        def update_ad(self, body):
            self.updates.append(body)

    bybit = FakeAdBybit()
    tg = RecordingTelegram()
    bot = Bot(
        settings(ads=AdSettings(advertiser_level="new", auto_ads=True),
                 new_mode=NewModeSettings(sell_min_price=Decimal("1600"), min_spread=Decimal("15"))),
        bybit=bybit, nomba=FakeNomba(), db=Database(":memory:"), telegram=tg,
    )
    bot.usdt_balance = Decimal("120.50")

    _, buttons = bot.dashboard()
    cbs = [b["callback_data"] for row in buttons for b in row]
    assert "act:editad" in cbs
    assert "act:relist" in cbs

    assert "greater than 0" in bot.edit_ad_cmd("0")
    assert "Usage: /editad" in bot.edit_ad_cmd("abc")
    assert "greater than 0" in bot.relist_ad_cmd("-5")
    assert "Usage: /relist" in bot.relist_ad_cmd("bad")

    msg = bot.edit_ad_cmd("75.25")
    assert "kept hidden" in msg
    assert bybit.updates[-1]["actionType"] == "MODIFY"
    assert bybit.updates[-1]["quantity"] == "75.25"

    msg2 = bot.relist_ad_cmd()
    assert "relisted" in msg2
    assert bybit.updates[-1]["actionType"] == "ACTIVE"
    assert bybit.updates[-1]["quantity"] == "120.5"

    assert "Edited SELL ad" in bot.handle_callback("act:editad", 11)
    assert "relisted" in bot.handle_callback("act:relist", 11).lower()
    assert len(tg.edits) == 2


def test_bybit_client_caches_online_ads_and_retries_rate_limit():
    from p2pbot.bybit_client import unwrap

    with pytest.raises(BybitError, match="bad field"):
        unwrap("/v5/p2p/item/update", {
            "ret_code": 10001,
            "ret_msg": "Request parameter error.",
            "ret_ext_info": {"field": "bad field"},
        })

    class FakeResp:
        def __init__(self, data, headers=None):
            self._data = data
            self.headers = headers or {}

        def raise_for_status(self):
            pass

        def json(self):
            return self._data

    class FakeSession:
        def __init__(self, replies):
            self.replies = list(replies)
            self.calls = 0

        def post(self, url, data=None, headers=None, timeout=15):
            self.calls += 1
            return FakeResp(self.replies.pop(0))

    now = [100.0]
    sleeps = []
    sess = FakeSession([
        {"ret_code": 10006, "ret_msg": "Too many visits."},
        {"ret_code": 0, "ret_msg": "SUCCESS", "result": {"items": [{"id": "a1"}]}},
    ])
    client = BybitP2PClient(
        "k", "s", "https://x", session=sess,
        sleep_fn=lambda d: (sleeps.append(d), now.__setitem__(0, now[0] + d)),
        clock_fn=lambda: now[0],
    )
    items1 = client.online_ads("USDT", "NGN", SIDE_SELL)
    items2 = client.online_ads("USDT", "NGN", SIDE_SELL)
    assert items1 == [{"id": "a1"}]
    assert items2 == [{"id": "a1"}]
    assert sess.calls == 2  # 1st hit 10006, retried once, 2nd online_ads used cache
    assert sleeps == [2.0]


def test_proxy_validation_masking_and_telegram_commands():
    from p2pbot.bybit_client import mask_proxy, validate_proxy_url

    assert validate_proxy_url("http://alice:secret@1.2.3.4:8080") == "http://alice:secret@1.2.3.4:8080"
    assert validate_proxy_url("socks5h://1.2.3.4:1080") == "socks5h://1.2.3.4:1080"
    with pytest.raises(ValueError):
        validate_proxy_url("ftp://1.2.3.4:21")
    with pytest.raises(ValueError):
        validate_proxy_url("http://:8080")
    with pytest.raises(ValueError):
        validate_proxy_url("http://1.2.3.4:99999")

    assert mask_proxy("") == "OFF (direct)"
    assert mask_proxy("http://alice:secret@1.2.3.4:8080") == "http://***@1.2.3.4:8080"
    assert "secret" not in mask_proxy("socks5h://alice:secret@1.2.3.4:1080")

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"ip": "102.88.1.2"}

    class FakeSession:
        def __init__(self):
            self.proxies = {}
            self.trust_env = True
            self.headers = {}

        def get(self, url, timeout=10):
            return FakeResp()

    class RecordingTelegram(FakeTelegram):
        def __init__(self):
            super().__init__()
            self.edits = []

        def send(self, text, buttons=None):
            self.sent.append((text, buttons))

        def edit_message(self, message_id, text, buttons=None):
            self.edits.append((message_id, text, buttons))

    db = Database(":memory:")
    bybit = BybitP2PClient("k", "s", "https://x", session=FakeSession())
    withdrawer = BybitP2PClient("k2", "s2", "https://x", session=FakeSession())
    tg = RecordingTelegram()
    bot = Bot(
        settings(bybit_proxy="http://envuser:envpass@5.6.7.8:8080"),
        bybit=bybit, nomba=FakeNomba(), db=db, telegram=tg, withdrawer=withdrawer,
    )

    # Initial proxy comes from .env and applies to both bybit and withdrawer.
    assert bybit.proxy == "http://envuser:envpass@5.6.7.8:8080"
    assert withdrawer.proxy == "http://envuser:envpass@5.6.7.8:8080"
    assert bybit.http.trust_env is False
    assert "envpass" not in bot.status_text()
    assert "http://***@5.6.7.8:8080" in bot.status_text()

    # Dashboard has Proxy button.
    _, btns = bot.dashboard()
    assert "dash:proxy" in [b["callback_data"] for row in btns for b in row]

    # Invalid proxy is rejected cleanly.
    assert "must start with" in bot.proxy_cmd("ftp://1.2.3.4:21")

    # Setting proxy via Telegram saves it, masks password, and updates both clients.
    reply = bot.proxy_cmd("socks5h://tguser:tgpass@9.9.9.9:1080")
    assert "socks5h://***@9.9.9.9:1080" in reply
    assert "tgpass" not in reply
    assert bybit.http.proxies == {
        "http": "socks5h://tguser:tgpass@9.9.9.9:1080",
        "https": "socks5h://tguser:tgpass@9.9.9.9:1080",
    }
    assert withdrawer.proxy == "socks5h://tguser:tgpass@9.9.9.9:1080"
    assert db.get_flag("bybit:proxy") == "socks5h://tguser:tgpass@9.9.9.9:1080"

    # Test IP command returns outbound IP via the Bybit session.
    assert "102.88.1.2" in bot.proxy_cmd("test")

    # Turning proxy off overrides .env and clears proxies.
    assert "OFF" in bot.proxy_cmd("off")
    assert bybit.http.proxies == {}
    assert bybit.http.trust_env is True
    assert bot.active_proxy() == ("", "Telegram")

    # Restarting Bot with same DB keeps Telegram OFF override.
    restarted = Bot(
        settings(bybit_proxy="http://envuser:envpass@5.6.7.8:8080"),
        bybit=BybitP2PClient("k", "s", "https://x", session=FakeSession()),
        nomba=FakeNomba(), db=db, telegram=tg,
    )
    assert restarted.active_proxy() == ("", "Telegram")
    assert restarted.bybit.proxy == ""

    # Reset clears Telegram override and restores .env proxy.
    assert "http://***@5.6.7.8:8080" in bot.proxy_cmd("reset")
    assert bybit.proxy == "http://envuser:envpass@5.6.7.8:8080"

    # Callback buttons open Proxy panel, run IP test, and delete proxy.
    assert "Proxy settings" in bot.handle_callback("dash:proxy", 7)
    assert "act:proxydelete" in [b["callback_data"] for row in tg.edits[-1][2] for b in row]
    assert "Tested proxy IP" in bot.handle_callback("act:proxytest", 7)
    assert "Proxy deleted" in bot.handle_callback("act:proxydelete", 7)
    assert bybit.proxy == ""
    assert db.get_flag("bybit:proxy") == ""
    assert len(tg.edits) == 3


def test_sell_order_matches_payment_before_buyer_marks_paid():
    bot = make_bot()
    # Order opens (status 10) -> initial waiting alert, no credit yet.
    bot.process_order(sell_order(STATUS_WAITING_BUYER_PAY))
    assert any("Waiting for buyer to pay" in m for m in bot.tg.sent)

    # Money arrives in Nomba before buyer taps Paid on Bybit.
    deliver(bot, FIXTURE)
    bot.process_order(sell_order(STATUS_WAITING_BUYER_PAY))
    assert any("payment already received" in m for m in bot.tg.sent)
    assert bot.db.credit_for_order("o1") is not None

    # A second SELL order of the same amount cannot steal the already-claimed credit.
    second = sell_order(STATUS_WAITING_BUYER_PAY)
    second.order_id = "o2"
    bot.process_order(second)
    assert bot.db.credit_for_order("o2") is None

    # When the buyer finally clicks Paid (status 20), bot immediately uses the claimed credit.
    bot.process_order(sell_order(STATUS_WAITING_SELLER_RELEASE))
    assert any("payment confirmed" in m for m in bot.tg.sent)
    assert not any("Do NOT release" in m for m in bot.tg.sent)


def test_sell_order_cancelled_after_prepaid_credit():
    from p2pbot.bybit_client import STATUS_CANCELLED

    bot = make_bot()
    deliver(bot, FIXTURE)
    bot.process_order(sell_order(STATUS_WAITING_BUYER_PAY))
    assert bot.db.credit_for_order("o1") is not None

    bot.process_order(sell_order(STATUS_CANCELLED))
    assert any("CANCELLED after ₦10 arrived" in m for m in bot.tg.sent)




