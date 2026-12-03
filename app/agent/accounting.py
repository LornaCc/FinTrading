"""按配置价目与 API 实报 usage 估算费用，不把估算当服务商账单。"""
from decimal import Decimal

from ..db import utcnow_iso


def pricing_snapshot(settings) -> dict | None:
    if settings.input_price_per_million is None or settings.output_price_per_million is None:
        return None
    return {
        "provider": settings.model_provider,
        "model": settings.model_name,
        "input_per_million": settings.input_price_per_million,
        "cached_input_per_million": settings.cached_input_price_per_million,
        "output_per_million": settings.output_price_per_million,
        "currency": settings.price_currency,
        "note": settings.price_note,
        "captured_at": utcnow_iso(),
    }


def _tokens(value) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def account_usage(usage: dict, snapshot: dict | None) -> dict:
    """保留缺失与零的区别。DeepSeek 的缓存分类影响实际价格，缺失时不给金额。"""
    prompt = _tokens(usage.get("prompt_tokens"))
    completion = _tokens(usage.get("completion_tokens"))
    hit = _tokens(usage.get("prompt_cache_hit_tokens"))
    miss = _tokens(usage.get("prompt_cache_miss_tokens"))
    details = usage.get("prompt_tokens_details")
    if hit is None and isinstance(details, dict):
        hit = _tokens(details.get("cached_tokens"))
    if prompt is not None:
        if hit is not None and miss is None:
            miss = prompt - hit
        elif miss is not None and hit is None:
            hit = prompt - miss
    result = {"prompt_tokens": prompt or 0, "completion_tokens": completion or 0,
              "cache_hit_tokens": hit, "cache_miss_tokens": miss,
              "estimated_cost": None, "currency": snapshot["currency"] if snapshot else None}
    if snapshot is None:
        result["note"] = "未配置完整价目，不生成费用数字"
        return result
    if prompt is None or completion is None:
        result["note"] = "API 未返回完整 token 用量，费用未知"
        return result
    if hit is None and miss is None:
        if snapshot["provider"] == "deepseek":
            result["note"] = "API 未返回缓存命中/未命中用量，费用未知"
            return result
        hit, miss = 0, prompt
    if hit is None or miss is None or min(hit, miss) < 0 or hit + miss != prompt:
        result["note"] = "API 缓存用量与输入 token 数不一致，费用未知"
        return result
    cached_price = snapshot["cached_input_per_million"]
    if hit and cached_price is None:
        result["note"] = "有缓存命中但未配置缓存价，费用未知"
        return result
    total = (Decimal(miss) * Decimal(str(snapshot["input_per_million"]))
             + Decimal(hit) * Decimal(str(cached_price or 0))
             + Decimal(completion) * Decimal(str(snapshot["output_per_million"])))
    result["estimated_cost"] = float(total / Decimal(1_000_000))
    result["note"] = "按本任务价目快照和已返回 usage 估算；以服务商账单为准"
    return result
