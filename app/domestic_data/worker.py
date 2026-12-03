"""Private one-operation SDK worker. No HTTP requests happen on module import.

Signatures verified against official AKShare stock/fund documentation and BaoStock
Python API documentation. This file is our adapter, not copied SDK source.
https://akshare.akfamily.xyz/data/stock/stock.html
https://akshare.akfamily.xyz/data/fund/fund_public.html
https://www.baostock.com/mainContent?file=stockKData.md
"""
import contextlib
from datetime import date, datetime
import json
import math
import os
from pathlib import Path
import sys


def json_safe(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    # numpy scalars and pandas timestamps without importing them in the parent.
    if hasattr(value, "item"):
        try:
            return json_safe(value.item())
        except (TypeError, ValueError):
            return None
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except (TypeError, ValueError):
            return None
    return None


def run(request):
    operation, code = request["operation"], request["code"]
    if operation == "baostock_history":
        if request["exchange"] not in {"SH", "SZ"}:
            return {"ok": False, "error_code": "unsupported_market"}
        import baostock as bs
        logged_in = False
        try:
            login = bs.login()
            if login.error_code != "0":
                raise RuntimeError("baostock login failed")
            logged_in = True
            fields = "date,code,open,high,low,close,volume,amount,adjustflag"
            result = bs.query_history_k_data_plus(
                request["exchange"].lower() + "." + code, fields,
                start_date=request["start_date"], end_date=request["end_date"],
                frequency="d", adjustflag={"none": "3", "qfq": "2", "hfq": "1"}[request["adjust"]],
            )
            if result.error_code != "0":
                raise RuntimeError("baostock history failed")
            rows = []
            while result.next():
                rows.append(dict(zip(result.fields, result.get_row_data())))
            if result.error_code != "0":
                raise RuntimeError("baostock iteration failed")
            payload = {"rows": rows, "provider": "baostock", "adjust": request["adjust"]}
        finally:
            if logged_in:
                bs.logout()
        return {"ok": True, "result": payload}

    import akshare as ak
    financial = {"income": "stock_profit_sheet_by_report_em",
                 "balance": "stock_balance_sheet_by_report_em",
                 "cashflow": "stock_cash_flow_sheet_by_report_em"}
    if operation in financial:
        frame = getattr(ak, financial[operation])(symbol=request["exchange"] + code)
    elif operation == "akshare_history":
        frame = ak.stock_zh_a_hist(
            symbol=code, period="daily", start_date=request["start_date"].replace("-", ""),
            end_date=request["end_date"].replace("-", ""),
            adjust={"none": "", "qfq": "qfq", "hfq": "hfq"}[request["adjust"]],
        )
    elif operation == "fund_profile":
        frame = ak.fund_name_em()
        if "基金代码" not in frame.columns:
            raise ValueError("missing fund identity")
        # Keep every original field for the requested code; don't return the full catalogue.
        frame = frame[frame["基金代码"].astype(str).str.zfill(6) == code]
    elif operation == "fund_nav":
        if request.get("indicator") not in {"单位净值走势", "累计净值走势"}:
            raise ValueError("unsupported NAV indicator")
        frame = ak.fund_open_fund_info_em(symbol=code, indicator=request["indicator"])
    elif operation == "fund_holdings":
        frame = ak.fund_portfolio_hold_em(symbol=code, date=request["year"])
    elif operation == "fund_fees":
        if request.get("indicator") not in {"运作费用", "申购费率（前端）", "赎回费率", "赎回费率（前端）", "赎回费率（后端）"}:
            raise ValueError("unsupported fee indicator")
        try:
            frame = ak.fund_fee_em(symbol=code, indicator=request["indicator"])
        except KeyError as exc:
            # The installed SDK indexes its h4 table map by exact indicator.
            # Only absence of that table is no_data; other missing columns are
            # schema errors and must not trigger a differently labelled query.
            if exc.args == (request["indicator"],):
                return {"ok": False, "error_code": "no_data"}
            raise
    else:
        raise ValueError("unsupported SDK operation")
    return {"ok": True, "result": {"rows": json_safe(frame.to_dict(orient="records")),
                                   "provider": "akshare_eastmoney",
                                   "adjust": request.get("adjust", "none")}}


def main():
    # SDK print/progress output never shares the result-file protocol.
    try:
        request = json.loads(sys.stdin.buffer.read(65537))
        with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            result = run(request)
    except ImportError:
        result = {"ok": False, "error_code": "dependency_missing"}
    except (KeyError, ValueError, TypeError):
        result = {"ok": False, "error_code": "invalid_response"}
    except Exception:
        result = {"ok": False, "error_code": "provider_error"}
    Path(sys.argv[1]).write_text(json.dumps(result, ensure_ascii=False, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
