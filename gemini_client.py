#!/usr/bin/env python3
"""
gemini_client.py - one Gemini client for the whole bot: free key first, paid key second, spend tracking.

  GEMINI_API_KEY_FREE  project WITHOUT billing (free tier, rate/daily limits)  -> tried first
  GEMINI_API_KEY       paid project                                           -> on 429 / quota / model not in free tier

Spend: every response's usage_metadata is priced (PRICES below) and written to costs.json:
  - "paid" = what the paid key really cost, "equiv" = what the same tokens would cost on the paid key
    (the honest cost of one video, even when the free key carried it).
  - Monthly budget MONTHLY_BUDGET_CZK. Daily allowance = what is left of the month (budget - spent before today)
    / days left incl. today x DAY_BURST, so one expensive day (dev work) slows the rest of the month instead of
    switching the paid key off for weeks. ratio = max(today / daily allowance, month spent / budget):
    >= 100 % -> the paid key is switched off: free key only, and when the free key is out too the cycle stops
    with BudgetExhaustedError (auto_bot then publishes the reserve). Discord warns only at 80 / 100 % of the month.
  - Spend outside this tracker (before 2026-12-02 17:43, the old Reddit/Minecraft bot) is entered from the real
    Google billing: `--billing CZK` sets months[m].untracked_czk = billed - tracked paid (billing lags a few hours).

CLI:  venv/bin/python3 gemini_client.py [--billing CZK]   # month / today / last runs
"""
from __future__ import annotations

import calendar
import json
import os
import re
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
COSTS_FILE = BASE_DIR / "costs.json"
MONTHLY_BUDGET_CZK = 300.0
WARN_AT = 0.8
DAY_BURST = 1.5  # a day may spend 1.5x the even share of what is left
USD_CZK = float(os.environ.get("GEMINI_USD_CZK", "23.0"))  # rough rate; override in the environment if it moves

# USD per 1M tokens (input, output incl. thinking / audio out), Standard paid tier.
# Read 2026-12-02 from https://ai.google.dev/gemini-api/docs/pricing (redirects to aistudio.google.com/docs/pricing).
PRICES_2026: dict[str, tuple[float, float]] = {
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-4-carbon": (4.00, 20.00),
    "gemini-4-argon": (4.00, 20.00),
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-3.6-flash": (0.75, 3.75),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.8-flash-tts": (0.50, 9.00),
    "gemini-3.8-flash-lite-tts": (0.50, 6.00),
    "gemini-3.1-flash-tts-preview": (1.00, 20.00),
}
# Scheduled increases from 2027-01-01 (introductory 2026 prices end).
PRICES_2027 = {**PRICES_2026,
               "gemini-3.8-flash": (1.50, 7.50), "gemini-3.6-flash": (1.50, 7.50),
               "gemini-3.8-flash-tts": (1.00, 18.00), "gemini-3.8-flash-lite-tts": (1.00, 12.00)}
UNKNOWN_PRICE = (4.00, 20.00)  # unknown model: assume the most expensive one
SEARCH_FREE_PER_MONTH = 5000
SEARCH_USD_PER_1000 = 14.0

_lock = threading.Lock()
_run: dict[str, Any] = {}


class BudgetExhaustedError(Exception):
    """Daily/monthly Gemini budget used up and the free key has no quota left."""


# ----------------------------------------------------------------------------- keys

def _env_value(name: str) -> str:
    v = os.environ.get(name, "").strip()
    if v:
        return v
    try:
        for line in (BASE_DIR / ".env").read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s.startswith(name + "="):
                return s.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


# ----------------------------------------------------------------------------- prices / ledger

def price_of(model: str, when: date | None = None) -> tuple[float, float]:
    table = PRICES_2027 if (when or date.today()) >= date(2027, 1, 1) else PRICES_2026
    m = (model or "").replace("models/", "")
    if m in table:
        return table[m]
    for k in sorted(table, key=len, reverse=True):  # versioned names like gemini-3.8-flash-001
        if m.startswith(k):
            return table[k]
    return UNKNOWN_PRICE


def _load() -> dict[str, Any]:
    try:
        return json.loads(COSTS_FILE.read_text(encoding="utf-8")) if COSTS_FILE.exists() else {}
    except Exception:
        return {}


def _save(d: dict[str, Any]) -> None:
    tmp = COSTS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, COSTS_FILE)


