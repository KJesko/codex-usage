"""Explicit pricing; an unknown model is never represented as free."""
import json
import re
from pathlib import Path

CATALOG = json.loads(Path(__file__).with_name("prices.json").read_text(encoding="utf-8"))
COMPONENTS = (("input", "uncached"), ("cached", "cached"), ("write", "write"), ("output", "output"))


def price_for(model, overrides=None, catalog=None):
    catalog = catalog or CATALOG
    overrides = overrides or {}
    if model in overrides:
        return overrides[model]
    prices = catalog["models"]
    name = catalog["aliases"].get(model, model)
    # An exact published rate supersedes a fallback alias; custom rates still win.
    if name in overrides:
        return overrides[name]
    if model in prices:
        return prices[model]
    if name not in prices:
        name = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", name)
    return overrides.get(name, prices.get(name))


def _event_rate(event, rate):
    """Resolve long-context prices and require only rates the event actually uses."""
    if rate is None:
        return None, False
    long = bool(rate.get("long_context") and event["context_input"] > rate["long_context"])
    if long and rate.get("long_rates"):
        rate = {**rate, **rate["long_rates"]}
    if any(event[count] and rate.get(key) is None for key, count in COMPONENTS):
        return None, long
    return rate, long


def price_coverage(events, overrides, catalog):
    """Resolve each model once across all history, including events hidden by filters."""
    rates, missing, partial = {}, set(), set()
    for event in events:
        model = event["model"]
        if model not in rates:
            rate = rates[model] = price_for(model, overrides, catalog)
            if rate is None:
                missing.add(model)
            elif rate.get("long_rates") or any(rate.get(key) is None for key, _ in COMPONENTS):
                # Only incomplete or tiered rates can depend on the event's token mix.
                partial.add(model)
        if model in partial and _event_rate(event, rates[model])[0] is None:
            missing.add(model)
            partial.remove(model)
    return rates, missing


def estimate(event, overrides=None, catalog=None):
    """Current Standard API equivalent, regardless of Codex subscription/tier.

    Cached reads and writes are subsets of input; reasoning is part of output.
    Long-context thresholds apply per observed request, never to session totals.
    """
    return estimate_at_rate(event, price_for(event["model"], overrides, catalog))


def estimate_at_rate(event, model_rate):
    rate, long = _event_rate(event, model_rate)
    if rate is None:
        return {"cost": None, "input_cost": None, "cached_cost": None,
                "write_cost": None, "output_cost": None, "cache_savings": None}
    im, om = (2, 1.5) if long and not model_rate.get("long_rates") else (1, 1)
    parts = {
        "input_cost": event["uncached"] * (rate["input"] or 0) * im / 1e6,
        "cached_cost": event["cached"] * (rate["cached"] or 0) * im / 1e6,
        "write_cost": event["write"] * (rate["write"] or 0) * im / 1e6,
        "output_cost": event["output"] * (rate["output"] or 0) * om / 1e6,
    }
    return {**parts, "cost": sum(parts.values()), "long_context": long,
            "cache_savings": event["cached"] * ((rate["input"] or 0) - (rate["cached"] or 0)) * im / 1e6}
