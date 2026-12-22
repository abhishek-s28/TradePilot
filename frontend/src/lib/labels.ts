const BROKERS: Record<string, string> = {
  ibkr_paper:   "IBKR Paper",
  ibkr_live:    "IBKR LIVE",
  alpaca_paper: "Alpaca Paper",
  alpaca_live:  "Alpaca LIVE",
  paper:        "Local simulator",
};

const DATA: Record<string, string> = {
  alpaca: "Alpaca prices",
  ibkr:   "IBKR prices",
  yahoo:  "Yahoo prices",
  mock:   "Made-up prices",
};

export const brokerLabel = (broker?: string) => (broker ? BROKERS[broker] ?? broker : "…");
export const dataLabel = (provider?: string) => (provider ? DATA[provider] ?? provider : "…");
export const isRealMoney = (broker?: string) => !!broker?.endsWith("_live");
