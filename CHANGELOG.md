# Changelog

Versions follow [Semantic Versioning](https://semver.org/). Each release is
tagged `vX.Y.Z` on GitHub.

## [0.7.0] — 2026-12-23

### Added
- Intraday trend trial (`intraday_trend`, IBKR paper account only): every half
  hour from 10:00am to 3:30pm the bot checks whether the S&P 500 or Nasdaq 100
  has left its normal range for that time of day. If so it buys, or sells short,
  about $25,000 of IVV or QQQM, and is out again by 3:50pm. The rule is from
  "Beat the Market" (Zarattini, Aziz, Barbon, 2024), with its settings unchanged.
  - Tested on 2,743 days, 2016-2026: $13.60 a day after costs (t=3.3), 4 of 11
    years lost money, worst day -$1,563. It made $15.30 a day (t=1.8) after the
    paper's own data ended.
  - Not proven: it lost money on IWM. On 11 other ETFs it made money before costs
    (t=2.2, 8 of 11) but not after them.
  - The paper account fills at prices up to 15 minutes old, which flatters this
    rule. Each closed trade records `live_pnl_usd`, its result at live prices.
  - Turn it off with `INTRADAY_TREND_ENABLED=false`.
- `PAPER_LIMIT_MULTIPLE` multiplies the trade and daily loss limits for share
  trades on a paper account. Options keep the plain trade limit, and a real-money
  account ignores it. In the 2016-2026 test the ETF dips and overnight fallers
  made $46 a day at 1x and $202 at 4x, where the 1-in-100 day was -$6,088 and the
  worst -$32,663.
- The risk checks still refuse to sell shares short, except IVV and QQQM for this
  trial.

### Tested and not added
- Trading the last half hour in the morning's direction (loses after costs) and
  the opening-range strategy on SPY and QQQ (about zero after costs).

### Fixed
- Alpaca requests now have a time limit (20 seconds, 60 for orders). A connection
  that died while the Mac slept left the scan loop waiting on 23 December until
  the bot was restarted.

## [0.6.0] — 2026-12-23

### Added
- Overnight fallers (`overnight_fallers`, IBKR paper account only): at 3:45pm
  the bot screens every heavily traded US stock, buys up to ten that fell 5% or
  more and sit near the day's low in the closing auction, and sells them in the
  next opening auction. Each position is about $3,000 at the default limits.
  - Tested on 2,703 days, 2016-2026, using the prices known at 3:45pm: about
    16 bp a night after 5 bp of costs (t=3.1), 14 bp (t=2.4) on days not used to
    choose it. The edge is thin: with IBKR's minimum commission it comes to
    about $22 a day, 5 of 11 years lost money, and the worst night lost 38% of
    the money invested.
  - Nights when more than 30 stocks qualify are skipped. They earned about
    nothing in the test and held most of the risk: without them the worst night
    is about -$4,400 instead of -$11,700, for the same income.
  - It never runs on a real-money account. Turn it off with
    `OVERNIGHT_FALLERS_ENABLED=false`.
- `TRADING_BUDGET_USD`: trade as if the account held only that much (0, the
  default, uses all of it). Under $10,000, set this way or by the real balance,
  the bot runs only the small-account strategy below. Before, a $500 account
  would not have traded at all.
- Small accounts buy an S&P 500 fund (SPYM) once and keep it. With $500 at $1 an
  order, the median year from 2006 to 2025 made $67 and 17% of years lost money;
  trading ETF dips lost $29 and 70% lost money. This is the market's return, not
  an edge: there is no stop-loss, and the worst fall in the test was 51%.
  `SMALL_ACCOUNT_STRATEGY=dips` trades one ETF dip at a time instead.
- A Mac notification after five minutes without a broker connection, from 8am ET
  to the close on trading days, repeated hourly.
- IBKR market-on-close orders, and `close_position(at_open=True)` for selling in
  the opening auction.

### Fixed
- Option buys that don't fill are canceled after ten minutes, and all of them 15
  minutes before the close. One from midday on 22 December filled after the
  close, four hours later, and was sold at a loss.
- Option chains no longer include a daily expiry when the date range ends midweek.

### Changed
- 18 of the day's orders are kept back for share trades near the close (was 8).
- ETF dips are bought in the closing auction on IBKR, at the price the test
  used. The first limit order, on 22 December, filled 12 minutes late on the
  paper account although the market had traded below its price. After 3:49pm,
  and on Alpaca, limit orders are used.

### Tested and not added
- Opening-range breakouts on the 20 busiest stocks each morning, gap trades and
  riding morning trends, on about 1,000 stocks a day over three years. With
  perfect fills the breakout looks great; with 5 bp of slippage it makes nothing
  at best.
- The faller rule on exchange-traded funds (t=1.6), calendar effects, and 19 more
  ETFs for the dip strategy. The dip rules did make money on those 19 as well, in
  2006-18 and 2019-26, but adding them earned no more at the same limits.
- For small accounts: a 200-day trend filter, 12-month momentum, sector rotation,
  and a 2x S&P 500 fund with a trend filter. None reliably beat holding the fund.

## [0.5.0] — 2026-12-22

### Changed
- ETF dips are bought in the last 15 minutes before the close, using today's
  prices so far, instead of the next morning. Sales still happen at a later
  open. In a 2006-2026 test this beat the old timing for every rule and in both
  halves of the period (t=2.7), by about $900 a year in 2006-18 and $2,300 in
  2019-26 at the default limits. With real 3:30pm prices the gain held in
  2024-26, but that sample is short (t=1.4). It is a backtest, not a promise.
- Option strategies only trade SPY, QQQ, IWM and NVDA
  (`AUTO_TRADE_OPTION_SYMBOLS`; empty means the whole watchlist). In the
  one-year replay these four broke even after costs, while the other 16 lost
  about 6% per trade. Expect fewer option trades.
- Eight of the day's orders are kept back for the ETF trades near the close.

### Fixed
- Half days: positions that must not be held overnight are closed 10 minutes
  before the 1pm close. The bot used to wait for 3:50pm, when the market was
  already shut.
- IBKR daily bars cover regular hours only, like the Alpaca ones, so
  after-hours prices can't distort the ETF signals.

## [0.4.2] — 2026-12-22

### Security
- The dashboard only accepts connections from this machine (`127.0.0.1`).
  `npm run dev` used to accept them from the whole network, with no login.
  `npm run start` still does, because Docker needs it.

### Added
- `make dashboard-install` builds the dashboard and starts it at every login.
- `/auto-trading/status` reports `trades_today`; positions include
  `market_value`.

### Fixed
- Dashboard: the home page showed "AutoBot off" while the bot was on. It also
  shows when new trades are paused but exits are running.
- Dashboard: option values and home page profit/loss left out the 100 shares
  behind each contract.
- Dashboard: broker and price source labels follow the real account instead of
  always saying Alpaca, and real-money accounts are marked in red.
- Dashboard: pages other than the home page always said "Offline".
- IBKR orders show side, quantity, type and limit price, which were blank, and
  are listed newest first. Fill details IBKR leaves out after a restart come
  from its executions or the bot's own records, and orders from before a
  restart are no longer listed twice.
- Dashboard: activity, signal and trade times were shown in UTC as if they
  were local time.

### Changed
- The dashboard's live feed no longer requests stock quotes (about 60 requests
  a minute), and the research brief is rebuilt at most every 5 minutes, so an
  open page leaves the market data limit to the bot.

