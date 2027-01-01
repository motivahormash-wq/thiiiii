from decimal import Decimal

from p2pbot.ads import (AD_STATUS_HIDDEN, AD_STATUS_ONLINE, AdManager, competitor_prices,
                        plan, target_price, target_sell_quantity, update_body)
from p2pbot.bybit_client import SIDE_BUY, SIDE_SELL
from p2pbot.config import AdSettings
from p2pbot.db import Database

D = Decimal
# Limits wide enough that the market prices below fall inside them.
WIDE = AdSettings(sell_min_price=D("1598"), buy_max_price=D("1585"), min_spread=D("13"),
                  price_step=D("1"), target_rank=2, naira_buffer=D("100000"))


def run_plan(cfg=WIDE, sells=("1600", "1602", "1605"), buys=("1580", "1578", "1575"),
             naira="2000000", owed="0", usdt="1000"):
    return plan(cfg, [D(p) for p in sells], [D(p) for p in buys], D(naira), D(owed), D(usdt),
                naira_low=D("500000"), usdt_low=D("300"), buy_min_amount=D("50000"))


def test_competitors_skip_my_ads_and_bait_ads_and_sort_best_first():
    items = [
        {"userId": "me", "price": "1590", "lastQuantity": "1000"},
        {"userId": "a", "price": "1605", "lastQuantity": "500"},
        {"userId": "b", "price": "1600", "lastQuantity": "500"},
        {"userId": "c", "price": "1550", "lastQuantity": "5"},  # bait: too small
    ]
    assert competitor_prices(items, "me", D("50"), SIDE_SELL) == [D("1600"), D("1605")]
    assert competitor_prices(items, "me", D("50"), SIDE_BUY) == [D("1605"), D("1600")]


def test_target_price_beats_the_competitor_at_rank():
    sells = [D("1600"), D("1602"), D("1605")]
    assert target_price(sells, SIDE_SELL, 1, D("1")) == D("1599")
    assert target_price(sells, SIDE_SELL, 2, D("1")) == D("1601")
    assert target_price(sells, SIDE_SELL, 9, D("1")) == D("1604")  # fewer ads than the rank
    assert target_price([D("1580")], SIDE_BUY, 1, D("1")) == D("1581")
    assert target_price([], SIDE_SELL, 1, D("1")) is None


def test_normal_market_targets_rank_two_on_both_sides():
    p = run_plan()
    assert p.sell_price == D("1601")
    assert p.buy_price == D("1579")
    assert p.buy_online and p.notes == []


def test_never_sells_below_floor_or_buys_above_ceiling():
    cfg = AdSettings(sell_min_price=D("1610"), buy_max_price=D("1570"), min_spread=D("15"), target_rank=1)
    p = run_plan(cfg)
    assert p.sell_price == D("1610")
    assert p.buy_price == D("1570")


def test_spread_is_kept_when_market_is_tight():
    cfg = AdSettings(**{**WIDE.__dict__, "min_spread": D("20")})
    p = run_plan(cfg, sells=("1590",), buys=("1585",))
    assert p.sell_price - p.buy_price == D("20")
    assert any("tighter" in n for n in p.notes)


def test_buy_ad_only_offers_naira_we_have():
    p = run_plan(naira="1000000", owed="300000")
    assert p.buy_max_amount == D("600000")  # 1,000,000 - 300,000 owed - 100,000 buffer


def test_buy_ad_respects_max_order_cap():
    cfg = AdSettings(**{**WIDE.__dict__, "buy_max_order": D("250000")})
    assert run_plan(cfg).buy_max_amount == D("250000")


def test_low_naira_pauses_buy_and_pushes_sell_to_top():
    p = run_plan(naira="550000", owed="100000")  # 450k free < 500k alert level
    assert not p.buy_online
    assert p.sell_price == D("1599")  # rank 1
    assert any("Naira low" in n for n in p.notes)


def test_low_usdt_pushes_buy_to_top():
    p = run_plan(usdt="100")
    assert p.buy_price == D("1581")
    assert any("USDT low" in n for n in p.notes)


