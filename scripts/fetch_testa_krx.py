#!/usr/bin/env python3
"""
KRX Tesla/Testa Triple Moving Average (5·25·75 SMA) daily scanner.

Strategy rules:
1. Universe: Liquid KRX (KOSPI/KOSDAQ) stocks (top ~200-300 by trading value).
   - Uses `pykrx` when available to dynamically pull the latest trading-value ranking.
   - Falls back to a built-in liquid KRX seed list via `yfinance` if `pykrx` is unavailable.
2. Indicators: Simple Moving Averages MA5, MA25, MA75 (explicitly 75, NOT 100).
3. Filter & Entry Signal (`진입 신호`):
   - Perfect alignment: MA5 > MA25 > MA75 AND all three MAs sloping upward (current > N days ago).
   - Pullback: Within the prior 1-5 trading days, at least one daily close strictly below MA5.
   - Hard MA75 guard: During that pullback window, NO daily close strictly below MA75.
   - Entry trigger: Latest daily candle closes strictly ABOVE MA5 AND is bullish (Close > Open).
     * If close > MA5 but bearish (Close <= Open), classify as `대기` (`bearish_above_ma5`).
     * If aligned 5>25>75 and currently below MA5 with MA75 intact, classify as `대기` (`pullback_below_ma5`).
4. Stop-Loss & Fixed 3:1 Target:
   - stop_loss = lowest Low during the pullback window.
   - risk_per_share = entry - stop_loss (skip if <= 0).
   - target_price = entry + 3 * risk_per_share.
   - Resistance note: If a prior swing high within the last 20-40 trading days sits between
     entry and target_price, attach `앞 저항 절반 정리 체크`.
5. Default Sizing (also recalculated dynamically in the HTML UI):
   - account_krw = 100000 (configurable via env ACCOUNT_KRW)
   - risk_pct = 5.0 (configurable via env RISK_PCT)
   - Optionally sends formatted Korean Telegram alert via TELEGRAM_BOT_TOKEN & TELEGRAM_CHAT_ID.
"""

from __future__ import annotations

import json
import math
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

KST = timezone(timedelta(hours=9))

DEFAULT_OUTPUT = Path("data/testa_krx_latest.json")
MA_FAST = 5
MA_MID = 25
MA_SLOW = 75
SLOPE_LOOKBACK = 5
PULLBACK_WINDOW = 5
SWING_HIGH_WINDOW = 40
RR_RATIO = 3.0

# Fallback liquid KRX seed tickers (used only when pykrx is not installed or fails).
FALLBACK_SEED_TICKERS: List[Tuple[str, str, str]] = [
    ("005930", "삼성전자", "KOSPI"),
    ("000660", "SK하이닉스", "KOSPI"),
    ("373220", "LG에너지솔루션", "KOSPI"),
    ("207940", "삼성바이오로직스", "KOSPI"),
    ("005380", "현대차", "KOSPI"),
    ("000270", "기아", "KOSPI"),
    ("068270", "셀트리온", "KOSPI"),
    ("035420", "NAVER", "KOSPI"),
    ("035720", "카카오", "KOSPI"),
    ("105560", "KB금융", "KOSPI"),
    ("055550", "신한지주", "KOSPI"),
    ("086790", "하나금융지주", "KOSPI"),
    ("012450", "한화에어로스페이스", "KOSPI"),
    ("042660", "한화오션", "KOSPI"),
    ("329180", "HD현대중공업", "KOSPI"),
    ("267260", "HD현대일렉트릭", "KOSPI"),
    ("010120", "LS ELECTRIC", "KOSPI"),
    ("006400", "삼성SDI", "KOSPI"),
    ("051910", "LG화학", "KOSPI"),
    ("003670", "포스코퓨처엠", "KOSPI"),
    ("005490", "POSCO홀딩스", "KOSPI"),
    ("028260", "삼성물산", "KOSPI"),
    ("034020", "두산에너빌리티", "KOSPI"),
    ("064350", "현대로템", "KOSPI"),
    ("079550", "LIG넥스원", "KOSPI"),
    ("042700", "한미반도체", "KOSPI"),
    ("009150", "삼성전기", "KOSPI"),
    ("011200", "HMM", "KOSPI"),
    ("247540", "에코프로비엠", "KOSDAQ"),
    ("086520", "에코프로", "KOSDAQ"),
    ("196170", "알테오젠", "KOSDAQ"),
    ("028300", "HLB", "KOSDAQ"),
    ("000250", "삼천당제약", "KOSDAQ"),
    ("145020", "휴젤", "KOSDAQ"),
    ("214150", "클래시스", "KOSDAQ"),
    ("277810", "레인보우로보틱스", "KOSDAQ"),
    ("039030", "이오테크닉스", "KOSDAQ"),
    ("058470", "리노공업", "KOSDAQ"),
    ("403870", "HPSP", "KOSDAQ"),
    ("041510", "에스엠", "KOSDAQ"),
    ("035900", "JYP Ent.", "KOSDAQ"),
    ("259960", "크래프톤", "KOSPI"),
    ("257720", "실리콘투", "KOSDAQ"),
    ("018260", "삼성에스디에스", "KOSPI"),
    ("017670", "SK텔레콤", "KOSPI"),
    ("030200", "KT", "KOSPI"),
    ("032830", "삼성생명", "KOSPI"),
    ("000810", "삼성화재", "KOSPI"),
    ("003490", "대한항공", "KOSPI"),
    ("096770", "SK이노베이션", "KOSPI"),
]