def budget_state(today: date | None = None) -> dict[str, Any]:
    """Month-to-date paid spend vs the paced allowance for today."""
    today = today or date.today()
    d = _load()
    month = today.strftime("%Y-%m")
    m = d.get("months", {}).get(month, {})
    spent = float(m.get("paid_czk", 0.0)) + float(m.get("untracked_czk", 0.0))
    today_spent = float(d.get("days", {}).get(today.isoformat(), {}).get("paid_czk", 0.0))
    dim = calendar.monthrange(today.year, today.month)[1]
    left_before_today = max(0.0, MONTHLY_BUDGET_CZK - (spent - today_spent))
    daily = min(left_before_today, left_before_today / (dim - today.day + 1) * DAY_BURST)
    ratio = max(today_spent / daily if daily > 0 else 1.0, spent / MONTHLY_BUDGET_CZK)
    return {"month": month, "spent_czk": round(spent, 2), "allowance_czk": round(spent - today_spent + daily, 2),
            "daily_czk": round(daily, 2), "ratio": ratio, "budget_czk": MONTHLY_BUDGET_CZK,
            "today_czk": round(today_spent, 2)}


# Set by auto_bot for the last-chance attempt of a live slot (no reserve video left): the daily pacing may be
# exceeded, the monthly budget may not. 2026-12-25 19:00 stayed empty because only the DAILY limit was hit.
SLOT_OVERRIDE = {"on": False}


def paid_allowed() -> bool:
    st = budget_state()
    if SLOT_OVERRIDE["on"]:
        return st["spent_czk"] < st["budget_czk"]
    return st["ratio"] < 1.0


def _maybe_warn(state: dict[str, Any]) -> None:
    """One Discord message per day and level, only for the MONTH budget (80 % / 100 % of 300 Kc). Hitting the
    daily limit is normal pacing (the slot then runs on the free key or the reserve video): console only."""
    month_ratio = state["spent_czk"] / state["budget_czk"] if state["budget_czk"] else 1.0
    level = "100" if month_ratio >= 1.0 else ("80" if month_ratio >= WARN_AT else None)
    if not level:
        if state["ratio"] >= 1.0:
            print(f"   [Rozpocet] denni limit {state['daily_czk']:.1f} Kc vycerpan - placeny klic do pulnoci vypnut.")
        return
    d = _load()
    key = f"{date.today().isoformat()}:{level}"
    if key in d.get("warned", []):
        return
    d.setdefault("warned", []).append(key)
    d["warned"] = d["warned"][-20:]
    _save(d)
    msg = (f"💸 Gemini rozpocet: dnes {state['today_czk']:.1f} z {state['daily_czk']:.1f} Kc denniho limitu, mesic "
           f"{state['spent_czk']:.1f} / {state['budget_czk']:.0f} Kc ({state['ratio'] * 100:.0f} %).")
    msg += (" Placeny klic VYPNUT - jede jen free klic, bez kvoty se slot vynecha." if level == "100"
            else " Blizi se limit.")
    print("   [Rozpocet] " + msg)
    try:
        import notifier
        notifier.send(msg)
    except Exception:
        pass


def _record(model: str, res: Any, paid: bool, searches: int) -> None:
    um = getattr(res, "usage_metadata", None)
    tin = int(getattr(um, "prompt_token_count", 0) or 0)
    tout = int(getattr(um, "candidates_token_count", 0) or 0) + int(getattr(um, "thoughts_token_count", 0) or 0)
    pin, pout = price_of(model)
    usd = tin / 1e6 * pin + tout / 1e6 * pout
    with _lock:
        d = _load()
        today = date.today().isoformat()
        month = today[:7]
        mo = d.setdefault("months", {}).setdefault(month, {"paid_czk": 0.0, "equiv_czk": 0.0, "searches": 0})
        search_usd = 0.0
        if searches:
            before = int(mo.get("searches", 0))
            mo["searches"] = before + searches
            over = max(0, mo["searches"] - SEARCH_FREE_PER_MONTH) - max(0, before - SEARCH_FREE_PER_MONTH)
            search_usd = over * SEARCH_USD_PER_1000 / 1000.0
        equiv_czk = (usd + search_usd) * USD_CZK
        paid_czk = equiv_czk if paid else search_usd * USD_CZK
        mo["paid_czk"] = round(mo.get("paid_czk", 0.0) + paid_czk, 4)
        mo["equiv_czk"] = round(mo.get("equiv_czk", 0.0) + equiv_czk, 4)
        day = d.setdefault("days", {}).setdefault(today, {"paid_czk": 0.0, "equiv_czk": 0.0, "calls": 0})
        day["paid_czk"] = round(day["paid_czk"] + paid_czk, 4)
        day["equiv_czk"] = round(day["equiv_czk"] + equiv_czk, 4)
        day["calls"] += 1
        if len(d["days"]) > 70:
            for k in sorted(d["days"])[:-70]:
                d["days"].pop(k, None)
        _save(d)
        if _run:
            m = _run["models"].setdefault(model, {"calls": 0, "in": 0, "out": 0, "paid_calls": 0, "czk_equiv": 0.0})
            m["calls"] += 1
            m["in"] += tin
            m["out"] += tout
            m["paid_calls"] += int(paid)
            m["czk_equiv"] = round(m["czk_equiv"] + equiv_czk, 4)
            _run["paid_czk"] += paid_czk
            _run["equiv_czk"] += equiv_czk
    if paid:
        _maybe_warn(budget_state())


