#!/usr/bin/env python3
"""
Toss Securities Open API auto-order executor for Testa 5·25·75 SMA signals.

SAFETY & LIVE-TRADE GATE:
- Real orders are placed ONLY when BOTH conditions are true:
  1) Environment variable `TOSS_LIVE_TRADE` == "true" (case-insensitive)
  2) `TOSS_API_KEY` and `TOSS_API_SECRET` are both non-empty.
- Otherwise, this script runs safely in SIMULATION / DRY_RUN mode so a public
  repo never crashes or submits accidental orders before secrets are configured.

IMPORTANT — VERIFY AGAINST OFFICIAL TOSS SECURITIES OPEN API PORTAL:
- Publicly documented base URL & auth (as of 2026 OpenAPI 3.0 guides):
  * Base URL: `https://openapi.tossinvest.com` (override with `TOSS_BASE_URL`)
  * OAuth2 token: `POST /oauth2/token` (form-urlencoded client_credentials)
  * Account header: `X-Tossinvest-Account: {accountSeq}`
  * Accounts list: `GET /api/v1/accounts`
  * NOTE: Exact balance & order endpoint paths/JSON payload field names can change
    by OpenAPI spec version. Confirm `TOSS_BALANCE_PATH` and `TOSS_ORDER_PATH` and
    payload keys against your official Toss Securities Open API portal JSON spec
    before enabling `TOSS_LIVE_TRADE=true`.
- IMPORTANT: Toss Securities Open API requires registering allowed public IPs in
  WTS (설정 -> Open API -> 허용 IP 관리). GitHub Actions runners use rotating IPs,
  so live API calls from GitHub Actions may receive HTTP 403 unless routed through
  a fixed-IP proxy/VPS or allowed environment.

HARD SAFETY GUARDS:
- Dynamic account balance sizing (falls back to 100,000 KRW in simulation mode).
- Max 1 open order per ticker per day (persisted in `data/toss_order_state.json`).
- Skip if `qty < 1` or `buy_amount > available_cash`.
- Every order decision is logged clearly with a unique `clientOrderId` idempotency key.
"""

from __future__ import annotations

import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

KST = timezone(timedelta(hours=9))

DEFAULT_SIGNALS_PATH = Path("data/testa_krx_latest.json")
DEFAULT_STATE_PATH = Path("data/toss_order_state.json")
DEFAULT_FALLBACK_CASH_KRW = 100_000.0
DEFAULT_RISK_PCT = 5.0
DEFAULT_BASE_URL = "https://openapi.tossinvest.com"

# Configurable paths — VERIFY exact paths & payload schemas in official Toss OpenAPI portal docs.
TOKEN_PATH = "/oauth2/token"
ACCOUNTS_PATH = "/api/v1/accounts"


def today_kst() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d")


def load_daily_state(state_path: Path) -> Dict[str, Any]:
    today = today_kst()
    if state_path.exists():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if data.get("date") == today and isinstance(data.get("ordered_tickers"), list):
                return data
        except Exception as exc:
            print(f"[state] Failed reading {state_path}: {exc}; resetting daily state.")
    return {"date": today, "ordered_tickers": [], "decisions": []}


