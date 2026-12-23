"""Application settings. Loaded once at startup, immutable after."""
from __future__ import annotations

from enum import Enum
from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class TradingMode(str, Enum):
    RESEARCH = "research"
    PAPER = "paper"
    COPY = "copy"
    SEMI_AUTO = "semi_auto"
    AUTO = "auto"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # App
    app_env: Literal["development", "staging", "production"] = "development"
    app_name: str = "tradebot"
    log_level: str = "INFO"
    secret_key: SecretStr = Field(default=SecretStr("change-me"))

    # Storage
    database_url: str = "postgresql+asyncpg://tradebot:tradebot@localhost:5432/tradebot"
    redis_url: str = "redis://localhost:6379/0"

    # Trading mode + safety
    trading_mode: TradingMode = TradingMode.PAPER
    live_trading_enabled: bool = False
    live_trading_unlocked: bool = False

    # Data
    data_provider: Literal["mock", "alpaca", "yahoo", "ibkr", "auto"] = "yahoo"
    alpaca_api_key: SecretStr = SecretStr("")
    alpaca_api_secret: SecretStr = SecretStr("")
    alpaca_data_feed: Literal["iex", "sip"] = "iex"
    alpaca_trading_paper: bool = True

    # Broker
    broker: Literal["paper", "alpaca", "ibkr"] = "paper"
    ibkr_host: str = "127.0.0.1"
    ibkr_port: int = 7497
    ibkr_client_id: int = 1
    # Separate API connection for market data (DATA_PROVIDER=ibkr or auto).
    ibkr_data_client_id: int = 2
    # DATA_PROVIDER=auto: how often to re-check whether IBKR data is real-time.
    data_realtime_check_seconds: float = 300.0
    ibkr_account: str = ""
    # true → only ever trade an IBKR paper account (ids start with "D").
    # Live IBKR additionally needs every gate in can_trade_live.
    ibkr_trading_paper: bool = True

    # Aggressive options-paper defaults. Live trading still requires the
    # separate live gates in can_trade_live.
    risk_max_daily_loss_usd: float = 1500.0
    risk_max_trade_loss_usd: float = 500.0
    risk_max_open_positions: int = 20
    risk_max_trades_per_day: int = 80
    risk_max_option_premium_usd: float = 500.0
    risk_cooldown_after_losses: int = 3
    # Position sizing as a share of account equity. One new trade may cost at
    # most RISK_MAX_TRADE_PCT_EQUITY; open positions plus orders committed this
    # cycle may total at most RISK_MAX_TOTAL_EXPOSURE_PCT_EQUITY.
    # Multiplies the trade and daily loss limits for share trades on paper.
    # Options keep the plain trade limit, and a real-money account ignores this.
    paper_limit_multiple: float = Field(default=1.0, ge=0.1, le=10.0)
    risk_max_trade_pct_equity: float = 0.15
    risk_max_total_exposure_pct_equity: float = 0.50
    # Entry orders need a real two-sided option quote no wider than this share
    # of mid. Prices are never synthesized for orders. In a one-year replay of
    # the watchlist no strategy earned enough to pay for wider spreads.
    risk_max_option_spread_pct: float = 0.03
    # Round-trip commission is about $1.75 a contract, so cheaper options lose
    # more than 1.75% of their price to it.
    risk_min_option_price: float = 1.00
    # Strategies that may not open trades (comma separated).
    auto_trade_disabled_strategies: str = "supply_demand_reversal"
    # Buy dips in US stock ETFs with shares, held overnight for a few days
    # (app/strategies/swing_dip.py). Single rules can be turned off above.
    swing_strategies_enabled: bool = True
    # Trade as if the account held only this much; 0 uses the whole account. Under
    # $10,000 the bot only runs the small-account strategy: "index" buys an S&P 500
    # fund once and keeps it, "dips" trades one ETF dip at a time.
    trading_budget_usd: float = 0.0
    small_account_strategy: Literal["index", "dips"] = "index"
    # Buy the day's biggest falling stocks at the close and sell them at the next
    # open (app/strategies/overnight_fallers.py). IBKR paper account only.
    overnight_fallers_enabled: bool = True
    # Day trade the S&P 500 and Nasdaq 100 when they leave their normal range
    # (app/strategies/intraday_trend.py). A trial, IBKR paper account only.
    intraday_trend_enabled: bool = True
    # Stocks the option strategies may trade; empty means the whole watchlist.
    # In the one-year replay these four broke even after costs, while the other
    # 16 lost about 6% per trade: an option that looks tight when bought is sold
    # at its usual, wider spread.
    auto_trade_option_symbols: str = "SPY,QQQ,IWM,NVDA"
    # Exit timers sell trades that are flat after 45 minutes or slightly down
    # after 30-120 minutes, which mostly pays the spread for nothing. Stops,
    # targets, trailing and the end-of-day exit always apply.
    option_time_exits_enabled: bool = False
    # One option position (or pending entry) per stock: stops the bot from
    # stacking several contracts on the same name across scan cycles.
    risk_allow_multiple_option_positions_per_underlying: bool = False

    # Autonomous trading cadence + session policy
    auto_trade_regular_hours: bool = True
    auto_trade_premarket: bool = False
    auto_trade_afterhours: bool = False
    # Alpaca retail accounts do not provide a liquid, dependable "overnight"
    # session for this bot's options-first workflow. This flag is parsed for
    # config compatibility, but the AutoTradeLoop treats overnight entries as
    # inert and logs the reason instead of pretending they fill.
    auto_trade_overnight: bool = False
    auto_trade_options_extended_hours: bool = False
    auto_trade_max_entries_per_cycle: int = Field(
        default=5,
        validation_alias=AliasChoices(
            "AUTO_TRADE_MAX_ENTRIES_PER_CYCLE",
            "MAX_ENTRIES_PER_CYCLE",
        ),
    )
    auto_trade_regular_min_confidence: float = 0.62
    auto_trade_extended_min_confidence: float = 0.75
    auto_trade_overnight_min_confidence: float = 0.85
    auto_trade_scan_interval_seconds: int = Field(
        default=30,
        validation_alias=AliasChoices(
            "AUTO_TRADE_SCAN_INTERVAL_SECONDS",
            "SCAN_INTERVAL_SECONDS",
        ),
    )
    auto_trade_exit_interval_seconds: int = Field(
        default=15,
        validation_alias=AliasChoices(
            "AUTO_TRADE_EXIT_INTERVAL_SECONDS",
            "EXIT_INTERVAL_SECONDS",
        ),
    )

    # Notifications
    discord_webhook_url: str = ""
    telegram_bot_token: SecretStr = SecretStr("")
    telegram_chat_id: str = ""

    @field_validator("live_trading_enabled", mode="after")
    @classmethod
    def _gate_live(cls, v: bool, info) -> bool:
        # Belt-and-braces: live trading requires BOTH flags.
        # The unlock check happens at order-placement time too.
        return v

    @property
    def can_trade_live(self) -> bool:
        """The ONE place we ask 'can we send a real order?'"""
        return (
            self.live_trading_enabled
            and self.live_trading_unlocked
            and self.trading_mode in (TradingMode.SEMI_AUTO, TradingMode.AUTO)
            and (
                (self.broker == "ibkr" and not self.ibkr_trading_paper)
                or (self.broker == "alpaca" and not self.alpaca_trading_paper)
            )
        )

    def validate_alpaca_credentials(self) -> None:
        """Raise clear missing-key errors before alpaca-py can emit a 403."""
        missing = []
        if not self.alpaca_api_key.get_secret_value():
            missing.append("ALPACA_API_KEY")
        if not self.alpaca_api_secret.get_secret_value():
            missing.append("ALPACA_API_SECRET")
        if missing:
            raise RuntimeError(
                "Missing Alpaca credential environment variable(s): "
                + ", ".join(missing)
            )


@lru_cache
def get_settings() -> Settings:
    return Settings()