def start_run(label: str = "") -> None:
    """Start collecting tokens/cost of one bot cycle (one video)."""
    _run.clear()
    _run.update({"label": label, "start": int(time.time()), "models": {}, "paid_czk": 0.0, "equiv_czk": 0.0})
    state = budget_state()
    print(f"💰 Rozpocet Gemini: dnes {state['today_czk']:.1f} / {state['daily_czk']:.1f} Kc, mesic "
          f"{state['spent_czk']:.1f} / {state['budget_czk']:.0f} Kc ({state['ratio'] * 100:.0f} %)"
          + (" - PLACENY KLIC VYPNUT" if state["ratio"] >= 1.0 else ""))
    _maybe_warn(state)


def finish_run(title: str = "", ok: bool | None = None) -> dict[str, Any]:
    """Store and return the cost summary of the current run."""
    if not _run:
        return {}
    summary = {"time": int(time.time()), "label": _run.get("label"), "title": title, "ok": ok,
               "paid_czk": round(_run["paid_czk"], 3), "equiv_czk": round(_run["equiv_czk"], 3),
               "equiv_usd": round(_run["equiv_czk"] / USD_CZK, 4), "models": _run["models"]}
    with _lock:
        d = _load()
        d.setdefault("runs", []).append(summary)
        d["runs"] = d["runs"][-200:]
        _save(d)
    lines = [f"💰 Cena behu: {summary['paid_czk']:.2f} Kc zaplaceno | {summary['equiv_czk']:.2f} Kc "
             f"(${summary['equiv_usd']:.3f}) kdyby vse slo pres placeny klic"]
    for m, v in sorted(summary["models"].items(), key=lambda kv: -kv[1]["czk_equiv"]):
        lines.append(f"   {m}: {v['calls']} volani ({v['paid_calls']} placenych), {v['in']} in / {v['out']} out tokenu, "
                     f"{v['czk_equiv']:.2f} Kc")
    print("\n".join(lines))
    _run.clear()
    return summary


# ----------------------------------------------------------------------------- client

_QUOTA_RX = re.compile(r"\b429\b|resource_exhausted|quota|rate limit|limit: 0", re.I)
_OVERLOAD_RX = re.compile(r"\b503\b|unavailable|high demand|overloaded", re.I)
_NOT_FREE_RX = re.compile(r"\b40[34]\b|not found|not supported|permission|billing|free tier|not available", re.I)


def _searches(config: Any) -> int:
    try:
        return sum(1 for t in (getattr(config, "tools", None) or []) if getattr(t, "google_search", None))
    except Exception:
        return 0


class _Models:
    def __init__(self, owner: "GeminiClient"):
        self._o = owner

    def generate_content(self, model: str, contents: Any, config: Any = None, **kw: Any) -> Any:
        return self._o._generate(model, contents, config, **kw)

    def list(self, *a: Any, **kw: Any) -> Any:
        return self._o._any().models.list(*a, **kw)