## [0.4.1] — 2026-12-22

### Fixed
- Hitting the daily loss limit no longer switches off stop-losses and exits.
  It blocks new trades until trading is turned back on. The kill switch,
  disabling auto-trading and starting in live mode still stop everything.

### Added
- `/auto-trading/status` reports `exits_active`.

## [0.4.0] — 2026-12-22

### Added
- Five ETF dip-buying strategies that trade shares and hold overnight:
  `ibs_reversal`, `williams_dip`, `three_down_days`, `bollinger_dip`,
  `rsi2_dip` (`SWING_STRATEGIES_ENABLED`). They buy near the open after a dip
  shows up in the finished daily bar and sell the bounce, with an 8% stop.
  Position sizes come from the existing per-trade and daily loss limits.
  Backtest 2006-2026 with those limits: 19 of 21 years positive, about
  $4,800 a year, worst drawdown about $16,600.

### Tested and not added
- Opening range breakouts, VWAP holds, gap trades, last-hour momentum,
  noise-band momentum, trend following, MACD, momentum rotation and turn of
  month: they lost money after costs or did no better than holding.

## [0.3.0] — 2026-12-22

A one-year replay of the 20-symbol watchlist found no strategy that earns more
than its trading costs. These changes cut the costs; they do not prove an edge.

