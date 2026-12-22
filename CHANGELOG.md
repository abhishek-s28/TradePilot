# Changelog

Versions follow [Semantic Versioning](https://semver.org/). Each release is
tagged `vX.Y.Z` on GitHub.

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