def save_daily_state(state_path: Path, state: Dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def calc_position(entry: float, stop_loss: float, available_cash: float, risk_pct: float) -> Dict[str, Any]:
    risk_per_share = entry - stop_loss
    if entry <= 0 or stop_loss <= 0 or risk_per_share <= 0:
        return {"qty": 0, "buy_amount": 0.0, "actual_max_loss": 0.0, "target_price": 0.0}
    risk_krw = available_cash * (risk_pct / 100.0)
    qty_by_risk = math.floor(risk_krw / risk_per_share)
    qty_by_cash = math.floor(available_cash / entry)
    qty = max(0, min(qty_by_risk, qty_by_cash))
    buy_amount = qty * entry
    actual_max_loss = qty * risk_per_share
    target_price = entry + 3.0 * risk_per_share
    return {
        "qty": int(qty),
        "buy_amount": buy_amount,
        "actual_max_loss": actual_max_loss,
        "target_price": target_price,
    }


class TossOpenAPIClient:
    """Minimal stdlib REST client for Toss Securities Open API."""

    def __init__(self, base_url: str, client_id: str, client_secret: str, account_seq: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.account_seq = account_seq
        self.access_token: Optional[str] = None

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[bytes] = None,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        req_headers = {"Accept": "application/json", **(headers or {})}
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            req_id = exc.headers.get("X-Request-Id", "")
            raise RuntimeError(f"HTTP {exc.code} {method} {path} (requestId={req_id}): {body}") from exc

    def authenticate(self) -> str:
        # Publicly documented OAuth 2.0 Client Credentials flow: POST /oauth2/token
        form = urllib.parse.urlencode(
            {
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            }
        ).encode("utf-8")
        res = self._request_json(
            "POST",
            TOKEN_PATH,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data=form,
        )
        token = res.get("access_token") or (res.get("result") or {}).get("access_token")
        if not token:
            raise RuntimeError(f"Token response did not contain access_token: {list(res.keys())}")
        self.access_token = str(token)
        return self.access_token

    def _auth_headers(self, include_account: bool = False) -> Dict[str, str]:
        if not self.access_token:
            self.authenticate()
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }
        if include_account and self.account_seq:
            headers["X-Tossinvest-Account"] = str(self.account_seq)
        return headers

    def resolve_account_seq(self) -> str:
        if self.account_seq:
            return self.account_seq
        res = self._request_json("GET", ACCOUNTS_PATH, headers=self._auth_headers(include_account=False))
        items = res.get("result") if isinstance(res.get("result"), list) else res.get("accounts", [])
        if not items:
            raise RuntimeError("No accounts returned from GET /api/v1/accounts; set TOSS_ACCOUNT_SEQ.")
        seq = items[0].get("accountSeq") or items[0].get("id")
        if seq is None:
            raise RuntimeError("Account object missing accountSeq; set TOSS_ACCOUNT_SEQ explicitly.")
        self.account_seq = str(seq)
        return self.account_seq

    def fetch_available_cash_krw(self) -> float:
        """
        VERIFY `TOSS_BALANCE_PATH` and response JSON field names against the official
        Toss Securities Open API portal specification before enabling live orders.
        """
        balance_path = os.getenv("TOSS_BALANCE_PATH", "").strip()
        if not balance_path:
            raise RuntimeError(
                "TOSS_BALANCE_PATH is not configured. Confirm the exact KRW orderable cash "
                "endpoint in Toss Securities Open API portal docs and set TOSS_BALANCE_PATH."
            )
        self.resolve_account_seq()
        res = self._request_json("GET", balance_path, headers=self._auth_headers(include_account=True))
        result = res.get("result") if isinstance(res.get("result"), dict) else res
        # Common candidate keys; confirm exact field in official spec.
        for key in ("orderableCashKrw", "availableCashKrw", "cashKrw", "orderableAmount"):
            if key in result and result[key] is not None:
                return float(result[key])
        raise RuntimeError(
            f"Could not find KRW orderable cash field in {balance_path} response keys: {list(result.keys())}"
        )

    def place_buy_order(
        self,
        *,
        symbol: str,
        qty: int,
        entry_price: float,
        client_order_id: str,
    ) -> Dict[str, Any]:
        """
        VERIFY `TOSS_ORDER_PATH` and request payload schema against the official
        Toss Securities Open API portal specification before enabling live orders.
        """
        order_path = os.getenv("TOSS_ORDER_PATH", "").strip()
        if not order_path:
            raise RuntimeError(
                "TOSS_ORDER_PATH is not configured. Confirm the exact order creation endpoint "
                "in Toss Securities Open API portal docs and set TOSS_ORDER_PATH."
            )
        self.resolve_account_seq()
        payload = {
            "symbol": symbol,
            "orderSide": "BUY",
            "orderType": os.getenv("TOSS_ORDER_TYPE", "LIMIT"),
            "quantity": str(qty),
            "price": str(round(entry_price)),
            "clientOrderId": client_order_id,
        }
        return self._request_json(
            "POST",
            order_path,
            headers=self._auth_headers(include_account=True),
            data=json.dumps(payload).encode("utf-8"),
        )


def log_decision(
    state: Dict[str, Any],
    *,
    code: str,
    name: str,
    action: str,
    reason: str,
    qty: int = 0,
    entry: float = 0.0,
    buy_amount: float = 0.0,
    client_order_id: str = "",
) -> None:
    record = {
        "ts": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST"),
        "code": code,
        "name": name,
        "action": action,
        "reason": reason,
        "qty": qty,
        "entry": round(entry),
        "buy_amount": round(buy_amount),
        "client_order_id": client_order_id,
    }
    state.setdefault("decisions", []).append(record)
    print(
        f"[{action}] {name} ({code}) | qty={qty} entry={round(entry):,} "
        f"amount={round(buy_amount):,} | {reason}"
    )


def main() -> int:
    signals_path = Path(os.getenv("TESTA_OUTPUT_PATH", str(DEFAULT_SIGNALS_PATH)))
    state_path = Path(os.getenv("TOSS_ORDER_STATE_PATH", str(DEFAULT_STATE_PATH)))
    risk_pct = float(os.getenv("RISK_PCT", str(DEFAULT_RISK_PCT)))
    fallback_cash = float(os.getenv("ACCOUNT_KRW", str(DEFAULT_FALLBACK_CASH_KRW)))
    max_orders_per_run = int(os.getenv("TOSS_MAX_ORDERS_PER_RUN", "3"))

    api_key = os.getenv("TOSS_API_KEY", "").strip()
    api_secret = os.getenv("TOSS_API_SECRET", "").strip()
    account_seq = os.getenv("TOSS_ACCOUNT_SEQ", "").strip()
    base_url = os.getenv("TOSS_BASE_URL", DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL
    live_flag = os.getenv("TOSS_LIVE_TRADE", "false").strip().lower() == "true"

    live_mode = live_flag and bool(api_key) and bool(api_secret)
    if live_flag and not (api_key and api_secret):
        print("[gate] TOSS_LIVE_TRADE=true but TOSS_API_KEY/TOSS_API_SECRET missing -> staying in SIMULATION.")
    print(
        f"[mode] {'LIVE_TRADE ENABLED' if live_mode else 'SIMULATION / DRY_RUN'} "
        f"(TOSS_LIVE_TRADE={live_flag}, keys_present={bool(api_key and api_secret)})"
    )

    if not signals_path.exists():
        print(f"[skip] Signals file not found: {signals_path}")
        return 0

    payload = json.loads(signals_path.read_text(encoding="utf-8"))
    if payload.get("is_sample"):
        print("[guard] Refusing to trade on sample/preview data (is_sample=true).")
        return 0

    entries: List[Dict[str, Any]] = payload.get("entry_signals", [])
    if not entries:
        print("[done] No entry signals today. Nothing to order.")
        return 0

    state = load_daily_state(state_path)
    ordered_today: Set[str] = set(state.get("ordered_tickers", []))

    client: Optional[TossOpenAPIClient] = None
    available_cash = fallback_cash
    if live_mode:
        client = TossOpenAPIClient(base_url, api_key, api_secret, account_seq)
        try:
            available_cash = client.fetch_available_cash_krw()
            print(f"[balance] Live orderable KRW cash: {available_cash:,.0f}원")
        except Exception as exc:
            print(f"[error] Failed to verify live balance ({exc}). Aborting live orders safely.", file=sys.stderr)
            return 1
    else:
        print(f"[balance] Simulation fallback account size: {available_cash:,.0f}원 (risk={risk_pct:g}%)")

    placed_count = 0
    for item in entries:
        code = str(item.get("code") or "").strip()
        name = str(item.get("name") or code).strip()
        entry = float(item.get("entry") or 0)
        stop_loss = float(item.get("stop_loss") or 0)

        if not code:
            continue
        if code in ordered_today:
            log_decision(state, code=code, name=name, action="SKIP", reason="already ordered today (max 1/ticker/day)")
            continue
        if placed_count >= max_orders_per_run:
            log_decision(state, code=code, name=name, action="SKIP", reason=f"reached max_orders_per_run={max_orders_per_run}")
            continue

        sizing = calc_position(entry, stop_loss, available_cash, risk_pct)
        qty = sizing["qty"]
        buy_amount = sizing["buy_amount"]

        if qty < 1:
            log_decision(
                state,
                code=code,
                name=name,
                action="SKIP",
                reason="qty < 1 under current risk/cash limits",
                qty=qty,
                entry=entry,
                buy_amount=buy_amount,
            )
            continue
        if buy_amount > available_cash:
            log_decision(
                state,
                code=code,
                name=name,
                action="SKIP",
                reason=f"buy_amount ({buy_amount:,.0f}) > available_cash ({available_cash:,.0f})",
                qty=qty,
                entry=entry,
                buy_amount=buy_amount,
            )
            continue

        client_order_id = f"testa-{today_kst().replace('-', '')}-{code}-{uuid.uuid4().hex[:8]}"
        if not live_mode:
            log_decision(
                state,
                code=code,
                name=name,
                action="SIMULATE_BUY",
                reason=f"target(3:1)={sizing['target_price']:,.0f}, max_loss={sizing['actual_max_loss']:,.0f}",
                qty=qty,
                entry=entry,
                buy_amount=buy_amount,
                client_order_id=client_order_id,
            )
            ordered_today.add(code)
            available_cash -= buy_amount
            placed_count += 1
            continue

        assert client is not None
        try:
            res = client.place_buy_order(
                symbol=code,
                qty=qty,
                entry_price=entry,
                client_order_id=client_order_id,
            )
            log_decision(
                state,
                code=code,
                name=name,
                action="LIVE_BUY_SENT",
                reason=f"order submitted; response_keys={list(res.keys())}",
                qty=qty,
                entry=entry,
                buy_amount=buy_amount,
                client_order_id=client_order_id,
            )
            ordered_today.add(code)
            available_cash -= buy_amount
            placed_count += 1
        except Exception as exc:
            log_decision(
                state,
                code=code,
                name=name,
                action="ORDER_ERROR",
                reason=str(exc),
                qty=qty,
                entry=entry,
                buy_amount=buy_amount,
                client_order_id=client_order_id,
            )

    state["ordered_tickers"] = sorted(ordered_today)
    save_daily_state(state_path, state)
    print(f"[done] Processed {len(entries)} signals; orders placed/simulated={placed_count}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
