from decimal import Decimal
from pathlib import Path

import pytest

from p2pbot.config import load_settings

REQUIRED = ["BYBIT_API_KEY", "BYBIT_API_SECRET", "NOMBA_CLIENT_ID", "NOMBA_CLIENT_SECRET",
            "NOMBA_ACCOUNT_ID", "NOMBA_WEBHOOK_SECRET", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]


def test_env_example_loads_with_safe_defaults(monkeypatch, tmp_path):
    # Load .env.example exactly as a new user would copy it, with blanks left blank.
    for line in Path(".env.example").read_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            name, value = line.split("=", 1)
            monkeypatch.setenv(name, value)
    for name in REQUIRED:
        monkeypatch.setenv(name, "x")
    monkeypatch.chdir(tmp_path)  # no real .env here
    s = load_settings()
    assert s.monitor_only is True
    assert s.bybit_proxy == ""
    assert s.payment_amount_tolerance == Decimal("0.99")
    assert not (s.auto.auto_release or s.auto.auto_pay or s.refill.auto_refill or s.ads.auto_ads)
    assert s.auto.kyc_name_check is True
    assert s.ads.advertiser_level == "regular"
    assert s.ads.is_new is False
    assert s.ads.sell_min_price == Decimal("0")
    assert s.ads.sell_ad_usdt == Decimal("0")
    assert s.ads.auto_relist_hidden is False
    assert s.new_mode.sell_min_price == Decimal("0")
    assert s.new_mode.min_spread == Decimal("15")
    assert s.new_mode.restock_alerts is True
    assert s.new_mode.taker_assist is True
    assert s.refill.min_rate == Decimal("0")
    assert s.nomba_base_url == "https://sandbox.nomba.com"


def test_new_advertiser_level_loads_separate_settings(monkeypatch, tmp_path):
    for name in REQUIRED:
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("ADVERTISER_LEVEL", "new")
    monkeypatch.setenv("NEW_SELL_MIN_PRICE", "1620")
    monkeypatch.setenv("NEW_MIN_SPREAD", "20")
    monkeypatch.setenv("NEW_RESTOCK_ALERTS", "false")
    monkeypatch.setenv("NEW_TAKER_ASSIST", "true")
    monkeypatch.setenv("KYC_NAME_CHECK", "false")
    monkeypatch.setenv("SELL_AD_USDT", "250")
    monkeypatch.setenv("AUTO_RELIST_HIDDEN", "true")
    monkeypatch.setenv("BYBIT_PROXY", "socks5h://user:pass@1.2.3.4:1080")
    monkeypatch.setenv("PAYMENT_AMOUNT_TOLERANCE", "2")
    monkeypatch.chdir(tmp_path)
    s = load_settings()
    assert s.ads.is_new is True
    assert s.bybit_proxy == "socks5h://user:pass@1.2.3.4:1080"
    assert s.payment_amount_tolerance == Decimal("2")
    assert s.ads.sell_ad_usdt == Decimal("250")
    assert s.ads.auto_relist_hidden is True
    assert s.new_mode.sell_min_price == Decimal("1620")
    assert s.new_mode.min_spread == Decimal("20")
    assert s.new_mode.restock_alerts is False
    assert s.new_mode.taker_assist is True
    assert s.auto.kyc_name_check is False


def test_invalid_advertiser_level_raises(monkeypatch, tmp_path):
    for name in REQUIRED:
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("ADVERTISER_LEVEL", "vip")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(RuntimeError, match="ADVERTISER_LEVEL"):
        load_settings()
