"""Bybit P2P Open API client.

Requests are signed with Bybit's v5 HMAC scheme:
    sign = HMAC_SHA256(secret, timestamp + api_key + recv_window + body)
P2P endpoints take JSON POST bodies.

Only advertisers (General Advertiser or above) can call these endpoints.
"""

import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse

import requests

RECV_WINDOW = "5000"

# Order status codes from the Bybit P2P docs.
STATUS_WAITING_BUYER_PAY = 10
STATUS_WAITING_SELLER_RELEASE = 20
STATUS_APPEALING = 30
STATUS_CANCELLED = 40
STATUS_FINISHED = 50

# Order side, from our point of view as the advertiser.
SIDE_BUY = 0
SIDE_SELL = 1


class BybitError(RuntimeError):
    pass


ALLOWED_PROXY_SCHEMES = {"http", "https", "socks5", "socks5h"}


def validate_proxy_url(raw: str) -> str:
    """Validate and normalize a proxy URL. Raises ValueError if invalid."""
    url = raw.strip()
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ALLOWED_PROXY_SCHEMES:
        raise ValueError("Proxy must start with http://, https://, socks5://, or socks5h://")
    if not parsed.hostname:
        raise ValueError("Proxy URL is missing a host (example: http://user:pass@host:port)")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Proxy port must be a number between 1 and 65535") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("Proxy port must be a number between 1 and 65535")
    return url


def mask_proxy(raw: str) -> str:
    """Return a display-safe proxy string with any username/password hidden."""
    if not raw:
        return "OFF (direct)"
    try:
        parsed = urlparse(raw)
        if not parsed.hostname:
            return "(configured)"
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        port = f":{parsed.port}" if parsed.port else ""
        auth = "***@" if parsed.username or parsed.password else ""
        return f"{parsed.scheme}://{auth}{host}{port}"
    except Exception:
        return "(configured)"


@dataclass
class PaymentTerm:
    real_name: str
    account_no: str
    bank_name: str
    id: str = ""            # needed to mark an order paid
    payment_type: str = ""


@dataclass
class P2POrder:
    order_id: str
    side: int
    status: int
    token: str
    currency: str
    price: Decimal
    quantity: Decimal
    amount: Decimal
    buyer_real_name: str
    seller_real_name: str
    counterparty_nickname: str
    created_ms: int
    payment_terms: list[PaymentTerm]

    @property
    def counterparty_real_name(self) -> str:
        return self.buyer_real_name if self.side == SIDE_SELL else self.seller_real_name


def unwrap(path: str, data: dict[str, Any]) -> dict[str, Any]:
    """Bybit's P2P endpoints answer with ret_code/ret_msg, the others with
    retCode/retMsg (Bybit's own SDK accepts both). 0 means success."""
    code = data.get("retCode", data.get("ret_code"))
    message = data.get("retMsg", data.get("ret_msg"))
    if code is None:
        raise BybitError(f"{path}: unexpected reply {str(data)[:300]}")
    if str(code) != "0":
        ext = data.get("retExtInfo") or data.get("ret_ext_info") or {}
        extra = f" ({ext})" if ext else ""
        raise BybitError(f"{path}: error {code}: {message}{extra}")
    return data.get("result") or {}


def sign(secret: str, timestamp: str, api_key: str, recv_window: str, payload: str) -> str:
    message = f"{timestamp}{api_key}{recv_window}{payload}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def parse_order(raw: dict[str, Any]) -> P2POrder:
    terms = []
    for term in raw.get("paymentTermList") or []:
        terms.append(
            PaymentTerm(
                real_name=term.get("realName", ""),
                account_no=term.get("accountNo", ""),
                bank_name=term.get("bankName", ""),
                id=str(term.get("id", "")),
                payment_type=str(term.get("paymentType", "")),
            )
        )
    return P2POrder(
        order_id=str(raw["id"]),
        side=int(raw.get("side", -1)),
        status=int(raw.get("status", -1)),
        token=raw.get("tokenId", ""),
        currency=raw.get("currencyId", ""),
        price=Decimal(str(raw.get("price", "0"))),
        quantity=Decimal(str(raw.get("quantity", "0"))),
        amount=Decimal(str(raw.get("amount", "0"))),
        buyer_real_name=raw.get("buyerRealName", ""),
        seller_real_name=raw.get("sellerRealName", ""),
        counterparty_nickname=raw.get("targetNickName", ""),
        created_ms=int(raw.get("createDate", 0) or 0),
        payment_terms=terms,
    )