def test_update_body_keeps_ad_settings_and_changes_price():
    detail = {"id": 7, "priceType": 0, "premium": "", "price": "1600", "minAmount": "50000",
              "maxAmount": "2000000", "remark": "Fast release", "tradingPreferenceSet": {"isKyc": 1},
              "paymentTerms": [{"id": "6558"}, {"id": 99}], "lastQuantity": "800", "paymentPeriod": 15}
    body = update_body(detail, D("1601"), None)
    assert body["price"] == "1601"
    assert body["maxAmount"] == "2000000"
    assert body["paymentIds"] == ["6558", "99"]
    assert body["actionType"] == "MODIFY"
    assert body["remark"] == "Fast release"


# --- AdManager against a fake Bybit ---

class FakeBybit:
    def __init__(self):
        self.updates, self.offline = [], []
        self.ads = {
            "s1": {"id": "s1", "side": 1, "tokenId": "USDT", "currencyId": "NGN", "priceType": 0, "price": "1610",
                   "minAmount": "10000", "maxAmount": "1000000", "paymentTerms": [{"id": "1"}],
                   "lastQuantity": "500", "paymentPeriod": 15},
            "b1": {"id": "b1", "side": 0, "tokenId": "USDT", "currencyId": "NGN", "priceType": 0, "price": "1570",
                   "minAmount": "50000", "maxAmount": "1000000", "paymentTerms": [{"id": "1"}],
                   "lastQuantity": "500", "paymentPeriod": 15},
        }

    def my_user_id(self):
        return "me"

    def my_ads(self):
        return list(self.ads.values())

    def ad_detail(self, item_id):
        return self.ads[item_id]

    def online_ads(self, token, currency, side):
        prices = ["1600", "1602", "1605"] if side == SIDE_SELL else ["1580", "1578", "1575"]
        return [{"userId": f"u{i}", "price": p, "lastQuantity": "500"} for i, p in enumerate(prices)]

    def update_ad(self, body):
        self.updates.append(body)

    def take_ad_offline(self, item_id):
        self.offline.append(item_id)


class FakeTelegram:
    def __init__(self):
        self.sent = []

    def send(self, text):
        self.sent.append(text)


def manager(auto=True):
    cfg = AdSettings(**{**WIDE.__dict__, "auto_ads": auto, "reprice_seconds": 0})
    return AdManager(cfg, FakeBybit(), Database(":memory:"), FakeTelegram(), D("500000"), D("300"))


def test_auto_mode_reprices_both_ads():
    m = manager()
    m.tick(D("2000000"), D("1000"))
    by_id = {u["id"]: u for u in m.bybit.updates}
    assert by_id["s1"]["price"] == "1601"
    assert by_id["s1"]["quantity"] == "1000"
    assert by_id["b1"]["price"] == "1579"
    assert by_id["b1"]["maxAmount"] == "1900000"
    assert "Ads updated" in m.tg.sent[-1]


def test_suggest_mode_changes_nothing():
    m = manager(auto=False)
    m.tick(D("2000000"), D("1000"))
    assert m.bybit.updates == [] and m.bybit.offline == []
    assert "Suggested" in m.tg.sent[-1]


def test_low_naira_takes_buy_ad_offline_then_relists():
    m = manager()
    m.tick(D("400000"), D("1000"))
    assert m.bybit.offline == ["b1"]
    m.tick(D("400000"), D("1000"))
    assert m.bybit.offline == ["b1"]  # not taken offline twice
    m.tick(D("3000000"), D("1000"))
    relist = [u for u in m.bybit.updates if u["id"] == "b1"][-1]
    assert relist["actionType"] == "ACTIVE"


def test_pricing_stays_off_until_limits_are_set():
    m = AdManager(AdSettings(reprice_seconds=0), FakeBybit(), Database(":memory:"), FakeTelegram(),
                  D("500000"), D("300"))
    m.tick(D("2000000"), D("1000"))
    assert m.bybit.updates == []
    assert "SELL_MIN_PRICE" in m.tg.sent[-1]


def test_pause_stops_changes():
    m = manager()
    m.paused = True
    m.tick(D("2000000"), D("1000"))
    assert m.bybit.updates == []


def test_floating_price_ad_is_left_alone():
    m = manager()
    m.bybit.ads["s1"]["priceType"] = 1
    m.tick(D("2000000"), D("1000"))
    assert all(u["id"] != "s1" for u in m.bybit.updates)
    assert any("floating" in t for t in m.tg.sent)


