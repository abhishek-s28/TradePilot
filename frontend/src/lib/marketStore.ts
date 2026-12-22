import { create } from "zustand";

export interface AccountStats {
  equity: number;
  cash: number;
  buying_power: number;
  positions_value: number;
  daily_pnl: number;
  open_positions: number;
}

interface MarketStore {
  account: AccountStats | null;
  connected: boolean;
  setAccount: (a: AccountStats) => void;
  setConnected: (v: boolean) => void;
}

export const useMarketStore = create<MarketStore>((set) => ({
  account:   null,
  connected: false,
  setAccount:   (a) => set({ account: a }),
  setConnected: (v) => set({ connected: v }),
}));
