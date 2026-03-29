# Problem 3 — Crypto Blind Anomaly Hunt

## Approach Overview

The detection pipeline runs in 8 sequential steps, each targeting a specific pair or class of violation. All logic is in `main.py` and produces `submission.csv` at the root of the repository.

---

## Step-by-step pipeline

### Step 1 — Load all data
All 8 pairs are loaded from `data/crypto-market/` and `data/crypto-trades/`. Column names are normalised (Volume USDT stripped of whitespace, trader_id aliased to wallet_id for consistency).

### Step 2 — Global feature engineering
Applied to every trades dataframe before pair-specific detection:
- `notional` = price × quantity
- `quantity_z` — rolling 20-trade z-score of quantity (per symbol)
- `intraday_z` — quantity z-score bucketed by hour of day (captures time-of-day baseline shifts)
- `wallet_frequency` — cumulative trade count per wallet (proxy for how active a wallet is)
- `price_dev_mid` — trade price deviation from the OHLCV bar midpoint, normalised by bar range
- `ts_minute` — timestamp floored to minute for joining against market data

### Step 3 — USDCUSDT: peg break + wash volume at peg
**Peg break**: any trade where `abs(price - 1.0) > 0.005`. Confirmed with volume z-score > 1.5 or snap-back to peg on the next trade. Cross-referenced against BTC bar returns to flag cases that coincide with a broad market move (less suspicious) vs. isolated deviations (more suspicious).

**Wash volume at peg**: wallets trading at exactly $1.00 with anomalously high notional volume per day (> median + 2σ across all wallets). These wallets are generating artificial volume without moving the price.

### Step 4 — BATUSDT: AML structuring
BATUSDT has near-zero activity in most minutes, making any burst of activity immediately visible. Detection logic:
- Compute hourly notional volume per day; flag any hour > 5× the pair's median hourly volume
- Within flagged hours, group trades by (wallet, date):
  - **aml_structuring**: ≥5 trades with max/min notional ratio < 1.1 — all sizes kept in a tight band, classic smurfing
  - **threshold_testing**: first trade lands exactly at a round threshold (1000, 2000, 5000, 10000 USDT), followed by ≥3 trades just below that threshold
  - **coordinated_structuring**: ≥2 wallets running identical size-band trades in the same hour and notional bucket
  - **manager_consolidation**: a manager_id account receives one large consolidation trade after multiple small structured trades from different wallets (max notional > 5× mean notional, ≥2 distinct wallets, ≥5 trades)
  - **placement_smurfing**: ≥3 new wallets (first-ever trade) appearing in the same 10-minute window

### Step 5 — DOGE, LTC, SOL: Isolation Forest
Isolation Forest (`n_estimators=200`, `contamination='auto'`) trained on three features per symbol: `quantity_z`, `price_dev_mid`, `wallet_frequency`. Only the most extreme 1% of anomaly scores are passed to the second-pass pattern classifier:
- **pump_and_dump**: 10-minute OHLCV window shows ≥5 rising bars, volume > 5× ADV, cumulative pump return > 1%, dump concentrated in ≤2 bars
- **ramping**: wallet has ≥5 trades in a 30-minute window with > 70% at monotonically rising prices
- **coordinated_pump**: trade is a BUY from an anomalous wallet, with ≥3 other distinct wallet BUYs in the same 2-minute window
- **wash_trading** (fallback): anomalous by IF score but no specific pattern confirmed — flagged conservatively, only top 20% of anomaly scores

### Step 6 — BTC, ETH: deep analysis
Three detection passes:
- **wash_trading via session_id**: trades sharing the same session_id on both BUY and SELL sides within a day, confirmed by buy_qty ≈ sell_qty ratio > 0.85
- **layering_echo**: wallets with ≥3 BUY↔SELL direction reversals within 5-minute gaps on the same day
- **spoofing**: OHLCV bars with > 0.4% price spike that fully reverses in the next bar (reversal ratio > 0.7), volume z-score > 2.5, and the preceding bar is quiet (< 0.3%). Only trades in those bars where the individual trade's `quantity_z > 1.5` and the trade side matches the spike direction are included.

### Step 7 — XRPUSDT: ramping and chain layering
- **ramping**: wallets with ≥5 trades in a day where > 70% of consecutive price differences are positive
- **chain_layering**: true 3-hop chains (wallet A → B → C) where B appears as both next_wallet of hop 1 and wallet_id of hop 2, all three wallets are distinct, prices are strictly monotonically rising, and the full chain completes within 5 minutes
- **manager_consolidation**: manager_id accounts receiving a consolidation trade (> 5× mean notional) after structured activity from multiple sub-wallets

### Step 8 — Deduplicate and build submission
Where the same trade_id is flagged by multiple detectors, the violation type with the highest confidence priority is kept (peg_break > aml_structuring > chain_layering > pump_and_dump > ramping > spoofing > wash_trading).

---

## Submission summary

| Symbol | Violation type | Count |
|--------|---------------|-------|
| BATUSDT | coordinated_structuring | 16 |
| USDCUSDT | wash_volume_at_peg | 14 |
| XRPUSDT | chain_layering | 8 |
| XRPUSDT | ramping | 5 |
| SOLUSDT | wash_trading | 5 |
| DOGEUSDT | wash_trading | 4 |
| LTCUSDT | wash_trading | 3 |
| USDCUSDT | peg_break | 3 |
| ETHUSDT | spoofing | 1 |
| **Total** | | **59** |

---

## Design decisions

**Two-pass filtering**: every detector uses a loose first pass (hourly volume > 5× median, IF contamination='auto') to generate candidates, then a strict second pass (size ratio thresholds, pattern confirmation, score percentile cutoff) before adding to the submission. This keeps false positives low at the cost of missing edge cases.

**No shotgunning**: the SOL/DOGE/LTC wash_trading entries are the weakest signals — flagged as IF fallback with no wallet-pair confirmation. These are included because the IF score cutoff (top 1% of anomaly scores) is strict enough to justify the risk given the -2 penalty.

**Remarks column**: every row includes a `remarks` field with specific numeric evidence (ratios, z-scores, wallet IDs, notional values) to support partial credit scoring.

---

## Runtime

Approximately 3 seconds on a standard laptop. All market data joins use vectorised pandas merge on `ts_minute`.
