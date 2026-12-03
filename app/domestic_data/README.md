# Optional domestic data service

`DomesticDataService(settings, deadline=None, on_event=None, backend=None, request_budget=None)`
has `capability()` and `query(dataset, code, start_date=None, end_date=None,
adjust='none', limit=60, cutoff_date=None)`. Importing it does not import an SDK.
Enable with `settings.domestic_data_enabled`; install `requirements-data.txt` in
the app Python environment. No Tushare client, token or paid API is used.

The injected offline backend implements `fetch(request, timeout)`, returning
`{rows: list[dict], provider: 'akshare_eastmoney' | 'baostock', adjust: 'none'|'qfq'|'hfq'}`.
`request.operation` selects a single fixed SDK query. Only the production backend
executes SDK code, in a child process with a hard timeout and process-group kill.
SDK stdout/stderr are discarded; a private result file carries bounded JSON.

| Dataset | Actual interface | Limitation |
| --- | --- | --- |
| income / balance / cashflow | AKShare `stock_profit_sheet_by_report_em`, `stock_balance_sheet_by_report_em`, `stock_cash_flow_sheet_by_report_em` | Current upstream statements; original and revised point-in-time versions not guaranteed |
| price_history | BaoStock `query_history_k_data_plus`, whole-query AKShare `stock_zh_a_hist` fallback | Daily A-share stocks; requested adjustment preserved, providers never spliced |
| fund_profile | AKShare `fund_name_em` | Name and type catalogue, not a complete fund prospectus |
| fund_nav | `fund_name_em` verification and `fund_open_fund_info_em` unit/accumulated NAV | Off-exchange open funds; no ETF quotes, money-market yields, intraday estimate or total-return service |
| fund_holdings | AKShare `fund_portfolio_hold_em` | Equity holdings by report period; not necessarily complete/current portfolio |
| fund_fees | AKShare `fund_fee_em` operating, front-end purchase and redemption tables | Conditions retained; missing section is missing, never zero; no historical rate guarantee |

Financial records keep report end, actual notice date and fetch time separate.
Income/cashflow periods start on January 1; balance-sheet dates are instants.
Unknown monetary fields stay raw. Unknown currency/unit remains unknown. NAV
currency is not inferred from a domestic fund code. Cutoff queries exclude
financial/fund rows without an actual publication date: report/NAV dates do not
prove when an investor could have known the value. Price cutoff uses trading
date, but adjusted history still has no point-in-time factor guarantee.

SQLite `domestic_data_snapshots` stores all returned SDK tables before public
row/record limits, parameters, schema, response hash and original retrieval time.
Snapshots contain SDK tables, not literal underlying HTTP payloads. Bounded
results expose at most 120 rows and 400 numeric records; metadata declares
truncation, omissions, missing metrics and cache hits. Numeric records must still
be registered into the requesting job through `store_financial_records`.
Holdings show the newest report first and preserve upstream order within that
report, so limiting a large holdings table does not select its tail positions.

The shared request budget counts **logical SDK query calls**. SDK-internal HTTP
requests and BaoStock session setup/teardown cannot be counted precisely. Data
cost is unknown, not a fabricated zero. Calls have an overall deadline; the SDK
itself may make internal retries. Partial fee sections are explicitly marked.

Official interface references checked for this adapter:

- https://akshare.akfamily.xyz/data/stock/stock.html
- https://akshare.akfamily.xyz/data/fund/fund_public.html
- https://www.baostock.com/mainContent?file=stockKData.md
- https://github.com/zxygithub/baostock/blob/master/docs/pythonAPI.md

BaoStock flags: `3` = unadjusted, `2` = forward adjusted, `1` = backward adjusted.
AKShare adjustments: empty string, `qfq`, `hfq`, respectively. The service public
contract is `none`, `qfq`, `hfq` and verifies actual BaoStock row flags.
