from decimal import Decimal

from p2pbot.bybit_client import SIDE_SELL, STATUS_FINISHED, P2POrder
from p2pbot.config import AdSettings, NewModeSettings
from p2pbot.db import Database
from p2pbot.new_restock import NewModeRestocker, find_taker_opportunities
from p2pbot.bot import Bot
from tests.test_bot import FakeNomba, FakeTelegram, settings

D = Decimal


class FakeBybit:
    def __init__(self, sell_ads):
        self.sell_ads = sell_ads
        self.calls = 0
        self.naira = D("2000000")
        self.usdt = D("100")

    def my_user_id(self):
        return "me"

    def my_ads(self):
        return []

    def online_ads(self, token, currency, side):
        self.calls += 1
        assert side == SIDE_SELL
        return self.sell_ads

    def usdt_funding_balance(self):
        return self.usdt


SAMPLE_SELL_ADS = [
    {"userId": "me", "nickName": "Me", "price": "1590", "lastQuantity": "500", "minAmount": "10000", "maxAmount": "500000"},
    {"userId": "bait", "nickName": "Tiny", "price": "1580", "lastQuantity": "5", "minAmount": "10000", "maxAmount": "50000"},
    {"userId": "u1", "nickName": "CheapFast", "price": "1600", "lastQuantity": "300", "minAmount": "50000", "maxAmount": "600000"},
    {"userId": "u2", "nickName": "GoodDesk", "price": "1604", "lastQuantity": "250", "minAmount": "50000", "maxAmount": "500000"},
    {"userId": "u3", "nickName": "TooHigh", "price": "1615", "lastQuantity": "400", "minAmount": "50000", "maxAmount": "500000"},
]


def test_find_taker_opportunities_filters_and_sorts():
    opps = find_taker_opportunities(
        SAMPLE_SELL_ADS, "me", min_usdt=D("50"),
        reference_sell_price=D("1620"), min_spread=D("15"), free_naira=D("500000"),
    )
    assert [o.merchant for o in opps] == ["CheapFast", "GoodDesk"]
    assert opps[0].spread_profit == D("20.00")
    assert opps[1].spread_profit == D("16.00")

    # If free naira is below minAmount, skip the ad.
    assert find_taker_opportunities(
        SAMPLE_SELL_ADS, "me", min_usdt=D("50"),
        reference_sell_price=D("1620"), min_spread=D("15"), free_naira=D("10000"),
    ) == []


def test_option1_and_option4_alerts_use_avg_sell_price_and_toggles():
    db = Database(":memory:")
    # Seed a completed SELL trade at ₦1620/USDT.
    db.upsert_order("s1", SIDE_SELL, STATUS_FINISHED, D("162000"), D("100"), D("1620"), "Buyer", 1000)
    assert db.recent_avg_sell_price() == D("1620.00")

    tg = FakeTelegram()
    bybit = FakeBybit(SAMPLE_SELL_ADS)
    cfg = NewModeSettings(sell_min_price=D("1610"), min_spread=D("15"),
                          restock_alerts=True, taker_assist=True, check_seconds=60)
    restocker = NewModeRestocker(cfg, True, D("50"), bybit, db, tg, usdt_low_threshold=D("300"))
    restocker.tick(D("1000000"), D("100"), now=True)

    assert any("Option 4" in m and "CheapFast" in m and "₦1600" in m for m in tg.sent)
    assert any("Option 1" in m and "Max buy-back price for ₦15 spread: ₦1605.00" in m for m in tg.sent)

    # Turning both off stops alerts and API calls.
    restocker.set_option1(False)
    restocker.set_option4(False)
    before_calls = bybit.calls
    before_sent = len(tg.sent)
    restocker.tick(D("1000000"), D("100"), now=True)
    assert bybit.calls == before_calls
    assert len(tg.sent) == before_sent


