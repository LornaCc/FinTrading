"""Small explicit fallback catalog; prices are always fetched, never stored here."""

import re


US_MARKET_IDS = {"NASDAQ": "105", "NYSE": "106", "AMEX": "107"}
US_SYMBOL = re.compile(r"[A-Z][A-Z0-9]{0,9}(?:\.[A-Z]{1,2})?")

CATALOG = [
    ("stock", "600519", "SH", "贵州茅台", ("茅台", "贵州茅台")),
    ("stock", "300750", "SZ", "宁德时代", ("宁德", "宁德时代")),
    ("stock", "000001", "SZ", "平安银行", ("平安银行",)),
    ("index", "000001", "SH", "上证指数", ("上证", "上证指数", "上证综指")),
    ("index", "000300", "SH", "沪深300", ("沪深300", "沪深300指数")),
    ("index", "399001", "SZ", "深证成指", ("深证成指", "深成指")),
    ("index", "399006", "SZ", "创业板指", ("创业板指", "创业板指数")),
    ("etf", "510300", "SH", "沪深300ETF华泰柏瑞", ("华泰柏瑞沪深300ETF", "沪深300ETF华泰柏瑞")),
    ("etf", "510050", "SH", "上证50ETF华夏", ("华夏上证50ETF", "上证50ETF")),
    ("etf", "159992", "SZ", "创新药ETF银华", ("银华创新药ETF", "创新药ETF银华")),
    ("etf", "515120", "SH", "创新药ETF广发", ("广发创新药ETF", "创新药ETF广发")),
    ("etf", "562500", "SH", "机器人ETF华夏", ("华夏机器人ETF", "机器人ETF华夏")),
    ("etf", "159530", "SZ", "机器人ETF易方达", ("易方达机器人ETF", "机器人ETF易方达")),
    ("index", "980022", "SZ", "国证机器人产业指数", ("国证机器人产业", "国证机器人产业指数", "机器人产业")),
    ("fund", "000001", "OF", "华夏成长混合", ("华夏成长", "华夏成长混合")),
    ("fund", "110020", "OF", "易方达沪深300ETF联接A", ("易方达沪深300ETF联接A",)),
]


def instrument(asset_type, code, exchange, name, source_url, *, market="CN"):
    return {"instrument_id": f"{market.lower()}:{asset_type}:{code}.{exchange}", "name": name,
            "code": code, "asset_type": asset_type, "market": market, "exchange": exchange,
            "source_url": source_url}


def fallback_catalog():
    result = {}
    for kind, code, exchange, name, aliases in CATALOG:
        url = (f"https://fund.eastmoney.com/{code}.html" if kind == "fund"
               else f"https://gu.qq.com/{exchange.lower()}{code}")
        row = instrument(kind, code, exchange, name, url)
        row["aliases"] = aliases
        result[row["instrument_id"]] = row
    return result