class BybitP2PClient:
    # Bybit P2P endpoints have strict per-second rate limits; space these calls out.
    _MIN_INTERVAL = {
        "/v5/p2p/item/online": 1.5,
        "/v5/p2p/item/update": 2.0,
    }
    _ONLINE_CACHE_TTL = 15.0

    def __init__(self, api_key: str, api_secret: str, base_url: str, monitor_only: bool = True,
                 session: requests.Session | None = None,
                 sleep_fn=time.sleep, clock_fn=time.monotonic,
                 proxy: str = ""):
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = base_url.rstrip("/")
        self.monitor_only = monitor_only
        self.http = session or requests.Session()
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._last_call: dict[str, float] = {}
        self._online_cache: dict[tuple[str, str, int], tuple[float, list[dict[str, Any]]]] = {}
        self.proxy = ""
        if proxy:
            self.set_proxy(proxy)

    def set_proxy(self, raw: str) -> str:
        """Apply or clear the proxy used for all Bybit HTTP requests."""
        url = validate_proxy_url(raw)
        self.proxy = url
        self._online_cache.clear()
        if url:
            self.http.proxies = {"http": url, "https": url}
            self.http.trust_env = False
        else:
            self.http.proxies = {}
            self.http.trust_env = True
        return url

    def check_exit_ip(self) -> str:
        """Return the outbound IP seen through the current Bybit session."""
        resp = self.http.get("https://api.ipify.org?format=json", timeout=10)
        resp.raise_for_status()
        data = resp.json()
        ip = str(data.get("ip", "")).strip()
        if not ip:
            raise BybitError("IP check returned an empty response")
        return ip

    def _throttle(self, path: str) -> None:
        min_gap = self._MIN_INTERVAL.get(path, 0.0)
        if min_gap <= 0:
            return
        last = self._last_call.get(path)
        if last is not None:
            wait = min_gap - (self._clock() - last)
            if wait > 0:
                self._sleep(wait)
        self._last_call[path] = self._clock()

    def _retry_delay_on_rate_limit(self, resp: Any) -> float:
        headers = getattr(resp, "headers", None) or {}
        reset_ms = headers.get("X-Bapi-Limit-Reset-Timestamp") or headers.get("x-bapi-limit-reset-timestamp")
        if reset_ms:
            try:
                delay = (float(reset_ms) / 1000.0) - time.time() + 0.25
                return max(1.0, min(delay, 5.0))
            except (TypeError, ValueError):
                pass
        return 2.0

    def _post(self, path: str, body: dict[str, Any], retry_rate_limit: bool = True) -> dict[str, Any]:
        payload = json.dumps(body, separators=(",", ":"))
        for attempt in range(2):
            if attempt == 0:
                self._throttle(path)
            else:
                self._last_call[path] = self._clock()
            timestamp = str(int(time.time() * 1000))
            headers = {
                "Content-Type": "application/json",
                "X-BAPI-API-KEY": self.api_key,
                "X-BAPI-TIMESTAMP": timestamp,
                "X-BAPI-RECV-WINDOW": RECV_WINDOW,
                "X-BAPI-SIGN": sign(self.api_secret, timestamp, self.api_key, RECV_WINDOW, payload),
            }
            resp = self.http.post(self.base_url + path, data=payload, headers=headers, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            code = str(data.get("retCode", data.get("ret_code", "")))
            if code == "10006" and retry_rate_limit and attempt == 0:
                self._sleep(self._retry_delay_on_rate_limit(resp))
                self._last_call[path] = self._clock()
                continue
            return unwrap(path, data)
        raise BybitError(f"{path}: exceeded rate limit retries")

    def _get(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        query = "&".join(f"{k}={v}" for k, v in params.items())
        timestamp = str(int(time.time() * 1000))
        headers = {
            "X-BAPI-API-KEY": self.api_key,
            "X-BAPI-TIMESTAMP": timestamp,
            "X-BAPI-RECV-WINDOW": RECV_WINDOW,
            "X-BAPI-SIGN": sign(self.api_secret, timestamp, self.api_key, RECV_WINDOW, query),
        }
        resp = self.http.get(f"{self.base_url}{path}?{query}", headers=headers, timeout=15)
        resp.raise_for_status()
        return unwrap(path, resp.json())

    # --- read-only calls (safe in Phase 1) ---

    def pending_order_ids(self) -> list[str]:
        result = self._post("/v5/p2p/order/pending/simplifyList", {"page": 1, "size": 30})
        return [str(item["id"]) for item in result.get("items") or []]

    def order_detail(self, order_id: str) -> P2POrder:
        return parse_order(self._post("/v5/p2p/order/info", {"orderId": order_id}))

    def usdt_funding_balance(self) -> Decimal:
        result = self._get(
            "/v5/asset/transfer/query-account-coins-balance",
            {"accountType": "FUND", "coin": "USDT"},
        )
        for item in result.get("balance") or []:
            if item.get("coin") == "USDT":
                return Decimal(str(item.get("transferBalance") or item.get("walletBalance") or "0"))
        return Decimal("0")

    # --- ads (endpoints as in Bybit's official pybit SDK) ---

    def my_user_id(self) -> str:
        return str(self._post("/v5/p2p/user/personal/info", {}).get("userId", ""))

    def my_ads(self) -> list[dict[str, Any]]:
        return self._post("/v5/p2p/item/personal/list", {}).get("items") or []

    def ad_detail(self, item_id: str) -> dict[str, Any]:
        return self._post("/v5/p2p/item/info", {"itemId": item_id})

    def online_ads(self, token: str, currency: str, side: int) -> list[dict[str, Any]]:
        """Everyone's live ads on one side. side 0 = ads that buy USDT, 1 = ads that sell USDT."""
        key = (token, currency, int(side))
        cached = self._online_cache.get(key)
        now = self._clock()
        if cached is not None and now - cached[0] < self._ONLINE_CACHE_TTL:
            return cached[1]
        body = {"tokenId": token, "currencyId": currency, "side": str(side), "page": "1", "size": "30"}
        items = self._post("/v5/p2p/item/online", body).get("items") or []
        self._online_cache[key] = (self._clock(), items)
        return items

    def update_ad(self, body: dict[str, Any]) -> None:
        """Edit (actionType MODIFY) or relist (actionType ACTIVE) an ad. Changes
        prices and limits only; it never moves money, so it isn't blocked by monitor_only."""
        self._post("/v5/p2p/item/update", body)

    def take_ad_offline(self, item_id: str) -> None:
        self._post("/v5/p2p/item/cancel", {"itemId": item_id})

    # --- money-moving calls (blocked while monitor_only) ---

    def _guard(self, action: str) -> None:
        if self.monitor_only:
            raise BybitError(f"Refusing to {action}: MONITOR_ONLY is on")

    def release_assets(self, order_id: str) -> None:
        self._guard("release crypto")
        self._post("/v5/p2p/order/finish", {"orderId": order_id})

    def mark_paid(self, order_id: str, payment_type: str, payment_id: str) -> None:
        self._guard("mark order paid")
        self._post(
            "/v5/p2p/order/pay",
            {"orderId": order_id, "paymentType": payment_type, "paymentId": payment_id},
        )

    def withdraw(self, coin: str, chain: str, address: str, amount: Decimal) -> str:
        """Send crypto out of the Funding account. Bybit only allows API
        withdrawals to addresses already in your whitelisted address book."""
        self._guard("withdraw")
        result = self._post("/v5/asset/withdraw/create", {
            "coin": coin, "chain": chain, "address": address, "amount": f"{amount:f}",
            "timestamp": int(time.time() * 1000), "forceChain": 1, "accountType": "FUND",
        })
        return str(result.get("id", ""))
