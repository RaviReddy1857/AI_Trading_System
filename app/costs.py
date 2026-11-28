"""ICICI Direct trading costs: brokerage, STT, NSE transaction charge, SEBI fee, IPFT, stamp
duty, GST and the depository charge, for intraday equity, delivery equity and options, plus
slippage.

All rates come from config.yaml -> costs (each with its source and effective date). A rate left
empty (value: null) makes any calculation that needs it raise MissingCostRates, naming every
missing rate. Nothing here guesses a rate.

Arithmetic uses Decimal. Each charge is computed per leg on that leg's turnover and rounded to
the paise (half up); GST is computed on the rounded charges it applies to. Contract notes may
round some items differently (for example per order); compare with a real note before trusting
the paise.
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from .config import OPTION_SCHEDULED_CHARGES, Costs, EquityRates, OptionRates, Rate

SEGMENTS = ("intraday_equity", "delivery_equity", "options")
PAISE = Decimal("0.01")
HUNDRED = Decimal(100)


class MissingCostRates(RuntimeError):
    """Raised when a backtest needs a rate that is empty in config.yaml."""


def money(x) -> Decimal:
    return Decimal(str(x)).quantize(PAISE, rounding=ROUND_HALF_UP)


def _pct(rate: Rate) -> Decimal:
    return Decimal(str(rate.value)) / HUNDRED


def _pv(value: float) -> Decimal:
    return Decimal(str(value)) / HUNDRED


@dataclass
class CostBreakdown:
    """Charges for one round trip, in rupees (Decimal, paise)."""
    brokerage: Decimal = Decimal("0.00")
    stt: Decimal = Decimal("0.00")
    exchange_txn: Decimal = Decimal("0.00")
    sebi_fee: Decimal = Decimal("0.00")
    ipft: Decimal = Decimal("0.00")
    stamp_duty: Decimal = Decimal("0.00")
    dp_charge: Decimal = Decimal("0.00")
    gst: Decimal = Decimal("0.00")
    lines: list[str] = field(default_factory=list)

    @property
    def total(self) -> Decimal:
        return (self.brokerage + self.stt + self.exchange_txn + self.sebi_fee + self.ipft
                + self.stamp_duty + self.dp_charge + self.gst)

    def as_dict(self) -> dict[str, float]:
        keys = ("brokerage", "stt", "exchange_txn", "sebi_fee", "ipft", "stamp_duty", "dp_charge", "gst")
        return {**{k: float(getattr(self, k)) for k in keys}, "total": float(self.total)}


class CostModel:
    def __init__(self, costs: Costs | None):
        if costs is None:
            raise MissingCostRates("config.yaml has no 'costs' section; backtests cannot run without costs")
        self.c = costs

    @property
    def label(self) -> str:
        return "verified against a contract note" if self.c.verified_against_contract_note else self.c.label

    def info(self) -> dict:
        return {"label": self.label, "plan": self.c.plan, "compiled_on": self.c.compiled_on,
                "verified_against_contract_note": self.c.verified_against_contract_note,
                "slippage_pct": self.c.slippage_pct.model_dump(),
                "option_statutory_charges": "by date (costs.options_schedule)" if self.c.options_schedule is not None
                else "current rates (costs.options) on every date",
                "option_brokerage": f"the user's current plan ({self.c.plan}) on every date, not a historical rate"}

    # ---- dated option rates (backtests) ----
    def option_rate(self, name: str, on: date | None) -> Decimal | None:
        """The % rate (as a fraction) of a statutory option charge in force on `on`; `on` None = the current rate.
        None when the schedule has no rate in force that day."""
        sch = self.c.options_schedule
        if on is None or sch is None or name not in OPTION_SCHEDULED_CHARGES:
            return _pct(getattr(self.c.options, name))
        rows = getattr(sch, name)
        i = bisect.bisect_right([r.from_date for r in rows], on)
        return None if i == 0 else _pv(rows[i - 1].value)

    def options_missing_on(self, on: date) -> list[str]:
        """The statutory option charges with no rate in force on `on` (empty: every charge is known)."""
        if self.c.options_schedule is None:
            return []
        return [n for n in OPTION_SCHEDULED_CHARGES if self.option_rate(n, on) is None]

    def on(self, d: date) -> "CostsOn":
        """This model with every option charge priced at the rates in force on d (both sides)."""
        return CostsOn(self, d)

    # ---- completeness ----
    def missing(self, segment: str) -> list[str]:
        """Names of empty rates needed for a segment (plus GST)."""
        if segment not in SEGMENTS:
            raise ValueError(f"unknown cost segment {segment}")
        out = [] if self.c.gst_pct.value is not None else ["costs.gst_pct"]
        rates: EquityRates | OptionRates = getattr(self.c, segment)
        for name, rate in rates:
            if rate is None:
                if name == "dp_charge_per_sell_inr" and segment == "delivery_equity":
                    out.append(f"costs.{segment}.{name}")
                continue
            if rate.value is None:
                out.append(f"costs.{segment}.{name}")
        return out

    def require(self, *segments: str) -> None:
        """Fail loudly, naming every empty rate the given segments need."""
        missing = [m for s in segments for m in self.missing(s)]
        if missing:
            raise MissingCostRates(
                "Cannot run: these cost rates are empty in config.yaml: " + ", ".join(missing)
                + ". Fill them from your ICICI contract note (costs section).")

    # ---- slippage ----
    def slip_pct(self, segment: str) -> Decimal:
        return Decimal(str(getattr(self.c.slippage_pct, segment))) / HUNDRED

    def fill_price(self, segment: str, price: float, side: str) -> Decimal:
        """Price after adverse slippage: buys fill higher, sells lower. Rounded to the paise."""
        s = self.slip_pct(segment)
        p = Decimal(str(price))
        return money(p * (1 + s) if side == "BUY" else p * (1 - s))

    def round_trip_pct(self, segment: str, position_value: float) -> float:
        """Estimated cost of one equity round trip as a % of price: charges on buying and selling
        `position_value` at the same price, plus adverse slippage on both sides."""
        if not (position_value > 0):
            raise ValueError("position_value must be positive")
        v = money(position_value)
        charges = self.equity(segment, v, v).total
        return float(charges / v * HUNDRED + 2 * self.slip_pct(segment) * HUNDRED)

    # ---- charges ----
    def _gst(self, b: CostBreakdown) -> Decimal:
        base = Decimal(0)
        for item in self.c.gst_on:
            base += getattr(b, item)
        return money(base * _pct(self.c.gst_pct))

    def equity(self, segment: str, buy_value, sell_value) -> CostBreakdown:
        """Round-trip charges for one cash-equity trade with the given buy and sell turnover."""
        if segment not in ("intraday_equity", "delivery_equity"):
            raise ValueError(f"not an equity segment: {segment}")
        self.require(segment)
        r: EquityRates = getattr(self.c, segment)
        buy, sell = Decimal(str(buy_value)), Decimal(str(sell_value))
        b = CostBreakdown()
        b.brokerage = money(buy * _pct(r.brokerage_pct)) + money(sell * _pct(r.brokerage_pct))
        b.stt = money(buy * _pct(r.stt_buy_pct)) + money(sell * _pct(r.stt_sell_pct))
        b.exchange_txn = money(buy * _pct(r.exchange_txn_pct)) + money(sell * _pct(r.exchange_txn_pct))
        b.sebi_fee = money(buy * _pct(r.sebi_fee_pct)) + money(sell * _pct(r.sebi_fee_pct))
        b.ipft = money(buy * _pct(r.ipft_pct)) + money(sell * _pct(r.ipft_pct))
        b.stamp_duty = money(buy * _pct(r.stamp_duty_buy_pct))
        if segment == "delivery_equity" and r.dp_charge_per_sell_inr is not None and sell > 0:
            b.dp_charge = money(r.dp_charge_per_sell_inr.value)
        b.gst = self._gst(b)
        return b

    def options(self, lots_per_leg: int, buy_premium_value, sell_premium_value,
                buy_on: date | None = None, sell_on: date | None = None) -> CostBreakdown:
        """Round-trip charges for an option position (one buy leg and one sell leg of `lots_per_leg`).
        `buy_on` / `sell_on` (backtests): the day of the buy and of the sale; each statutory charge on a side is
        priced at the rate in force that day (costs.options_schedule). None = today's rates. Brokerage is the
        user's plan on every date. A day without a known rate raises MissingCostRates, naming it."""
        self.require("options")
        r: OptionRates = self.c.options

        def rate(name: str, on: date | None) -> Decimal:
            x = self.option_rate(name, on)
            if x is None:
                raise MissingCostRates(f"costs.options_schedule.{name} has no rate in force on {on}")
            return x

        buy, sell = Decimal(str(buy_premium_value)), Decimal(str(sell_premium_value))
        b = CostBreakdown()
        b.brokerage = money(Decimal(str(r.brokerage_per_lot_inr.value)) * lots_per_leg * 2)
        b.stt = money(sell * rate("stt_sell_premium_pct", sell_on))
        b.exchange_txn = (money(buy * rate("exchange_txn_premium_pct", buy_on))
                          + money(sell * rate("exchange_txn_premium_pct", sell_on)))
        b.sebi_fee = money(buy * rate("sebi_fee_pct", buy_on)) + money(sell * rate("sebi_fee_pct", sell_on))
        b.ipft = money(buy * rate("ipft_pct", buy_on)) + money(sell * rate("ipft_pct", sell_on))
        b.stamp_duty = money(buy * rate("stamp_duty_buy_pct", buy_on))
        b.gst = self._gst(b)
        return b


class CostsOn:
    """A CostModel seen on one day: option charges use the rates in force on that day for both sides unless a
    caller names the days itself. Everything else (equity charges, slippage, labels) is the model's own."""

    def __init__(self, model: CostModel, d: date):
        self._m, self.day = model, d

    def __getattr__(self, name):
        return getattr(self._m, name)

    def options(self, lots_per_leg: int, buy_premium_value, sell_premium_value,
                buy_on: date | None = None, sell_on: date | None = None) -> CostBreakdown:
        return self._m.options(lots_per_leg, buy_premium_value, sell_premium_value,
                               buy_on or self.day, sell_on or self.day)