def test_numbers_are_sent_without_trailing_zeros_or_exponents():
    from p2pbot.ads import _num
    assert _num(D("1601.00")) == "1601"
    assert _num(D("1600")) == "1600"
    assert _num(D("1600.50")) == "1600.5"


class TrackingFakeBybit(FakeBybit):
    def __init__(self, include_buy=True):
        super().__init__()
        if not include_buy:
            del self.ads["b1"]
        self.online_sides, self.detail_ids = [], []

    def online_ads(self, token, currency, side):
        self.online_sides.append(side)
        return super().online_ads(token, currency, side)

    def ad_detail(self, item_id):
        self.detail_ids.append(item_id)
        return super().ad_detail(item_id)


def test_new_mode_plan_ignores_buy_side_and_applies_option4_spread_guard():
    from p2pbot.config import NewModeSettings
    cfg = AdSettings(advertiser_level="new", price_step=D("1"), target_rank=2)
    nc = NewModeSettings(sell_min_price=D("1598"), min_spread=D("20"), taker_assist=True)
    # Cheapest other merchant SELL ad is 1600, so Option 4 spread floor = 1600 + 20 = 1620.
    p = plan(cfg, [D("1600"), D("1602"), D("1605")], [D("1599")],
             D("2000000"), D("0"), D("1000"), D("500000"), D("300"), D("50000"),
             new_cfg=nc, use_option4_spread=True)
    assert p.sell_price == D("1620")
    assert p.sell_online is True
    assert p.buy_price is None
    assert p.buy_max_amount is None
    assert p.buy_online is False
    assert any("Option 4 spread guard" in n for n in p.notes)

    # With Option 4 spread guard off, competitive rank 2 target (1601) is used.
    p_no_guard = plan(cfg, [D("1600"), D("1602"), D("1605")], [],
                      D("2000000"), D("0"), D("1000"), D("500000"), D("300"), D("50000"),
                      new_cfg=nc, use_option4_spread=False)
    assert p_no_guard.sell_price == D("1601")

    # Low naira pushes SELL to #1 (still floored by NEW_SELL_MIN_PRICE) without mentioning a BUY ad.
    low_naira = plan(cfg, [D("1600"), D("1602"), D("1605")], [],
                     D("400000"), D("0"), D("1000"), D("500000"), D("300"), D("50000"),
                     new_cfg=nc, use_option4_spread=False)
    assert low_naira.sell_price == D("1599")
    assert any("SELL ad pushed to #1" in n for n in low_naira.notes)
    assert all("BUY ad paused" not in n for n in low_naira.notes)

    # Low USDT points to Option 1/4 instead of pushing a BUY ad.
    low_usdt = plan(cfg, [D("1600"), D("1602")], [],
                    D("2000000"), D("0"), D("100"), D("500000"), D("300"), D("50000"),
                    new_cfg=nc, use_option4_spread=False)
    assert any("Option 1/4" in n for n in low_usdt.notes)
    assert all("BUY ad pushed" not in n for n in low_usdt.notes)


def test_new_mode_enabled_requires_only_new_sell_min_price():
    from p2pbot.config import NewModeSettings
    cfg = AdSettings(advertiser_level="new", reprice_seconds=0)
    nc_missing = NewModeSettings(sell_min_price=D("0"))
    m = AdManager(cfg, TrackingFakeBybit(include_buy=False), Database(":memory:"), FakeTelegram(),
                  D("500000"), D("300"), new_cfg=nc_missing)
    m.tick(D("2000000"), D("1000"))
    assert m.bybit.updates == []
    assert "NEW_SELL_MIN_PRICE" in m.tg.sent[-1]

    cfg_ok = AdSettings(advertiser_level="new", auto_ads=True, reprice_seconds=0)
    nc_ok = NewModeSettings(sell_min_price=D("1598"), min_spread=D("15"), taker_assist=False)
    m_ok = AdManager(cfg_ok, TrackingFakeBybit(include_buy=True), Database(":memory:"), FakeTelegram(),
                     D("500000"), D("300"), new_cfg=nc_ok, option4_enabled=lambda: False)
    assert m_ok.enabled() == (True, "")
    m_ok.tick(D("400000"), D("1000"))
    assert m_ok.bybit.online_sides == [SIDE_SELL]
    assert m_ok.bybit.detail_ids == ["s1"]
    assert m_ok.bybit.offline == []
    assert [u["id"] for u in m_ok.bybit.updates] == ["s1"]
    assert m_ok.bybit.updates[0]["price"] == "1599"
    assert "NEW advertiser" in m_ok.describe()


