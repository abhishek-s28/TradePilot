# Interactive Brokers setup (paper first)

TradePilot trades IBKR through **IB Gateway** (or TWS) running on this Mac.
Market data still comes from Alpaca; orders go to IBKR.

## 1. Account
- Log in at <https://www.interactivebrokers.ca/sso/Login>.
- Client Portal → Settings → Account Settings → **Paper Trading Account**:
  create one if it doesn't exist and note its username (paper ids start with `D`).
- Make sure options trading permissions are enabled on the paper account
  (Settings → Trading Permissions → Options).

## 2. IB Gateway
1. Download **IB Gateway (stable)** from IBKR's website and install it.
2. Open it, choose **IB API** and **Paper Trading**, and log in with the
   *paper* username.
3. Configure → Settings → API → Settings:
   - Enable ActiveX and Socket Clients: **on**
   - Read-Only API: **off** (otherwise orders are refused)
   - Socket port: **4002**
   - Trusted IPs: `127.0.0.1`

## 3. `backend/.env`
```
BROKER=ibkr
IBKR_TRADING_PAPER=true
IBKR_HOST=127.0.0.1
IBKR_PORT=4002
IBKR_CLIENT_ID=1
```
Keep the Alpaca keys: they still supply market data.

Startup logs `ibkr_broker.connected paper=True account=DU…`. If the Gateway is
logged in to a real account while `IBKR_TRADING_PAPER=true`, the bot refuses
to start trading.

## 4. Going live (only after paper results justify it)
Do this yourself; the code never enables it:
```
IBKR_TRADING_PAPER=false
IBKR_PORT=4001
TRADING_MODE=auto
LIVE_TRADING_ENABLED=true
LIVE_TRADING_UNLOCKED=true
```
and log IB Gateway in to the live account. Margin accounts under US$25k are
subject to pattern-day-trader limits.

## Notes
- IBKR Canada accounts report in CAD; the adapter converts account values to
  USD with IBKR's own exchange rate so sizing matches USD option prices.
- With real money, buying USD options from a CAD-only account borrows USD on
  margin (interest) unless you convert CAD→USD first in IBKR.
- Option prices are rounded to $0.01 under $3 and $0.05 above. A few
  non-penny-program contracts need $0.05 below $3; IBKR rejects those orders
  and the bot logs the rejection.
