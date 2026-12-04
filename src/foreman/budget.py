"""Work-token and all-model dollar accounting over a run's attempt history."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, NamedTuple

from foreman.config import ConfigError, ModelSpec
from foreman.stage_output import AttemptRecord, AttemptUsageRecord
from foreman.usd import BudgetUsd


class ModelRates(NamedTuple):
    input: Decimal
    cache_read: Decimal
    cache_creation: Decimal
    output: Decimal


# USD per million tokens, keyed by the base model ID.
MODEL_RATES = {
    "gpt-6.2-sol": ModelRates(
        Decimal("2"), Decimal(".10"), Decimal("2.50"), Decimal("10")
    ),
    "gpt-6.1-sol": ModelRates(
        Decimal("2"), Decimal(".10"), Decimal("2.50"), Decimal("10")
    ),
    "gpt-6.1-terra": ModelRates(
        Decimal("1"), Decimal(".05"), Decimal("1.25"), Decimal("5")
    ),
    "gemini-4-neon": ModelRates(
        Decimal("3"), Decimal(".15"), Decimal("3"), Decimal("15")
    ),
    "gemini-4-carbon": ModelRates(
        Decimal("4"), Decimal(".40"), Decimal("4"), Decimal("20")
    ),
    "claude-opus-5-5": ModelRates(
        Decimal("4"), Decimal(".20"), Decimal("5"), Decimal("20")
    ),
    "claude-sonnet-5-5": ModelRates(
        Decimal("2"), Decimal(".10"), Decimal("2.50"), Decimal("10")
    ),
    "grok-4.7": ModelRates(Decimal("2"), Decimal(".50"), Decimal("2"), Decimal("6")),
}


@dataclass(frozen=True)
class Remaining:
    usd: Decimal


@dataclass(frozen=True)
class Exhausted:
    pass


@dataclass(frozen=True)
class CostUnknown:
    pass


def usage_cost_usd(
    model: str | None, usage: AttemptUsageRecord | None
) -> Decimal | None:
    """Use native dollars when available, or price all four canonical token buckets."""
    if usage is None:
        return None
    if usage["cost_usd"] is not None:
        return Decimal(repr(usage["cost_usd"]))
    cache_read, cache_creation = usage["cache_read"], usage["cache_creation"]
    if model is None or cache_read is None or cache_creation is None:
        return None
    try:
        rates = MODEL_RATES.get(ModelSpec.parse(model).model_id)
    except ConfigError:
        return None
    if rates is None:
        return None
    return (
        usage["input"] * rates.input
        + cache_read * rates.cache_read
        + cache_creation * rates.cache_creation
        + usage["output"] * rates.output
    ) / 1_000_000


def attempt_cost_usd(attempt: AttemptRecord) -> Decimal | None:
    if "dollar_charge" in attempt:
        return Decimal(attempt["dollar_charge"])
    if attempt["outcome"] == "cli_missing":
        return Decimal(0)
    return usage_cost_usd(attempt["model"], attempt["usage"])


def total_spend(attempts: Sequence[AttemptRecord]) -> Decimal | None:
    spent = Decimal(0)
    for attempt in attempts:
        if (cost := attempt_cost_usd(attempt)) is None:
            return None
        spent += cost
    return spent


def dollar_admission(
    limit: BudgetUsd, attempts: Sequence[AttemptRecord]
) -> Remaining | Exhausted | CostUnknown:
    spent = total_spend(attempts)
    if spent is None:
        return CostUnknown()
    remaining = limit.amount - spent
    return Remaining(remaining) if remaining > 0 else Exhausted()


def cut_off(attempts: Sequence[AttemptRecord], stage: str) -> bool:
    """Whether the stage's last call was sent and cut off with no result, and charged so. Its edits are that attempt's own, so a
    checkout on the owned branch at the attempt's parent holds them, and the call made again continues on them (dispatch)."""
    return bool(attempts) and (attempts[-1]["stage"], attempts[-1]["outcome"]) == (
        stage,
        "interrupted",
    )


def work_tokens(attempts: Sequence[AttemptRecord]) -> int | None:
    """Charge canonical fresh input, cache creation and output once."""
    total = 0
    for attempt in attempts:
        if attempt["outcome"] == "cli_missing":
            continue
        if "work_charge" in attempt:
            total += attempt["work_charge"]
            continue
        usage = attempt["usage"]
        if usage is None or usage["cache_creation"] is None:
            return None
        total += usage["input"] + usage["cache_creation"] + usage["output"]
    return total