def test_new_mode_reports_missing_sell_ad():
    from p2pbot.config import NewModeSettings
    cfg = AdSettings(advertiser_level="new", auto_ads=True, reprice_seconds=0)
    nc = NewModeSettings(sell_min_price=D("1598"), taker_assist=False)
    bybit = TrackingFakeBybit(include_buy=False)
    del bybit.ads["s1"]
    m = AdManager(cfg, bybit, Database(":memory:"), FakeTelegram(), D("500000"), D("300"), new_cfg=nc)
    m.tick(D("2000000"), D("1000"))
    assert any("No SELL ad found" in t for t in m.tg.sent)


def test_update_body_sets_quantity_and_target_sell_quantity_caps_balance():
    detail = {"id": 7, "priceType": 0, "premium": "", "price": "1600", "minAmount": "50000",
              "maxAmount": "2000000", "remark": "", "tradingPreferenceSet": {},
              "paymentTerms": [{"id": "1"}], "lastQuantity": "800", "paymentPeriod": 15}
    body = update_body(detail, D("1605"), None, action="ACTIVE", quantity=D("250.50"))
    assert body["price"] == "1605"
    assert body["quantity"] == "250.5"
    assert body["actionType"] == "ACTIVE"

    assert target_sell_quantity(D("0"), D("100")) is None
    assert target_sell_quantity(D("42.789"), D("0")) == D("42.78")
    assert target_sell_quantity(D("150"), D("100")) == D("100.00")
    assert target_sell_quantity(D("60.5"), D("100")) == D("60.50")


def test_my_ads_prefers_online_then_hidden_and_skips_completed():
    from p2pbot.config import NewModeSettings
    bybit = FakeBybit()
    bybit.ads = {
        "done": {"id": "done", "side": 1, "tokenId": "USDT", "currencyId": "NGN", "status": "30",
                 "priceType": 0, "price": "1600", "minAmount": "10000", "maxAmount": "100000",
                 "paymentTerms": [{"id": "1"}], "lastQuantity": "100", "paymentPeriod": 15},
        "hidden": {"id": "hidden", "side": 1, "tokenId": "USDT", "currencyId": "NGN", "status": AD_STATUS_HIDDEN,
                   "priceType": 0, "price": "1610", "minAmount": "10000", "maxAmount": "100000",
                   "paymentTerms": [{"id": "1"}], "lastQuantity": "100", "paymentPeriod": 15},
    }
    cfg = AdSettings(advertiser_level="new", auto_ads=True, reprice_seconds=0)
    m = AdManager(cfg, bybit, Database(":memory:"), FakeTelegram(), D("500000"), D("300"),
                  new_cfg=NewModeSettings(sell_min_price=D("1598"), taker_assist=False))
    assert m._my_ads()[SIDE_SELL]["id"] == "hidden"

    bybit.ads["online"] = {**bybit.ads["hidden"], "id": "online", "status": AD_STATUS_ONLINE}
    assert m._my_ads()[SIDE_SELL]["id"] == "online"

    del bybit.ads["hidden"]
    del bybit.ads["online"]
    assert SIDE_SELL not in m._my_ads()


