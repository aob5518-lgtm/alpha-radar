import type {
  MarketCandle,
  MarketInterval,
} from "@alpha-radar/types/market-data";

import { higherMarketInterval } from "./intervals.ts";
import {
  calculateTechnicalSnapshot,
  TREND_MIN_CANDLES,
  type TechnicalSnapshot,
} from "./technical-levels.ts";
import {
  createTechnicalTimings,
  type TechnicalTimings,
} from "./technical-diagnostics.ts";

export function calculateTechnicalContext(
  candles: MarketCandle[],
  currentPrice: number,
  interval: MarketInterval,
  higherTimeframeCandles?: MarketCandle[],
  diagnostics?: (timings: TechnicalTimings) => void,
): TechnicalSnapshot {
  const timings = diagnostics ? createTechnicalTimings() : undefined;
  const started = performance.now();
  let higherTimeframeSnapshot: TechnicalSnapshot | null = null;
  const higherInterval = higherMarketInterval[interval];

  if (higherInterval && higherTimeframeCandles?.length) {
    higherTimeframeSnapshot = calculateTechnicalSnapshot(
      higherTimeframeCandles,
      currentPrice,
      higherInterval,
      {},
      timings,
    );
  }
  const availableHigherTimeframe =
    higherTimeframeSnapshot !== null &&
    higherTimeframeSnapshot.closedCandles.length >= TREND_MIN_CANDLES
      ? higherTimeframeSnapshot
      : null;

  const options = {
    higherTimeframePrices: availableHigherTimeframe
      ? [
          ...availableHigherTimeframe.resistances,
          ...availableHigherTimeframe.supports,
        ].map((level) => level.representative_price)
      : undefined,
    higherTimeframeDirection:
      availableHigherTimeframe?.trend.direction === "unavailable"
        ? undefined
        : availableHigherTimeframe?.trend.direction,
  };
  const snapshot = calculateTechnicalSnapshot(
    candles,
    currentPrice,
    interval,
    options,
    timings,
  );
  if (timings && diagnostics) {
    timings.total_technical_context_ms = performance.now() - started;
    diagnostics(timings);
  }
  return snapshot;
}