class GeminiClient:
    """Drop-in for genai.Client(...).models / .files with free -> paid failover and spend tracking."""

    def __init__(self, free_key: str = "", paid_key: str = "", http_options: Any = None):
        from google import genai
        kw = {"http_options": http_options} if http_options is not None else {}
        self.free = genai.Client(api_key=free_key, **kw) if free_key else None
        self.paid = genai.Client(api_key=paid_key, **kw) if paid_key else None
        self.free_off: set[str] = set()  # models whose free quota is gone in this process
        self.models = _Models(self)

    @property
    def files(self) -> Any:
        # Uploaded files belong to one project: uploads go to the paid project (generate_content routes
        # requests that contain an uploaded file there too). The bot prefers inline video, so this is rare.
        return self._any(prefer_paid=True).files

    def _any(self, prefer_paid: bool = False) -> Any:
        pair = (self.paid, self.free) if prefer_paid else (self.free, self.paid)
        cl = pair[0] or pair[1]
        if cl is None:
            raise RuntimeError("zadny GEMINI_API_KEY ani GEMINI_API_KEY_FREE")
        return cl

    def _generate(self, model: str, contents: Any, config: Any = None, **kw: Any) -> Any:
        has_upload = any(type(c).__name__ == "File" for c in (contents if isinstance(contents, list) else [contents]))
        order: list[tuple[str, Any]] = []
        if self.free is not None and model not in self.free_off and not has_upload:
            order.append(("free", self.free))
        if self.paid is not None:
            order.append(("paid", self.paid))
        last: Exception | None = None
        for name, cl in order:
            if name == "paid" and not paid_allowed():
                if last is not None and _QUOTA_RX.search(str(last)):
                    raise BudgetExhaustedError(
                        f"rozpocet vycerpan a free klic nema kvotu pro {model}: {str(last)[:160]}")
                if last is not None:
                    raise last
                raise BudgetExhaustedError(f"rozpocet vycerpan a free klic neni k dispozici pro {model}")
            try:
                res = cl.models.generate_content(model=model, contents=contents, config=config, **kw)
            except Exception as e:
                msg = str(e)
                if name == "free" and (_QUOTA_RX.search(msg) or _NOT_FREE_RX.search(msg)):
                    self.free_off.add(model)
                    print(f"      [Klic] free klic: {model} bez kvoty/nedostupny -> placeny klic", flush=True)
                    last = e
                    continue
                if name == "free" and _OVERLOAD_RX.search(msg):
                    # free tier is shed first under load: try the paid key for this request only
                    print(f"      [Klic] free klic: {model} pretizeny (503) -> zkousim placeny klic", flush=True)
                    last = e
                    continue
                raise
            _record(model, res, paid=(name == "paid"), searches=_searches(config))
            return res
        if last is not None:
            raise last
        raise RuntimeError("zadny Gemini klic neni nastaveny")


_shared: dict[tuple, GeminiClient] = {}


def make_client(paid_key: str | None = None, http_options: Any = None) -> GeminiClient:
    """The bot-wide client (cached per http_options; free_off state is shared inside one process)."""
    paid = (paid_key or "").strip() or _env_value("GEMINI_API_KEY")
    free = _env_value("GEMINI_API_KEY_FREE")
    key = (bool(paid), bool(free), repr(http_options))
    if key not in _shared:
        _shared[key] = GeminiClient(free_key=free, paid_key=paid, http_options=http_options)
    return _shared[key]


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 2 and sys.argv[1] == "--billing":
        _d = _load()
        _m = _d.setdefault("months", {}).setdefault(date.today().strftime("%Y-%m"), {})
        _m["untracked_czk"] = round(max(0.0, float(sys.argv[2]) - float(_m.get("paid_czk", 0.0))), 2)
        _save(_d)
        print(f"Mimo tracker (podle Google billingu): {_m['untracked_czk']:.2f} Kc")
    st = budget_state()
    print(f"Mesic {st['month']}: utraceno {st['spent_czk']:.2f} / {st['budget_czk']:.0f} Kc | dnes {st['today_czk']:.2f}"
          f" z {st['daily_czk']:.2f} Kc denniho limitu ({st['ratio'] * 100:.0f} %)")
    for r in _load().get("runs", [])[-10:]:
        print(f"- {datetime.fromtimestamp(r['time']).strftime('%m-%d %H:%M')} {r.get('label') or ''} "
              f"{(r.get('title') or '')[:45]}: zaplaceno {r['paid_czk']:.2f} Kc, ekvivalent {r['equiv_czk']:.2f} Kc")