def test_hidden_sell_ad_updated_while_hidden_and_relisted_when_requested():
    from p2pbot.config import NewModeSettings
    bybit = FakeBybit()
    del bybit.ads["b1"]
    bybit.ads["s1"]["status"] = AD_STATUS_HIDDEN
    bybit.ads["s1"]["lastQuantity"] = "100"

    # Default auto_relist_hidden=False: edits price & USDT quantity, keeps ad hidden (MODIFY).
    cfg = AdSettings(advertiser_level="new", auto_ads=True, reprice_seconds=0, sell_ad_usdt=D("250"))
    nc = NewModeSettings(sell_min_price=D("1598"), taker_assist=False)
    m = AdManager(cfg, bybit, Database(":memory:"), FakeTelegram(), D("500000"), D("300"),
                  new_cfg=nc, option4_enabled=lambda: False)
    m.tick(D("2000000"), D("500"))
    assert len(bybit.updates) == 1
    u = bybit.updates[-1]
    assert u["actionType"] == "MODIFY"
    assert u["price"] == "1601"
    assert u["quantity"] == "250"
    assert any("kept hidden" in t or "updating while hidden" in t for t in m.tg.sent)

    # auto_relist_hidden=True: updates and brings back online (ACTIVE).
    cfg_relist = AdSettings(advertiser_level="new", auto_ads=True, reprice_seconds=0,
                            sell_ad_usdt=D("250"), auto_relist_hidden=True)
    m2 = AdManager(cfg_relist, bybit, Database(":memory:"), FakeTelegram(), D("500000"), D("300"),
                   new_cfg=nc, option4_enabled=lambda: False)
    m2.tick(D("2000000"), D("500"))
    assert bybit.updates[-1]["actionType"] == "ACTIVE"
    assert bybit.updates[-1]["quantity"] == "250"

    # Manual edit_sell_ad with override keeps hidden when relist=False, relists when relist=True.
    msg_edit = m.edit_sell_ad(D("500"), usdt_override=D("125.75"), relist=False)
    assert bybit.updates[-1]["actionType"] == "MODIFY"
    assert bybit.updates[-1]["quantity"] == "125.75"
    assert "kept hidden" in msg_edit

    msg_relist = m.edit_sell_ad(D("500"), usdt_override=D("80"), relist=True)
    assert bybit.updates[-1]["actionType"] == "ACTIVE"
    assert bybit.updates[-1]["quantity"] == "80"
    assert "relisted" in msg_relist
    assert "SELL USDT qty: 250 USDT max" in m.describe()


def test_update_body_sanitizes_nones_payments_and_trading_prefs():
    detail = {
        "id": 9,
        "priceType": None,
        "premium": None,
        "price": "1600",
        "minAmount": "10000",
        "maxAmount": "500000",
        "remark": None,
        "paymentPeriod": None,
        "paymentTerms": [],
        "payments": ["6558", "6558", "7001"],
        "lastQuantity": "100",
        "tradingPreferenceSet": {
            "isKyc": True, "isEmail": False, "registerTimeThreshold": 15,
            "hasSingleUserOrderLimit": 0, "singleUserOrderLimit": 0,
            "nationalLimit": None, "readOnlyExtra": "drop",
        },
    }
    body = update_body(detail, D("1605"), None)
    assert body["priceType"] == "0"
    assert body["premium"] == ""
    assert body["remark"] == ""
    assert body["paymentPeriod"] == "15"
    assert body["paymentIds"] == ["6558", "7001"]
    assert body["tradingPreferenceSet"] == {
        "isKyc": "1",
        "isEmail": "0",
        "registerTimeThreshold": "15",
        "hasSingleUserOrderLimit": "0",
        "singleUserOrderLimit": "0",
    }


def test_sell_ad_clamps_max_amount_and_warns_when_below_min_amount():
    from p2pbot.config import NewModeSettings
    bybit = FakeBybit()
    del bybit.ads["b1"]
    bybit.ads["s1"]["minAmount"] = "10000"
    bybit.ads["s1"]["maxAmount"] = "1000000"
    bybit.ads["s1"]["lastQuantity"] = "50"
    cfg = AdSettings(advertiser_level="new", auto_ads=True, reprice_seconds=0)
    nc = NewModeSettings(sell_min_price=D("1598"), taker_assist=False)
    m = AdManager(cfg, bybit, Database(":memory:"), FakeTelegram(), D("500000"), D("300"),
                  new_cfg=nc, option4_enabled=lambda: False)
    msg = m.edit_sell_ad(D("22.1563"))
    assert "max ₦35462" in msg
    assert bybit.updates[-1]["quantity"] == "22.15"
    assert bybit.updates[-1]["maxAmount"] == "35462"

    # When total USDT value is below minAmount, refuse to send an invalid update and warn clearly.
    bybit.ads["s1"]["minAmount"] = "50000"
    updates_before = len(bybit.updates)
    msg_low = m.edit_sell_ad(D("22.1563"))
    assert "below your ad's minAmount" in msg_low
    assert len(bybit.updates) == updates_before