def test_after_trade_triggers_option4_check_immediately():
    db = Database(":memory:")
    tg = FakeTelegram()
    bybit = FakeBybit(SAMPLE_SELL_ADS)
    nomba = FakeNomba()
    nomba.balance = lambda: D("1000000")

    s = settings(
        ads=AdSettings(advertiser_level="new", reprice_seconds=9999),
        new_mode=NewModeSettings(sell_min_price=D("1620"), min_spread=D("15"),
                                 restock_alerts=True, taker_assist=True, check_seconds=9999),
    )
    bot = Bot(s, bybit=bybit, nomba=nomba, db=db, telegram=tg)
    # Complete a SELL order -> should set balance changed and after_trade immediately runs Option 4.
    order = P2POrder("s1", SIDE_SELL, STATUS_FINISHED, "USDT", "NGN", D("1620"), D("100"),
                     D("162000"), "Buyer", "Me", "nick", 1000, [])
    bot.process_order(order)
    bot.after_trade()
    assert bybit.calls >= 1
    assert any("Option 4" in m and "CheapFast" in m for m in tg.sent)


def test_kyc_toggle_controls_buy_payout_block():
    from p2pbot.autopilot import Autopilot
    from p2pbot.bybit_client import SIDE_BUY, STATUS_WAITING_BUYER_PAY, PaymentTerm
    from p2pbot.config import AutoSettings

    class NombaMismatch(FakeNomba):
        def lookup_account_name(self, account_number, bank_code):
            return "DIFFERENT PERSON"

        def balance(self):
            return D("1000000")

        def transfer_to_bank(self, *args, **kwargs):
            return {"status": "SUCCESS"}

    order = P2POrder("b1", SIDE_BUY, STATUS_WAITING_BUYER_PAY, "USDT", "NGN", D("1600"), D("10"),
                     D("16000"), "Me", "Tunde Adebayo", "seller", 1000,
                     [PaymentTerm("Tunde Adebayo", "0123456789", "Guaranty Trust Bank", id="1", payment_type="14")])

    # KYC check ON (default): blocks auto payment on mismatch.
    ap_on = Autopilot(AutoSettings(auto_pay=True, kyc_name_check=True), False, None, NombaMismatch(), Database(":memory:"))
    key, msg = ap_on.handle_buy(order)
    assert "doesn't match" in msg

    # KYC check OFF: proceeds despite mismatch (and warns).
    class FakeBybitMarkPaid:
        def mark_paid(self, *args, **kwargs):
            pass

    ap_off = Autopilot(AutoSettings(auto_pay=True, kyc_name_check=False), False, FakeBybitMarkPaid(), NombaMismatch(), Database(":memory:"))
    key2, msg2 = ap_off.handle_buy(order)
    assert key2 == "paid_marked"


def test_option4_ignores_circular_spread_guard_target():
    from p2pbot.bybit_client import STATUS_WAITING_SELLER_RELEASE

    db = Database(":memory:")
    # Active SELL order at ₦1471.00 (not yet status 50), like right after auto-release.
    db.upsert_order("s1", SIDE_SELL, STATUS_WAITING_SELLER_RELEASE, D("25000"), D("16.9952"), D("1471"), "Buyer", 1000)
    ads = [
        {"userId": "u1", "nickName": "MENTIS_EXCHANGE", "price": "1471.89", "lastQuantity": "67.86",
         "minAmount": "4500", "maxAmount": "7000"},
    ]
    tg = FakeTelegram()
    bybit = FakeBybit(ads)
    cfg = NewModeSettings(sell_min_price=D("1470"), min_spread=D("15"),
                          restock_alerts=True, taker_assist=True, check_seconds=60)
    restocker = NewModeRestocker(cfg, True, D("5"), bybit, db, tg, usdt_low_threshold=D("300"))
    # Passing circular spread-guard target ₦1486.89 must NOT make ₦1471.89 look profitable.
    report = restocker.tick(D("60700"), D("0"), fallback_sell_price=D("1486.89"), force=True)
    assert "No merchant SELL ads at or below ₦1456.00" in report
    assert "recent SELL order" in report
    assert "MENTIS_EXCHANGE" not in report
    assert "1486.89" not in report

    # With no completed or active SELL orders, NEW_SELL_MIN_PRICE beats fallback_sell_price.
    db_empty = Database(":memory:")
    restocker2 = NewModeRestocker(cfg, True, D("5"), bybit, db_empty, FakeTelegram(), usdt_low_threshold=D("300"))
    report2 = restocker2.tick(D("60700"), D("0"), fallback_sell_price=D("1486.89"), force=True)
    assert "NEW_SELL_MIN_PRICE" in report2
    assert "1486.89" not in report2

