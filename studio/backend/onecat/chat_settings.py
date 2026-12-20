# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Distinguish an explicit output cap from the old browser's default 1024."""


def normalize(settings):
    result = dict(settings or {})
    if result.get("thinking_effort") not in {None, "low", "medium", "high", "xhigh", "max"}:
        raise ValueError("Unknown thinking strength")
    budget = result.get("thinking_token_budget")
    if budget is not None:
        if isinstance(budget, bool) or not isinstance(budget, int) or budget < 1:
            raise ValueError("Thinking token budget must be a positive integer")
        result["thinking_token_budget"] = budget
    if result.get("sampling_mode") not in {None, "auto", "custom"}:
        raise ValueError("Unknown sampling mode")
    limit = result.get("max_tokens")
    mode = result.get("max_tokens_mode")
    if mode not in {None, "auto", "manual"}:
        raise ValueError("Unknown output length mode")
    if mode == "auto" or limit is None or (mode is None and limit == 1024):
        result.update(max_tokens=None, max_tokens_mode="auto")
    else:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("Maximum generated tokens must be a positive integer")
        result.update(max_tokens=limit, max_tokens_mode="manual")
    return result
