"""Published shared-model prices and the maximum exposure of one request."""
from dataclasses import dataclass
from fractions import Fraction
from math import ceil
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

CACHE_WRITE_LIFETIMES = ("5m", "30m", "1h", "12h")
CacheLifetime = Literal["5m", "30m", "1h", "12h"]


def _validate_precision(rate: int | float) -> int | float:
    if (Fraction(str(rate)) * 10).denominator != 1:
        raise ValueError("use up to four decimal places in USD per million tokens")
    return rate


Rate = Annotated[int | float, Field(ge=0, le=10_000_000), AfterValidator(_validate_precision)]
TokenLimit = Annotated[int, Field(gt=0, le=2_147_483_647)]


class TariffRates(BaseModel):
    """Nanodollars per token and an optional flat charge in nanodollars."""
    model_config = ConfigDict(extra="forbid", strict=True)
    input_rate: Rate
    cached_rate: Rate
    write_rate: Rate
    output_rate: Rate
    cache_write_rates: dict[CacheLifetime, Rate] = Field(default_factory=dict, exclude_if=lambda rates: not rates)
    request_fee_nano_usd: int = Field(default=0, ge=0, le=10_000_000_000_000, exclude_if=lambda fee: not fee)


class TariffTier(TariffRates):
    max_input_tokens: TokenLimit | None = Field(default=None, exclude_if=lambda limit: limit is None)
    max_output_tokens: TokenLimit | None = Field(default=None, exclude_if=lambda limit: limit is None)

    @model_validator(mode="after")
    def require_a_limit(self):
        if self.max_input_tokens is None and self.max_output_tokens is None:
            raise ValueError("each price tier needs an input or output token limit")
        return self


class ModelTariff(TariffRates):
    served_model: str | None = Field(default=None, min_length=1, max_length=200)
    context_tiers: list[TariffTier] = Field(default_factory=list, max_length=12, exclude_if=lambda tiers: not tiers)

    @model_validator(mode="after")
    def reject_unreachable_tiers(self):
        def includes(upper, lower):
            return upper is None or (lower is not None and upper >= lower)

        for index, tier in enumerate(self.context_tiers):
            if any(includes(earlier.max_input_tokens, tier.max_input_tokens)
                   and includes(earlier.max_output_tokens, tier.max_output_tokens)
                   for earlier in self.context_tiers[:index]):
                raise ValueError("a price tier is already covered by an earlier tier")
        return self


def rates_for(tariff, inputs, outputs):
    """Use the first inclusive match; the top-level rates cover the rest."""
    for tier in tariff.get("context_tiers", ()):
        input_limit = tier.get("max_input_tokens")
        output_limit = tier.get("max_output_tokens")
        if (input_limit is None or inputs <= input_limit) and (output_limit is None or outputs <= output_limit):
            return tier
    return tariff


def exact_rate(value):
    return Fraction(str(value))


def maximum_request_fee(tariff):
    prices = (*tariff.get("context_tiers", ()), tariff)
    return max(price.get("request_fee_nano_usd", 0) for price in prices)


@dataclass(frozen=True)
class OutputBand:
    start: int
    end: int
    input_and_fee: Fraction
    output_rate: Fraction
    request_fee: int


@dataclass(frozen=True)
class ReservationPrice:
    bands: tuple[OutputBand, ...]
    input_counted: bool

    @property
    def minimum_output(self):
        return min(16, self.bands[-1].end)

    @property
    def minimum(self):
        # Token charges depend on cache and the actual response. Only the
        # fixed fees for reachable tiers require guaranteed coverage.
        return max(1, max(band.request_fee for band in self.bands))

    def affordable(self, funds):
        if not self.input_counted:
            band = self.bands[0]
            # Admission already covers the fixed fee. Uncounted token costs
            # can still exceed this output provision.
            hold = max(1, ceil(band.input_and_fee + band.end * band.output_rate))
            return band.end, min(funds, hold)

        allowed, hold = 0, 0
        for band in self.bands:
            remaining = funds - band.input_and_fee
            if remaining < 0:
                break
            end = min(band.end, remaining // band.output_rate) if band.output_rate else band.end
            if end < band.start:
                break
            allowed = end
            hold = max(hold, ceil(band.input_and_fee + end * band.output_rate))
            if end < band.end:
                break
        if allowed < self.minimum_output:
            # Permit the last funded request when the token estimate cannot
            # cover a usable response. Reserve the remaining balance until
            # actual usage settles, just as for uncounted inputs.
            return self.bands[-1].end, funds
        return allowed, hold


def reservation_price(tariff, inputs, maximum):
    tiers = tariff.get("context_tiers", ())
    if inputs is None:
        prices = (*tiers, tariff)
        fee = maximum_request_fee(tariff)
        band = OutputBand(0, maximum, exact_rate(fee),
                          max(exact_rate(r["output_rate"]) for r in prices), fee)
        return ReservationPrice((band,), input_counted=False)

    starts = sorted({0, *(limit + 1 for tier in tiers
                         if (limit := tier.get("max_output_tokens")) is not None and limit < maximum)})
    bands = []
    for start, stop in zip(starts, [*starts[1:], maximum + 1]):
        prices = rates_for(tariff, inputs, start)
        highest_input = max(prices["input_rate"], prices["cached_rate"], prices["write_rate"],
                            *prices.get("cache_write_rates", {}).values())
        fee = prices.get("request_fee_nano_usd", 0)
        input_and_fee = inputs * exact_rate(highest_input) + fee
        bands.append(OutputBand(start, stop - 1, input_and_fee, exact_rate(prices["output_rate"]), fee))
    return ReservationPrice(tuple(bands), input_counted=True)
