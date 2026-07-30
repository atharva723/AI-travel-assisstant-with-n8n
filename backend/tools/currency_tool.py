"""
backend/tools/currency_tool.py
────────────────────────────────
Live currency conversion via Frankfurter API.
  • Free, no API key required
  • European Central Bank rates, updated daily
  • Supports 33 currencies
  • Cached 1 hour (ECB updates rates once per business day)

API docs: https://www.frankfurter.app/docs
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from pydantic import BaseModel, Field, field_validator

from backend.tools.base import BaseTravelTool, ToolResult

# All currencies supported by Frankfurter / ECB
SUPPORTED_CURRENCIES = {
    "AUD", "BGN", "BRL", "CAD", "CHF", "CNY", "CZK", "DKK", "EUR",
    "GBP", "HKD", "HUF", "IDR", "ILS", "INR", "ISK", "JPY", "KRW",
    "MXN", "MYR", "NOK", "NZD", "PHP", "PLN", "RON", "SEK", "SGD",
    "THB", "TRY", "USD", "ZAR", "AED", "SAR",
}

# Currency → country / region label
CURRENCY_LABELS: dict[str, str] = {
    "USD": "US Dollar",      "EUR": "Euro",           "GBP": "British Pound",
    "JPY": "Japanese Yen",   "AUD": "Australian Dollar", "CAD": "Canadian Dollar",
    "CHF": "Swiss Franc",    "CNY": "Chinese Yuan",   "INR": "Indian Rupee",
    "SGD": "Singapore Dollar","THB": "Thai Baht",     "AED": "UAE Dirham",
    "MYR": "Malaysian Ringgit","IDR": "Indonesian Rupiah","KRW": "Korean Won",
    "BRL": "Brazilian Real", "MXN": "Mexican Peso",   "ZAR": "South African Rand",
    "SAR": "Saudi Riyal",    "HKD": "Hong Kong Dollar","NZD": "New Zealand Dollar",
    "SEK": "Swedish Krona",  "NOK": "Norwegian Krone","DKK": "Danish Krone",
    "PLN": "Polish Zloty",   "TRY": "Turkish Lira",
}

# Travel tip thresholds — what the conversion means for a traveller
def _travel_tip(from_cur: str, to_cur: str, rate: float) -> str:
    tips = {
        ("USD", "JPY"): f"¥{rate:,.0f} per dollar — Japan is affordable for US travellers right now.",
        ("USD", "INR"): f"₹{rate:,.0f} per dollar — excellent value for US travellers in India.",
        ("USD", "THB"): f"฿{rate:,.0f} per dollar — Thailand offers exceptional value.",
        ("EUR", "JPY"): f"¥{rate:,.0f} per euro — Japan remains affordable for European visitors.",
        ("GBP", "USD"): f"${rate:.2f} per pound — useful for US purchases.",
        ("INR", "USD"): f"1 dollar costs about ₹{1/rate:,.0f} — budget accordingly.",
    }
    return tips.get((from_cur, to_cur), "")


# ── Pydantic models ───────────────────────────────────────────────────────────

class CurrencyRequest(BaseModel):
    from_currency: str = Field(default="USD", description="Base currency code (e.g. USD)")
    to_currency: str = Field(default="JPY", description="Target currency code (e.g. JPY)")
    amount: float = Field(default=1.0, gt=0, le=10_000_000)

    @field_validator("from_currency", "to_currency", mode="before")
    @classmethod
    def upper_code(cls, v: str) -> str:
        return v.strip().upper()

    @field_validator("from_currency", "to_currency")
    @classmethod
    def valid_currency(cls, v: str) -> str:
        if v not in SUPPORTED_CURRENCIES:
            raise ValueError(
                f"Unsupported currency: {v!r}. Supported: {sorted(SUPPORTED_CURRENCIES)}"
            )
        return v


@dataclass
class ConversionResult:
    from_currency: str
    to_currency: str
    from_label: str
    to_label: str
    rate: float
    amount: float
    converted: float
    date: str                  # date of rate (ECB publishes once/business day)
    travel_tip: str
    all_rates: dict[str, float]  # full rate table from/to all currencies (for UI display)
    generated_at: str


# ── Tool ──────────────────────────────────────────────────────────────────────

class CurrencyTool(BaseTravelTool):
    tool_name   = "currency"
    source_name = "Frankfurter (ECB)"
    default_ttl = 3600  # 1 hour — ECB updates once per business day

    BASE_URL = "https://api.frankfurter.app"

    async def run(self, **kwargs) -> ToolResult:
        req = CurrencyRequest(**kwargs)
        return await self._fetch_conversion(req)

    async def _fetch_conversion(self, req: CurrencyRequest) -> ToolResult:
        # Same base currency → trivial
        if req.from_currency == req.to_currency:
            return ToolResult.success(
                data=ConversionResult(
                    from_currency=req.from_currency,
                    to_currency=req.to_currency,
                    from_label=CURRENCY_LABELS.get(req.from_currency, req.from_currency),
                    to_label=CURRENCY_LABELS.get(req.to_currency, req.to_currency),
                    rate=1.0,
                    amount=req.amount,
                    converted=req.amount,
                    date=datetime.now(timezone.utc).date().isoformat(),
                    travel_tip="Same currency — no conversion needed.",
                    all_rates={req.from_currency: 1.0},
                    generated_at=datetime.now(timezone.utc).isoformat(),
                ),
                source=self.source_name,
            )

        # Fetch latest rates FROM the base currency
        cache_key = f"currency:{req.from_currency}"
        raw, cached = await self._cached_get(
            f"{self.BASE_URL}/latest",
            params={"from": req.from_currency},
            cache_key=cache_key,
            ttl=self.default_ttl,
        )

        rates: dict[str, float] = raw.get("rates", {})

        if req.to_currency not in rates:
            # Frankfurter doesn't support EUR→EUR (base) but handles via cross rate
            # Try inverse
            cache_key2 = f"currency:{req.to_currency}"
            raw2, _ = await self._cached_get(
                f"{self.BASE_URL}/latest",
                params={"from": req.to_currency},
                cache_key=cache_key2,
                ttl=self.default_ttl,
            )
            inverse_rates = raw2.get("rates", {})
            if req.from_currency in inverse_rates:
                rate = round(1.0 / inverse_rates[req.from_currency], 6)
            else:
                return ToolResult.failure(
                    f"Cannot convert {req.from_currency} → {req.to_currency}",
                    self.source_name,
                )
        else:
            rate = rates[req.to_currency]

        converted = round(req.amount * rate, 2)
        ecb_date  = raw.get("date", datetime.now(timezone.utc).date().isoformat())

        # Build a useful sub-table of travel-relevant currencies
        travel_currencies = ["USD", "EUR", "GBP", "JPY", "AUD", "SGD", "THB", "AED", "INR", "CAD"]
        sub_rates = {c: round(rates[c], 4) for c in travel_currencies if c in rates}

        return ToolResult.success(
            data=ConversionResult(
                from_currency=req.from_currency,
                to_currency=req.to_currency,
                from_label=CURRENCY_LABELS.get(req.from_currency, req.from_currency),
                to_label=CURRENCY_LABELS.get(req.to_currency, req.to_currency),
                rate=round(rate, 4),
                amount=req.amount,
                converted=converted,
                date=ecb_date,
                travel_tip=_travel_tip(req.from_currency, req.to_currency, rate),
                all_rates=sub_rates,
                generated_at=datetime.now(timezone.utc).isoformat(),
            ),
            source=self.source_name,
            cached=cached,
        )