### Added
- IBKR market data (`DATA_PROVIDER=auto`): used automatically once the
  account's quotes are real-time, Alpaca until then.

### Changed
- Option strikes are picked by real delta from the full chain, including
  weekly expirations in holiday weeks.
- One option position per stock by default
  (`RISK_ALLOW_MULTIPLE_OPTION_POSITIONS_PER_UNDERLYING`).
- Option entries need a spread of 3% or less (was 25%) and a price of at least
  $1.00 (`RISK_MAX_OPTION_SPREAD_PCT`, `RISK_MIN_OPTION_PRICE`).
- `supply_demand_reversal` no longer opens trades
  (`AUTO_TRADE_DISABLED_STRATEGIES`).
- Flat and slightly losing options are no longer sold on a timer
  (`OPTION_TIME_EXITS_ENABLED`). Stops, targets, trailing and the end-of-day
  exit are unchanged.
- The backtest behind the live-trading gate now replays the real strategy and
  exit code. The old one never ran a strategy.

### Fixed
- IBKR: a closing order is not sent again while one is already working.
- Strategies use the newest price bars. They were reading bars about 13 days old.

## [0.2.1] — 2026-12-22

### Fixed
- IBKR: every Gateway request now has a 15s deadline. A completed-orders
  request that IB Gateway never answered froze the scan loop after startup.
- IBKR: orders keep one id for their whole life (`oid-<client>-<order>`);
  keying on permId, which arrives after submit, lost track of new orders.
- IBKR: fills are also read from executions, so an order placed before a
  restart is still marked filled when the Gateway won't list orders.
- Order sync: a fill smaller than the order size is recorded as
  `partially_filled`.

### Changed
- Docs: project lives in `~/tradebot`; the background service can't run from
  `~/Desktop`, `~/Documents` or `~/Downloads`.

## [0.2.0] — 2026-12-21

### Added
- Interactive Brokers adapter (`ib_async` → IB Gateway/TWS): account values
  converted to USD, positions, orders, stock and single/multi-leg option
  orders from OCC symbols, cancel, close. Paper by default
  (`IBKR_TRADING_PAPER=true`), and refuses to trade a non-paper account in
  paper mode. See `IBKR_SETUP.md`.
- CAD (or other non-USD) IBKR accounts: account values converted with IBKR's
  USD rate, or its USD.<base> midpoint when the account holds no USD; trades
  are not sized when no rate is available.
- Pre-submit quote check: option entries need a real two-sided quote within
  `RISK_MAX_OPTION_SPREAD_PCT`; single-leg buys are re-priced from it.
- Percent-of-equity sizing: `RISK_MAX_TRADE_PCT_EQUITY` (15%) and
  `RISK_MAX_TOTAL_EXPOSURE_PCT_EQUITY` (50%).
- Order sync: broker order status, fills and cancels written back to the local
  ledger about once a minute.
- Task prompt for this release: `docs/prompts/v0.2-safety-and-ibkr.md`.

### Changed
- Option prices are never synthesized for trading; unquoted contracts are skipped.
- Strategy option budget follows the per-trade equity cap.

### Fixed (0.1.x, branch `fix/auto-trade-orders`)
- Strategies silently skipped when equity fell below their $500 floor (now $300,
  with a warning when nothing is eligible).
- Loop kept submitting after buying power was used up; a rejection triggered a
  broker reconnect that broke the rest of the cycle.
- 13-minute scan cycles (now ~2 min via short-lived bar/chain caches).
- LaunchAgent install failed for a disabled service.

## [0.1.0]
- Initial TradePilot backend, frontend, infra.