@dataclass(frozen=True)
class TokenSummary:
    known: int
    unknown: int
    buckets: dict[str, tuple[int, int]]
    charged: int


def token_summary(attempts: Sequence[AttemptRecord]) -> TokenSummary:
    charged = [a for a in attempts if a["outcome"] != "cli_missing"]
    buckets: dict[str, tuple[int, int]] = {}
    bucket: Literal["input", "output", "cache_read", "cache_creation"]
    for bucket in ("input", "output", "cache_read", "cache_creation"):
        values = [
            value
            for a in charged
            if (u := a["usage"]) is not None and (value := u[bucket]) is not None
        ]
        buckets[bucket] = (sum(values), len(values))
    return TokenSummary(
        sum(buckets[b][0] for b in ("input", "output", "cache_creation")),
        sum("work_charge" in a or work_tokens([a]) is None for a in charged),
        buckets,
        len(charged),
    )


def dollar_detail(limit: str, attempts: Sequence[AttemptRecord]) -> str:
    spend = total_spend(attempts)
    return (
        f"Run spend: ${format(spend.normalize(), 'f')}."
        if spend is not None
        else "Run spend: unknown."
    ) + f" Dollar allowance: ${limit}. Set by FOREMAN_MAX_BUDGET_USD."


def budget_stop(cap: int, limit: str, attempts: Sequence[AttemptRecord]) -> str | None:
    """Why no allowance remains for another paid attempt, or None while one does."""
    last = attempts[-1] if attempts else None
    note = (last.get("detail") or "") if last else ""
    charged = f" {note}" if note.startswith("usage_unknown") else ""
    if (work := work_tokens(attempts)) is None:
        return "usage_unknown: A launched attempt has unknown work usage; the work cap cannot be enforced. Set by FOREMAN_MAX_TOKENS."
    dollars = dollar_admission(BudgetUsd(Decimal(limit)), attempts)
    if work >= cap and last is not None:
        spent = (
            f"was charged the remaining allowance of {last['work_charge']} work tokens"
            if "work_charge" in last
            else f"used {work_tokens([last])} work tokens. Measured work overshoot: {work - cap}"
        )
        dollar_cap = (
            f" {dollar_detail(limit, attempts)}"
            if isinstance(dollars, Exhausted)
            else ""
        )
        return (
            f"Run used {work} work tokens; cap is {cap}. Last attempt: {last['stage']} {last['model']} {spent}. "
            f"An in-flight attempt can overshoot the cap.{charged} Set by FOREMAN_MAX_TOKENS.{dollar_cap}"
        )
    match dollars:
        case CostUnknown():
            return (
                "usage_unknown: An attempt has an unknown dollar cost. The allowance cannot be enforced. "
                + dollar_detail(limit, attempts)
            )
        case Exhausted():
            return dollar_detail(limit, attempts) + charged
        case _:
            return None


def estimated_figures(attempts: Sequence[AttemptRecord]) -> list[str]:
    return [
        figure
        for key, figure in (
            ("work_charge", "work tokens"),
            ("dollar_charge", "dollars"),
        )
        if any(key in attempt for attempt in attempts)
    ]


def estimate_status(cap: int, limit: str, attempts: Sequence[AttemptRecord]) -> str:
    if not (figures := estimated_figures(attempts)):
        return ""
    names = " and ".join(figures)
    reached: list[str] = []
    if (work := work_tokens(attempts)) is not None and work >= cap:
        reached.append("FOREMAN_MAX_TOKENS")
    if isinstance(dollar_admission(BudgetUsd(Decimal(limit)), attempts), Exhausted):
        reached.append("FOREMAN_MAX_BUDGET_USD")
    caps = f" Reached {' and '.join(reached)}." if reached else ""
    return f"Usage unknown. Charged the saved allowance for {names}.{caps}"


def reservation_with_known_charges(
    cap: int, limit: str, attempts: Sequence[AttemptRecord], detail: str
) -> bool:
    """A reservation halt can renew only when the active budget has measured charges."""
    return (
        bool(attempts)
        and detail == budget_stop(cap, limit, attempts)
        and all(
            "work_charge" not in attempt
            and "dollar_charge" not in attempt
            and attempt["outcome"] not in {"interrupted", "budget_exhausted"}
            for attempt in attempts
        )
        and work_tokens(attempts) is not None
        and total_spend(attempts) is not None
    )