def sma_series(values: List[float], window: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(values)
    if len(values) < window:
        return out
    running = sum(values[:window])
    out[window - 1] = running / window
    for i in range(window, len(values)):
        running += values[i] - values[i - window]
        out[i] = running / window
    return out


def calc_sizing(entry: float, stop_loss: float, account_krw: float, risk_pct: float) -> Dict[str, Any]:
    risk_per_share = entry - stop_loss
    if entry <= 0 or stop_loss <= 0 or risk_per_share <= 0:
        return {"qty": 0, "buy_amount": 0, "actual_max_loss": 0, "risk_per_share": 0}
    risk_krw = account_krw * (risk_pct / 100.0)
    qty_by_risk = math.floor(risk_krw / risk_per_share)
    qty_by_cash = math.floor(account_krw / entry)
    qty = max(0, min(qty_by_risk, qty_by_cash))
    return {
        "qty": int(qty),
        "buy_amount": round(qty * entry),
        "actual_max_loss": round(qty * risk_per_share),
        "risk_per_share": round(risk_per_share, 2),
    }


def load_universe(top_n: int = 250) -> List[Tuple[str, str, str]]:
    """Return list of (6-digit code, name, market) sorted by recent trading value."""
    try:
        from pykrx import stock as pykrx_stock  # type: ignore

        now = datetime.now(KST)
        rows: List[Tuple[float, str, str, str]] = []
        target_date = None
        for delta in range(0, 10):
            d = (now - timedelta(days=delta)).strftime("%Y%m%d")
            df = pykrx_stock.get_market_ohlcv_by_ticker(d, market="KOSPI")
            if df is not None and not df.empty and float(df["거래대금"].sum()) > 0:
                target_date = d
                break

        if target_date:
            for mkt in ("KOSPI", "KOSDAQ"):
                df = pykrx_stock.get_market_ohlcv_by_ticker(target_date, market=mkt)
                if df is None or df.empty:
                    continue
                for code, row in df.iterrows():
                    tv = float(row.get("거래대금", 0) or 0)
                    close = float(row.get("종가", 0) or 0)
                    if tv <= 0 or close <= 0:
                        continue
                    rows.append((tv, str(code), "", mkt))
            rows.sort(key=lambda x: x[0], reverse=True)
            selected: List[Tuple[str, str, str]] = []
            for _, code, _, mkt in rows[:top_n]:
                try:
                    name = pykrx_stock.get_market_ticker_name(code) or code
                except Exception:
                    name = code
                selected.append((code, str(name), mkt))
            if selected:
                print(f"[universe] Loaded {len(selected)} liquid KRX tickers from pykrx ({target_date}).")
                return selected
    except Exception as exc:
        print(f"[universe] pykrx unavailable or failed ({exc}); using fallback seed list.")

    return FALLBACK_SEED_TICKERS[:top_n]


def fetch_ohlcv_yf(code: str, market: str, period: str = "9mo") -> Optional[Dict[str, List[float]]]:
    import yfinance as yf  # type: ignore

    suffix = ".KS" if market == "KOSPI" else ".KQ"
    ticker = f"{code}{suffix}"
    try:
        df = yf.Ticker(ticker).history(period=period, interval="1d", auto_adjust=False)
    except Exception:
        return None
    if df is None or df.empty or len(df) < MA_SLOW + SLOPE_LOOKBACK + 5:
        return None

    df = df.dropna(subset=["Open", "High", "Low", "Close"])
    if len(df) < MA_SLOW + SLOPE_LOOKBACK + 5:
        return None

    return {
        "ticker": ticker,  # type: ignore
        "open": [float(x) for x in df["Open"].tolist()],
        "high": [float(x) for x in df["High"].tolist()],
        "low": [float(x) for x in df["Low"].tolist()],
        "close": [float(x) for x in df["Close"].tolist()],
        "volume": [float(x) for x in df["Volume"].tolist()],
    }


def evaluate_stock(
    code: str,
    name: str,
    market: str,
    data: Dict[str, Any],
    account_krw: float,
    risk_pct: float,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    opens: List[float] = data["open"]
    highs: List[float] = data["high"]
    lows: List[float] = data["low"]
    closes: List[float] = data["close"]
    volumes: List[float] = data["volume"]

    n = len(closes)
    ma5 = sma_series(closes, MA_FAST)
    ma25 = sma_series(closes, MA_MID)
    ma75 = sma_series(closes, MA_SLOW)

    idx = n - 1
    prev_slope_idx = idx - SLOPE_LOOKBACK
    if prev_slope_idx < 0:
        return None, None

    if any(x is None for x in (ma5[idx], ma25[idx], ma75[idx], ma5[prev_slope_idx], ma25[prev_slope_idx], ma75[prev_slope_idx])):
        return None, None

    m5, m25, m75 = float(ma5[idx]), float(ma25[idx]), float(ma75[idx])  # type: ignore
    m5_prev, m25_prev, m75_prev = float(ma5[prev_slope_idx]), float(ma25[prev_slope_idx]), float(ma75[prev_slope_idx])  # type: ignore

    # Rule 3a: Perfect alignment (MA5 > MA25 > MA75) AND all three sloping upward
    aligned = m5 > m25 > m75
    sloping_up = (m5 > m5_prev) and (m25 > m25_prev) and (m75 > m75_prev)
    if not (aligned and sloping_up):
        return None, None

    latest_close = closes[idx]
    latest_open = opens[idx]
    prev_close = closes[idx - 1]
    day_change_pct = ((latest_close - prev_close) / prev_close * 100.0) if prev_close > 0 else 0.0
    avg_tv_5d = sum(closes[i] * volumes[i] for i in range(max(0, n - 5), n)) / min(5, n)

    # Pullback check window: prior 1-5 trading days [idx - PULLBACK_WINDOW, idx - 1]
    pb_start = max(0, idx - PULLBACK_WINDOW)
    pb_indices = list(range(pb_start, idx))

    # Hard MA75 guard: NO daily close strictly below MA75 in pullback window (or today)
    for i in pb_indices + [idx]:
        m75_i = ma75[i]
        if m75_i is not None and closes[i] < m75_i:
            return None, None

    pullback_hits = [i for i in pb_indices if ma5[i] is not None and closes[i] < float(ma5[i])]  # type: ignore
    pullback_lows = [lows[i] for i in (pullback_hits if pullback_hits else pb_indices)]
    stop_loss = min(pullback_lows)

    chart_len = min(10, n)
    series_slice = slice(n - chart_len, n)
    base_payload = {
        "ticker": data["ticker"],
        "code": code,
        "name": name,
        "market": market,
        "entry": round(latest_close),
        "open": round(latest_open),
        "day_change_pct": round(day_change_pct, 2),
        "stop_loss": round(stop_loss),
        "trading_value_krw": round(avg_tv_5d),
        "ma5": round(m5),
        "ma25": round(m25),
        "ma75": round(m75),
        "pullback_days_ago": (idx - pullback_hits[-1]) if pullback_hits else 0,
        "series": [round(x) for x in closes[series_slice]],
        "ma5_line": [round(float(x)) if x is not None else round(m5) for x in ma5[series_slice]],
        "ma25_line": [round(float(x)) if x is not None else round(m25) for x in ma25[series_slice]],
        "ma75_line": [round(float(x)) if x is not None else round(m75) for x in ma75[series_slice]],
    }

    # Case 1: Entry Signal (prior pullback below MA5, MA75 intact, close > MA5, bullish candle)
    if pullback_hits and latest_close > m5 and latest_close > latest_open:
        risk_per_share = latest_close - stop_loss
        if risk_per_share <= 0:
            return None, None
        target_price = latest_close + RR_RATIO * risk_per_share
        # Resistance check: prior swing high within last 20-40 trading days between entry and target
        res_start = max(0, idx - SWING_HIGH_WINDOW)
        res_end = max(res_start + 1, idx - 1)
        swing_high = max(highs[res_start:res_end])
        resistance_flag = latest_close < swing_high < target_price

        sizing = calc_sizing(latest_close, stop_loss, account_krw, risk_pct)
        sl_pct = (risk_per_share / latest_close) * 100.0
        # Simple ranking score (favors tight stop loss, strong liquidity, fresh pullback)
        score = round(
            max(0.0, 40.0 - sl_pct * 2.5)
            + min(30.0, math.log10(max(1.0, avg_tv_5d / 1e8)) * 10.0)
            + (20.0 if (idx - pullback_hits[-1]) <= 2 else 12.0)
            + (10.0 if not resistance_flag else 4.0),
            1,
        )

        entry_item = {
            **base_payload,
            "target_price": round(target_price),
            "sl_pct": round(sl_pct, 2),
            "swing_high_40d": round(swing_high),
            "resistance_flag": bool(resistance_flag),
            "score": score,
            "default_qty": sizing["qty"],
            "default_buy_amount": sizing["buy_amount"],
            "default_max_loss": sizing["actual_max_loss"],
        }
        return entry_item, None

    # Case 2: Wait list — bearish candle above MA5 after pullback
    if pullback_hits and latest_close > m5 and latest_close <= latest_open:
        wait_item = {
            **base_payload,
            "wait_type": "bearish_above_ma5",
            "wait_reason": "5일선 위 마감이나 음봉 — 다음 거래일 양봉 전환 대기",
        }
        return None, wait_item

    # Case 3: Wait list — currently pulling back below MA5 with MA75 intact
    if latest_close < m5:
        wait_item = {
            **base_payload,
            "wait_type": "pullback_below_ma5",
            "wait_reason": "정배열 유지 중 5일선 하회 눌림 (75일선 이탈 없음) — 5일선 양봉 회복 대기",
        }
        return None, wait_item

    return None, None


def format_telegram_message(payload: Dict[str, Any], account_krw: float, risk_pct: float) -> str:
    entries = payload.get("entry_signals", [])
    waits = payload.get("wait_list", [])
    lines = [
        f"📈 테스타 5·25·75 KRX 스캔 완료 ({payload['generated_at']})",
        f"스캔 대상: {payload['universe_count']}종목 | 진입 신호: {len(entries)}건 | 대기: {len(waits)}건",
        f"기준 계좌: {int(account_krw):,}원 / 1회 손실: {risk_pct:g}%",
        "",
    ]
    if not entries:
        lines.append("오늘 진입 조건을 충족한 종목이 없습니다.")
    else:
        for i, it in enumerate(entries[:10], start=1):
            resist = " [앞 저항 절반 정리 체크]" if it.get("resistance_flag") else ""
            lines.append(
                f"{i}. {it['name']} ({it['code']} · {it['market']}){resist}\n"
                f"   진입 {it['entry']:,}원 | 손절 {it['stop_loss']:,}원 (-{it['sl_pct']}%) | 목표(3:1) {it['target_price']:,}원\n"
                f"   권장 {it['default_qty']}주 / 매수 {it['default_buy_amount']:,}원 / 최대손실 {it['default_max_loss']:,}원"
            )
    return "\n".join(lines)


def send_telegram(text: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("[telegram] Skipped (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set).")
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            print(f"[telegram] Sent alert (HTTP {resp.status}).")
    except Exception as exc:
        print(f"[telegram] Failed to send alert: {exc}", file=sys.stderr)


def main() -> int:
    account_krw = float(os.getenv("ACCOUNT_KRW", "100000"))
    risk_pct = float(os.getenv("RISK_PCT", "5"))
    top_n = int(os.getenv("KRX_TOP_N", "250"))
    out_path = Path(os.getenv("TESTA_OUTPUT_PATH", str(DEFAULT_OUTPUT)))

    universe = load_universe(top_n=top_n)
    entry_signals: List[Dict[str, Any]] = []
    wait_list: List[Dict[str, Any]] = []
    scanned = 0

    for code, name, market in universe:
        data = fetch_ohlcv_yf(code, market)
        if not data:
            continue
        scanned += 1
        entry_item, wait_item = evaluate_stock(code, name, market, data, account_krw, risk_pct)
        if entry_item:
            entry_signals.append(entry_item)
        elif wait_item:
            wait_list.append(wait_item)

    entry_signals.sort(key=lambda x: x.get("score", 0), reverse=True)
    wait_list.sort(key=lambda x: x.get("trading_value_krw", 0), reverse=True)

    payload = {
        "is_sample": False,
        "source_label": "KRX 일봉 스캔 (yfinance / pykrx)",
        "generated_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
        "universe_count": scanned,
        "rules": {
            "ma_fast": MA_FAST,
            "ma_mid": MA_MID,
            "ma_slow": MA_SLOW,
            "slope_lookback": SLOPE_LOOKBACK,
            "pullback_days": PULLBACK_WINDOW,
            "rr_ratio": RR_RATIO,
        },
        "defaults": {
            "account_krw": round(account_krw),
            "risk_pct": risk_pct,
        },
        "entry_signals": entry_signals,
        "wait_list": wait_list[:50],
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[done] Wrote {out_path} (scanned={scanned}, entries={len(entry_signals)}, waits={len(wait_list)}).")

    if entry_signals or os.getenv("TELEGRAM_SEND_EMPTY", "false").lower() == "true":
        send_telegram(format_telegram_message(payload, account_krw, risk_pct))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
