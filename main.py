import pandas as pd
import numpy as np
from sklearn.ensemble import IsolationForest
from sklearn.preprocessing import StandardScaler
import warnings
import time

warnings.filterwarnings('ignore')
START_TIME = time.time()

# ============================================================
# SCHEMA REFERENCE (actual columns)
# ============================================================
# trades:  trade_id, timestamp, price, quantity, side,
#          trader_id, manager_id, exchange, order_type,
#          fee_rate, settlement_status, venue_code, session_id,
#          latency_ms, region_code, api_version, ip_hash, raw_msg_id
#
# market:  Unix, Date, Symbol, Open, High, Low, Close,
#          "Volume BAT" (or base), "Volume USDT", tradecount
#
# Key mapping vs original design:
#   wallet_id  → trader_id
#   Volume     → "Volume USDT"   (notional volume, most useful)
#   no wallet pair graph possible without counterparty col
#   manager_id is present — useful for consolidation / chain detection
# ============================================================

# ============================================================
# STEP 1: LOAD ALL DATA
# ============================================================

symbols = ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'XRPUSDT',
           'DOGEUSDT', 'LTCUSDT', 'BATUSDT', 'USDCUSDT']

market = {}
trades = {}

print("=" * 60)
print("STEP 1: LOADING ALL DATA")
print("=" * 60)

for s in symbols:
    # ── Market data ────────────────────────────────────────────
    mk = pd.read_csv(f'data/crypto-market/Binance_{s}_2026_minute.csv')
    mk['Date'] = pd.to_datetime(mk['Date'])
    # Normalise volume column names (strip spaces, rename)
    mk.columns = mk.columns.str.strip()
    # After strip: "Volume BAT" → depends on pair; "Volume USDT" is always present
    # Rename to standard names for the rest of the pipeline
    vol_usdt_col = [c for c in mk.columns if 'USDT' in c.upper() and 'VOLUME' in c.upper().replace(' ', '')]
    vol_base_col = [c for c in mk.columns if c.startswith('Volume') and 'USDT' not in c.upper()]
    if vol_usdt_col:
        mk = mk.rename(columns={vol_usdt_col[0]: 'Volume_USDT'})
    if vol_base_col:
        mk = mk.rename(columns={vol_base_col[0]: 'Volume_Base'})
    # Use Volume_USDT as the primary volume signal throughout
    if 'Volume_USDT' not in mk.columns and 'Volume_Base' in mk.columns:
        mk['Volume_USDT'] = mk['Volume_Base'] * mk['Close']
    market[s] = mk

    # ── Trade data ─────────────────────────────────────────────
    tr = pd.read_csv(f'data/crypto-trades/{s}_trades.csv', parse_dates=['timestamp'])
    # Alias trader_id → wallet_id so the rest of the pipeline is consistent
    if 'trader_id' in tr.columns and 'wallet_id' not in tr.columns:
        tr['wallet_id'] = tr['trader_id']
    trades[s] = tr

    print(f"\n--- {s} ---")
    print(f"  Market rows : {len(market[s]):,}")
    print(f"  Trade rows  : {len(trades[s]):,}")
    print(f"  Market cols : {list(market[s].columns)}")
    print(f"  Trade cols  : {list(trades[s].columns)}")

print("\n✓ All data loaded.\n")

# ============================================================
# STEP 2: GLOBAL FEATURE ENGINEERING
# ============================================================

print("=" * 60)
print("STEP 2: GLOBAL FEATURE ENGINEERING")
print("=" * 60)

def add_global_features(sym, tr, mk):
    df = tr.copy()

    # ── Basic time fields ──────────────────────────────────────
    df['hour']   = df['timestamp'].dt.hour
    df['minute'] = df['timestamp'].dt.minute
    df['date']   = df['timestamp'].dt.date.astype(str)

    # ── Notional value ─────────────────────────────────────────
    df['notional'] = df['quantity'] * df['price']

    # ── Rolling quantity z-score (Safe handling) ────────────────
    roll_mean = df['quantity'].rolling(20, min_periods=5).mean()
    roll_std  = df['quantity'].rolling(20, min_periods=5).std()
    # Use np.where to avoid division by zero
    df['quantity_z'] = np.where(roll_std > 0, (df['quantity'] - roll_mean) / roll_std, 0)

    # ── Intraday z-score (Fix for 'numpy.float64' error) ─────
    def get_z(group):
        m = group.mean()
        s = group.std()
        if s > 0:
            return (group - m) / s
        return np.zeros_like(group) # Returns 0 if no variance found

    df['intraday_z'] = df.groupby('hour')['quantity'].transform(get_z)

    # ── Wallet trade frequency ────────────────────────────────
    df = df.sort_values('timestamp').reset_index(drop=True)
    df['wallet_frequency'] = df.groupby('wallet_id').cumcount() + 1

    # ── Join OHLCV for price deviation from bar mid ────────────
    df['ts_minute'] = df['timestamp'].dt.floor('min')
    mk2 = mk.copy()
    mk2['ts_minute'] = mk2['Date'].dt.floor('min')

    if {'High', 'Low'}.issubset(mk2.columns):
        mk2['bar_mid']   = (mk2['High'] + mk2['Low']) / 2
        mk2['bar_range'] = (mk2['High'] - mk2['Low'])
        
        df = df.merge(
            mk2[['ts_minute', 'bar_mid', 'bar_range', 'Volume_USDT', 'tradecount']]
              .rename(columns={'Volume_USDT': 'bar_volume', 'tradecount': 'bar_tradecount'}),
            on='ts_minute', how='left'
        )
        # Final safety check for division by zero in price deviation
        df['price_dev_mid'] = np.where(df['bar_range'] > 0, 
                                       (df['price'] - df['bar_mid']) / df['bar_range'], 
                                       0)
    else:
        df['price_dev_mid'] = np.nan
        df['bar_volume']    = np.nan
        df['bar_tradecount'] = np.nan

    return df


for s in symbols:
    trades[s] = add_global_features(s, trades[s], market[s])
    print(f"  {s}: features added  ({len(trades[s]):,} rows)")

print("\n✓ Feature engineering complete.\n")

# ============================================================
# STEP 3: USDCUSDT — PEG BREAK DETECTION
# ============================================================

print("=" * 60)
print("STEP 3: USDCUSDT — PEG BREAK")
print("=" * 60)

findings = []

def usdcusdt_detection(tr, mk_usdc, mk_btc, mk_eth):
    results = []
    df = tr.copy()

    # ── Pass 1: hard price threshold ──────────────────────────
    flagged = df[df['price'].sub(1.0).abs() > 0.005].copy()
    print(f"  Pass 1 candidates (abs(price-1)>0.005): {len(flagged)}")
    if flagged.empty:
        return results

    # ── Volume z-score from OHLCV ──────────────────────────────
    mk2 = mk_usdc.copy()
    mk2['ts_minute']     = mk2['Date'].dt.floor('min')
    mk2['vol_roll_mean'] = mk2['Volume_USDT'].rolling(60, min_periods=10).mean()
    mk2['vol_roll_std']  = mk2['Volume_USDT'].rolling(60, min_periods=10).std().replace(0, np.nan)
    mk2['vol_z']         = (mk2['Volume_USDT'] - mk2['vol_roll_mean']) / mk2['vol_roll_std']
    flagged = flagged.merge(mk2[['ts_minute', 'vol_z']], on='ts_minute', how='left')

    # ── Cross-ref BTC bar return ───────────────────────────────
    btc2 = mk_btc.copy()
    btc2['ts_minute']      = btc2['Date'].dt.floor('min')
    btc2['btc_bar_return'] = (btc2['Close'] - btc2['Open']).abs() / btc2['Open'].replace(0, np.nan)
    flagged = flagged.merge(btc2[['ts_minute', 'btc_bar_return']], on='ts_minute', how='left')

    # ── Snap-back: next trade near peg after deviation ─────────
    df_sorted = df.sort_values('timestamp').reset_index(drop=True)
    df_sorted['next_price'] = df_sorted['price'].shift(-1)
    df_sorted['snap_back']  = (
        df_sorted['price'].sub(1.0).abs().gt(0.005) &
        df_sorted['next_price'].sub(1.0).abs().le(0.001)
    )
    flagged = flagged.merge(df_sorted[['trade_id', 'snap_back']], on='trade_id', how='left')

    # ── Pass 2: confirm ────────────────────────────────────────
    flagged['confirmed'] = (
        (flagged['vol_z'].fillna(0) > 1.5) |
        (flagged['snap_back'].fillna(False))
    )
    flagged['btc_event'] = flagged['btc_bar_return'].fillna(0) > 0.005
    confirmed = flagged[flagged['confirmed']].copy()
    print(f"  Pass 2 confirmed: {len(confirmed)}")

    for _, row in confirmed.iterrows():
        dev = row['price'] - 1.0
        results.append({
            'symbol':         'USDCUSDT',
            'date':           row['date'],
            'trade_id':       row['trade_id'],
            'violation_type': 'peg_break',
            'remarks': (
                f"Price deviated {dev:+.4f} from $1.00. "
                f"Volume z-score: {row.get('vol_z', float('nan')):.2f}. "
                + ("Snap-back to peg observed next trade — purposeful. "
                   if row.get('snap_back') else "")
                + ("Coincides with large BTC move — may be market-wide. "
                   if row.get('btc_event') else "")
            ),
        })

    # ── Wash volume at peg ──────────────────────────────────────
    at_peg = df[df['price'].sub(1.0).abs() <= 0.001].copy()
    if len(at_peg) > 0:
        wallet_vol = (at_peg.groupby(['wallet_id', 'date'])['notional']
                            .sum().reset_index(name='wallet_notional'))
        med = wallet_vol['wallet_notional'].median()
        std = wallet_vol['wallet_notional'].std()
        if std > 0:
            high_vol = wallet_vol[wallet_vol['wallet_notional'] > med + 2 * std]
            wash_candidates = at_peg[at_peg['wallet_id'].isin(high_vol['wallet_id'])]
            already = {r['trade_id'] for r in results}
            for _, row in wash_candidates.iterrows():
                if row['trade_id'] not in already:
                    wn = high_vol[high_vol['wallet_id'] == row['wallet_id']]['wallet_notional'].values
                    results.append({
                        'symbol':         'USDCUSDT',
                        'date':           row['date'],
                        'trade_id':       row['trade_id'],
                        'violation_type': 'wash_volume_at_peg',
                        'remarks': (
                            f"Wallet (trader) {row['wallet_id']} has anomalously high "
                            f"notional ({wn[0]:.0f} USDT, >{med + 2*std:.0f} threshold) "
                            f"trading at peg price {row['price']:.4f}."
                        ),
                    })

    return results


usdc_results = usdcusdt_detection(
    trades['USDCUSDT'], market['USDCUSDT'],
    market['BTCUSDT'],  market['ETHUSDT'])
findings.extend(usdc_results)
print(f"  → {len(usdc_results)} USDCUSDT findings queued.\n")

# ============================================================
# STEP 4: BATUSDT — AML / STRUCTURING DETECTION
# ============================================================

print("=" * 60)
print("STEP 4: BATUSDT — AML / STRUCTURING")
print("=" * 60)

def batusdt_detection(tr):
    results = []
    df = tr.copy()
    if df.empty:
        return results

    # ── Hourly volume baseline ─────────────────────────────────
    hourly_vol = (df.groupby(['date', 'hour'])['notional']
                    .sum().reset_index(name='hourly_notional'))
    median_hourly = hourly_vol['hourly_notional'].median()
    std_hourly    = hourly_vol['hourly_notional'].std()

    flagged_hours = hourly_vol[hourly_vol['hourly_notional'] > 5 * median_hourly][['date', 'hour']]
    print(f"  Flagged hours (>5× median={median_hourly:.2f}): {len(flagged_hours)}")

    if flagged_hours.empty:
        # Fallback: z-score > 3
        hourly_vol['vol_z'] = (
            (hourly_vol['hourly_notional'] - median_hourly) / (std_hourly or 1)
        )
        flagged_hours = hourly_vol[hourly_vol['vol_z'] > 3][['date', 'hour']]
        print(f"  Fallback flagged hours (z>3): {len(flagged_hours)}")

    if flagged_hours.empty:
        return results

    suspicious = df.merge(flagged_hours, on=['date', 'hour'], how='inner')
    print(f"  Trades in flagged hours: {len(suspicious)}")

    round_thresholds = [1000, 2000, 5000, 10000, 50000]

    for (wallet, date), wdf in suspicious.groupby(['wallet_id', 'date']):
        n         = len(wdf)
        notionals = wdf['notional'].values
        if n < 3 or notionals.min() == 0:
            continue

        size_ratio = notionals.max() / notionals.min()

        # ── aml_structuring ────────────────────────────────────
        if size_ratio < 1.1 and n >= 5:
            below_thresh = next(
                (t for t in round_thresholds if notionals.mean() * 0.9 < t and notionals.mean() < t),
                None
            )
            for _, row in wdf.iterrows():
                results.append({
                    'symbol':         'BATUSDT',
                    'date':           date,
                    'trade_id':       row['trade_id'],
                    'violation_type': 'aml_structuring',
                    'remarks': (
                        f"Trader {wallet}: {n} trades on {date}, "
                        f"max/min notional ratio {size_ratio:.3f} (<1.1 threshold). "
                        f"Mean notional {notionals.mean():.2f} USDT, std {notionals.std():.2f}."
                        + (f" Sizes cluster just below {below_thresh} USDT — classic smurfing."
                           if below_thresh else "")
                    ),
                })
            continue

        # ── threshold_testing ──────────────────────────────────
        if n >= 4:
            first_n = notionals[0]
            rest_n  = notionals[1:]
            for thresh in round_thresholds:
                if abs(first_n - thresh) / thresh < 0.005:
                    below = rest_n[rest_n < thresh * 0.995]
                    if len(below) >= 3 and (below.std() / (below.mean() + 1e-9)) < 0.05:
                        for _, row in wdf.iterrows():
                            results.append({
                                'symbol':         'BATUSDT',
                                'date':           date,
                                'trade_id':       row['trade_id'],
                                'violation_type': 'threshold_testing',
                                'remarks': (
                                    f"Trader {wallet}: first trade {first_n:.2f} USDT "
                                    f"(≈{thresh} threshold), then {len(below)} trades "
                                    f"mean {below.mean():.2f} USDT just below. "
                                    f"Size band std/mean = {below.std()/below.mean():.4f}."
                                ),
                            })
                        break

    # ── coordinated_structuring ────────────────────────────────
    if len(suspicious) > 0:
        wh = (suspicious.groupby(['wallet_id', 'date', 'hour'])
                        .agg(n_trades=('trade_id', 'count'),
                             mean_notional=('notional', 'mean'),
                             size_ratio=('notional',
                                         lambda x: x.max() / (x.min() + 1e-9)))
                        .reset_index())
        structuring = wh[(wh['size_ratio'] < 1.1) & (wh['n_trades'] >= 3)].copy()
        structuring['notional_bucket'] = (structuring['mean_notional'] // 100 * 100)
        coordinated = (structuring
                       .groupby(['date', 'hour', 'notional_bucket'])
                       .filter(lambda g: g['wallet_id'].nunique() >= 2))
        if len(coordinated) > 0:
            coord_wallets = set(coordinated['wallet_id'])
            already = {r['trade_id'] for r in results}
            for _, row in suspicious[suspicious['wallet_id'].isin(coord_wallets)].iterrows():
                if row['trade_id'] not in already:
                    results.append({
                        'symbol':         'BATUSDT',
                        'date':           row['date'],
                        'trade_id':       row['trade_id'],
                        'violation_type': 'coordinated_structuring',
                        'remarks': (
                            f"Trader {row['wallet_id']} part of a group of "
                            f"{coordinated['wallet_id'].nunique()} traders running "
                            f"near-identical size-band trades in the same hour. "
                            f"Mean notional ≈ {row['notional']:.2f} USDT."
                        ),
                    })

    # ── manager_consolidation — uses manager_id column ─────────
    # After small structured trades, a manager wallet receives a large
    # consolidated transaction. We detect: same manager_id, many small
    # trades from different trader_ids, then one large trade.
    if 'manager_id' in df.columns:
        mgr_df = df[df['manager_id'].notna() & (df['manager_id'] != '')].copy()
        if len(mgr_df) > 0:
            mgr_summary = (mgr_df.groupby(['manager_id', 'date'])
                                  .agg(n_trades=('trade_id', 'count'),
                                       n_traders=('wallet_id', 'nunique'),
                                       max_notional=('notional', 'max'),
                                       mean_notional=('notional', 'mean'))
                                  .reset_index())
            consolidations = mgr_summary[
                (mgr_summary['max_notional'] > mgr_summary['mean_notional'] * 5) &
                (mgr_summary['n_traders'] >= 2) &
                (mgr_summary['n_trades'] >= 5)
            ]
            already = {r['trade_id'] for r in results}
            for _, cons in consolidations.iterrows():
                sub_df = mgr_df[
                    (mgr_df['manager_id'] == cons['manager_id']) &
                    (mgr_df['date'] == cons['date'])
                ]
                big = sub_df[sub_df['notional'] == sub_df['notional'].max()]
                for _, row in big.iterrows():
                    if row['trade_id'] not in already:
                        results.append({
                            'symbol':         'BATUSDT',
                            'date':           row['date'],
                            'trade_id':       row['trade_id'],
                            'violation_type': 'manager_consolidation',
                            'remarks': (
                                f"Manager {cons['manager_id']}: {int(cons['n_trades'])} trades "
                                f"from {int(cons['n_traders'])} distinct traders, "
                                f"then one large consolidation trade "
                                f"({cons['max_notional']:.2f} vs mean {cons['mean_notional']:.2f} USDT, "
                                f"ratio {cons['max_notional']/cons['mean_notional']:.1f}×)."
                            ),
                        })

    # ── placement_smurfing ─────────────────────────────────────
    wallet_first = df.groupby('wallet_id')['timestamp'].min().reset_index(name='first_seen')
    df2 = df.merge(wallet_first, on='wallet_id', how='left')
    new_wallets = df2[df2['timestamp'] == df2['first_seen']].copy()
    new_wallets['window_10m'] = new_wallets['timestamp'].dt.floor('10min')
    window_count = new_wallets.groupby('window_10m')['wallet_id'].nunique()
    burst_windows = window_count[window_count >= 3].index
    if len(burst_windows) > 0:
        burst_trades = new_wallets[new_wallets['window_10m'].isin(burst_windows)]
        already = {r['trade_id'] for r in results}
        for _, row in burst_trades.iterrows():
            if row['trade_id'] not in already:
                n_new = int(window_count[row['window_10m']])
                results.append({
                    'symbol':         'BATUSDT',
                    'date':           row['date'],
                    'trade_id':       row['trade_id'],
                    'violation_type': 'placement_smurfing',
                    'remarks': (
                        f"Trader {row['wallet_id']} first-ever trade alongside "
                        f"{n_new - 1} other new traders in same 10-min window. "
                        f"Notional: {row['notional']:.2f} USDT. "
                        f"Coordinated initial placement."
                    ),
                })

    print(f"  BAT: {len(results)} total findings")
    return results


bat_results = batusdt_detection(trades['BATUSDT'])
findings.extend(bat_results)
print(f"  → {len(bat_results)} BATUSDT findings queued.\n")

# ============================================================
# STEP 5: DOGE, LTC, SOL — ISOLATION FOREST
# ============================================================

print("=" * 60)
print("STEP 5: DOGE / LTC / SOL — ISOLATION FOREST")
print("=" * 60)

def isolation_forest_detection(sym, tr, mk):
    results = []
    df = tr.copy()
    if df.empty:
        return results

    # ── Feature matrix ─────────────────────────────────────────
    feature_cols = ['quantity_z', 'price_dev_mid', 'wallet_frequency']
    feat_df = (df[feature_cols]
               .replace([np.inf, -np.inf], np.nan)
               .dropna())
    if len(feat_df) < 20:
        print(f"  {sym}: insufficient clean rows ({len(feat_df)}), skipping IF")
        return results

    scaler = StandardScaler()
    X      = scaler.fit_transform(feat_df)
    clf    = IsolationForest(n_estimators=200, contamination='auto', random_state=42)
    clf.fit(X)

    scores = clf.score_samples(X)
    labels = clf.predict(X)

    df_valid                  = df.loc[feat_df.index].copy()
    df_valid['anomaly_score'] = scores
    df_valid['is_anomaly']    = (labels == -1)

    score_threshold = np.percentile(scores, 1)
    anomalies = df_valid[
        df_valid['is_anomaly'] &
        (df_valid['anomaly_score'] < score_threshold)
    ].sort_values('anomaly_score')
    print(f"  {sym}: {len(anomalies)} IF anomalies (top 1% strictest)")

    # ── OHLCV context for pump/dump ────────────────────────────
    mk2 = mk.copy()
    mk2['ts_minute'] = mk2['Date'].dt.floor('min')
    mk2 = mk2.sort_values('ts_minute').reset_index(drop=True)
    mk2['ret']     = mk2['Close'].pct_change()
    mk2['vol_adv'] = mk2['Volume_USDT'].rolling(1440, min_periods=20).mean()
    mk2['vol_z']   = (
        (mk2['Volume_USDT'] - mk2['Volume_USDT'].rolling(20, min_periods=5).mean())
        / mk2['Volume_USDT'].rolling(20, min_periods=5).std().replace(0, np.nan)
    )

    def get_market_window(ts, window_min=10):
        start = ts - pd.Timedelta(minutes=window_min)
        end   = ts + pd.Timedelta(minutes=2)
        return mk2[(mk2['ts_minute'] >= start) & (mk2['ts_minute'] <= end)]

    for _, row in anomalies.iterrows():
        ts  = row['timestamp']
        wid = row['wallet_id']

# ─ Pump and dump ──────────────────────────────────────
        mw = get_market_window(ts)
        if len(mw) >= 8:
            rets      = mw['ret'].dropna()
            pos_run   = int((rets > 0).sum())
            neg_run   = int((rets < 0).sum())
            adv_mean  = mw['vol_adv'].mean()
            vol_ratio = (mw['Volume_USDT'].max() / adv_mean) if adv_mean > 0 else 0
            neg_mag   = abs(rets[rets < 0].sum())
            pos_mag   = abs(rets[rets > 0].sum())
            pump_return       = rets[rets > 0].sum()
            neg_bars          = rets[rets < 0]
            dump_concentrated = (len(neg_bars) <= 2)
            if (pos_run >= 5 and
                neg_run >= 1 and
                vol_ratio > 5 and
                neg_mag > pos_mag * 0.7 and
                pump_return > 0.01 and
                dump_concentrated):
                results.append({
                    'symbol':         sym,
                    'date':           row['date'],
                    'trade_id':       row['trade_id'],
                    'violation_type': 'pump_and_dump',
                    'remarks': (
                        f"IF score {row['anomaly_score']:.3f}. "
                        f"10-min window: {pos_run} rising bars then reversal. "
                        f"Volume {vol_ratio:.1f}× ADV. "
                        f"Pump return {pump_return*100:.2f}%, "
                        f"dump in {len(neg_bars)} bar(s). "
                        f"quantity_z={row['quantity_z']:.2f}, "
                        f"price_dev_mid={row['price_dev_mid']:.3f}."
                    ),
                })
                continue

        # ─ Ramping ────────────────────────────────────────────
        window_wt = (df_valid[df_valid['wallet_id'] == wid]
                     .sort_values('timestamp')
                     .loc[lambda d: d['timestamp'].between(
                         ts - pd.Timedelta(minutes=30),
                         ts + pd.Timedelta(minutes=30))])
        if len(window_wt) >= 5:
            diffs  = np.diff(window_wt['price'].values)
            pct_up = (diffs > 0).sum() / len(diffs)
            if pct_up > 0.70:
                results.append({
                    'symbol':         sym,
                    'date':           row['date'],
                    'trade_id':       row['trade_id'],
                    'violation_type': 'ramping',
                    'remarks': (
                        f"Trader {wid}: {len(window_wt)} trades in 30-min window, "
                        f"{pct_up*100:.0f}% at monotonically rising prices "
                        f"({window_wt['price'].min():.5f}→{window_wt['price'].max():.5f}). "
                        f"IF score {row['anomaly_score']:.3f}."
                    ),
                })
                continue

        # ─ Coordinated pump: 3+ distinct buyers in 2-min window ─
        if row.get('side') == 'BUY':
            sim_buys = df_valid[
                df_valid['timestamp'].between(
                    ts - pd.Timedelta(minutes=2),
                    ts + pd.Timedelta(minutes=2)) &
                (df_valid['side'] == 'BUY') &
                (df_valid['wallet_id'] != wid)
            ]
            if sim_buys['wallet_id'].nunique() >= 3:
                results.append({
                    'symbol':         sym,
                    'date':           row['date'],
                    'trade_id':       row['trade_id'],
                    'violation_type': 'coordinated_pump',
                    'remarks': (
                        f"Trader {wid} buying with "
                        f"{sim_buys['wallet_id'].nunique()} other unique traders "
                        f"in a 2-min window. quantity_z={row['quantity_z']:.2f}. "
                        f"IF score {row['anomaly_score']:.3f}."
                    ),
                })
                continue

        # ─ Generic fallback — only top 20% most anomalous ─────
        score_cutoff = np.percentile(anomalies['anomaly_score'], 20)
        if row['anomaly_score'] < score_cutoff:
            results.append({
                'symbol':         sym,
                'date':           row['date'],
                'trade_id':       row['trade_id'],
                'violation_type': 'wash_trading',
                'remarks': (
                    f"IF score {row['anomaly_score']:.3f} (top-20% anomalous). "
                    f"quantity_z={row['quantity_z']:.2f}, "
                    f"price_dev_mid={row['price_dev_mid']:.3f}, "
                    f"trader_freq={row['wallet_frequency']:.0f}. "
                    f"No specific pump/ramp/coordinated pattern confirmed."
                ),
            })

    print(f"  {sym}: {len(results)} confirmed findings")
    return results


for sym in ['DOGEUSDT', 'LTCUSDT', 'SOLUSDT']:
    res = isolation_forest_detection(sym, trades[sym], market[sym])
    findings.extend(res)
    print(f"  → {len(res)} {sym} findings queued.\n")

# ============================================================
# STEP 6: BTC & ETH — DEEP ANALYSIS
# ============================================================

print("=" * 60)
print("STEP 6: BTC / ETH — DEEP ANALYSIS")
print("=" * 60)

def btc_eth_detection(sym, tr, mk):
    results = []
    df = tr.copy()
    if df.empty:
        return results

    # ── Intraday z-score (already in df, tighter threshold) ───
    intraday_flags = df[df['intraday_z'].abs() > 3.5].copy()
    print(f"  {sym}: {len(intraday_flags)} intraday_z > 3.5 candidates")

    # ── session_id-based wash detection ───────────────────────
    # Same session_id appearing on both BUY and SELL sides within
    # the same day is a strong wash signal without needing a
    # counterparty column.
    wash_results = []
    if 'session_id' in df.columns and 'side' in df.columns:
        session_sides = (df.groupby(['session_id', 'date'])['side']
                          .apply(set).reset_index(name='sides'))
        wash_sessions = session_sides[
            session_sides['sides'].apply(lambda s: 'BUY' in s and 'SELL' in s)
        ]
        if len(wash_sessions) > 0:
            wash_ids = set(wash_sessions['session_id'])
            wash_trades = df[df['session_id'].isin(wash_ids)].copy()
            # Confirm: buy_qty ≈ sell_qty within the session
            for (sess, date), sdf in wash_trades.groupby(['session_id', 'date']):
                buy_qty  = sdf[sdf['side'] == 'BUY']['quantity'].sum()
                sell_qty = sdf[sdf['side'] == 'SELL']['quantity'].sum()
                if min(buy_qty, sell_qty) == 0:
                    continue
                ratio = min(buy_qty, sell_qty) / max(buy_qty, sell_qty)
                if ratio > 0.85:   # buy ≈ sell within 15%
                    price_range = sdf['price'].max() - sdf['price'].min()
                    price_mid   = sdf['price'].mean()
                    for _, row in sdf.iterrows():
                        wash_results.append({
                            'symbol':         sym,
                            'date':           date,
                            'trade_id':       row['trade_id'],
                            'violation_type': 'wash_trading',
                            'remarks': (
                                f"Session {sess}: BUY qty {buy_qty:.4f} ≈ "
                                f"SELL qty {sell_qty:.4f} (ratio {ratio:.3f}) "
                                f"on {date}. Price range {price_range:.6f} "
                                f"around mid {price_mid:.6f}. "
                                f"Near-zero net position — wash trading."
                            ),
                        })
        print(f"  {sym}: {len(wash_results)} session-based wash findings")

    # ── Layering echo: rapid direction reversal per trader ─────
    layering_results = []
    if 'side' in df.columns:
        ds = df.sort_values(['wallet_id', 'timestamp'])
        ds['prev_side'] = ds.groupby('wallet_id')['side'].shift(1)
        ds['prev_ts']   = ds.groupby('wallet_id')['timestamp'].shift(1)
        ds['gap_s']     = (ds['timestamp'] - ds['prev_ts']).dt.total_seconds()
        reversals = ds[
            (ds['side'] != ds['prev_side']) &
            (ds['gap_s'] <= 300) &
            ds['prev_side'].notna()
        ]
        rev_counts = (reversals.groupby(['wallet_id', 'date'])
                               .size().reset_index(name='rev_count'))
        echo_wallets = rev_counts[rev_counts['rev_count'] >= 3]['wallet_id'].unique()
        echo_trades  = df[df['wallet_id'].isin(echo_wallets)]
        for _, row in echo_trades.iterrows():
            layering_results.append({
                'symbol':         sym,
                'date':           row['date'],
                'trade_id':       row['trade_id'],
                'violation_type': 'layering_echo',
                'remarks': (
                    f"Trader {row['wallet_id']}: ≥3 BUY↔SELL reversals "
                    f"within 5-min gaps on {row['date']}. "
                    f"Consistent with layering echo pattern."
                ),
            })
        print(f"  {sym}: {len(layering_results)} layering echo findings")

# ── Spoofing proxy: 加强版 ────────────────────────────────
    spoofing_results = []
    mk2 = mk.copy()
    mk2['ts_minute']   = mk2['Date'].dt.floor('min')
    mk2 = mk2.sort_values('ts_minute').reset_index(drop=True)
    mk2['bar_return']  = (mk2['Close'] - mk2['Open']) / mk2['Open'].replace(0, np.nan)
    mk2['next_return'] = mk2['bar_return'].shift(-1)
    mk2['prev_return'] = mk2['bar_return'].shift(1)
    mk2['vol_z'] = (
        (mk2['Volume_USDT'] - mk2['Volume_USDT'].rolling(120).mean())
        / mk2['Volume_USDT'].rolling(120).std().replace(0, np.nan)
    )
    mk2['reversal_ratio'] = (mk2['next_return'] / mk2['bar_return'].replace(0, np.nan)).abs()
    spoof_bars = mk2[
        (mk2['bar_return'].abs() > 0.005) &
        (mk2['bar_return'] * mk2['next_return'] < 0) &
        (mk2['reversal_ratio'] > 0.8) &
        (mk2['vol_z'] > 3) &
        (mk2['prev_return'].abs() < 0.003)
    ]
    spoof_minutes = set(spoof_bars['ts_minute'].values)
    spoof_trades = df[df['ts_minute'].isin(spoof_minutes)].copy()
    spoof_trades = spoof_trades[spoof_trades['quantity_z'] > 1.5]
    if 'side' in spoof_trades.columns and len(spoof_trades) > 0:
        spoof_bar_info = spoof_bars[['ts_minute', 'bar_return']].set_index('ts_minute')
        spoof_trades = spoof_trades.merge(spoof_bar_info, on='ts_minute', how='left')
        spoof_trades['expected_side'] = np.where(
            spoof_trades['bar_return'] > 0, 'BUY', 'SELL'
        )
        spoof_trades = spoof_trades[
            spoof_trades['side'] == spoof_trades['expected_side']
        ]
    for _, row in spoof_trades.iterrows():
        bar_ret = row.get('bar_return', 0)
        spoofing_results.append({
            'symbol':         sym,
            'date':           row['date'],
            'trade_id':       row['trade_id'],
            'violation_type': 'spoofing',
            'remarks': (
                f"Bar spike {bar_ret*100:+.3f}% fully reversed next bar (vol_z>3). "
                f"Trader {row['wallet_id']} placed {row['side']} "
                f"(opposite to spike direction) with quantity_z={row['quantity_z']:.2f}. "
                f"Pattern consistent with spoofing."
            ),
        })
    print(f"  {sym}: {len(spoofing_results)} spoofing findings (tightened)")

    # ── Combine and dedup ──────────────────────────────────────
    all_results = wash_results + layering_results + spoofing_results
    seen = set()
    deduped = []
    for r in all_results:
        if r['trade_id'] not in seen:
            seen.add(r['trade_id'])
            deduped.append(r)

    print(f"  {sym}: {len(deduped)} findings after dedup")
    return deduped


for sym in ['BTCUSDT', 'ETHUSDT']:
    res = btc_eth_detection(sym, trades[sym], market[sym])
    findings.extend(res)
    print(f"  → {len(res)} {sym} findings queued.\n")

# ============================================================
# STEP 7: XRPUSDT — END-OF-SESSION / RAMPING
# ============================================================

print("=" * 60)
print("STEP 7: XRPUSDT — END-OF-SESSION / RAMPING")
print("=" * 60)

def xrpusdt_detection(tr):
    results = []
    df = tr.copy()
    if df.empty:
        return results

    # ── Close-window: 23:50–00:00 ─────────────────────────────
    df['in_close'] = df['hour'].eq(23) & df['minute'].ge(50)
    daily_vol      = df.groupby('date')['notional'].sum().reset_index(name='daily_notional')
    df = df.merge(daily_vol, on='date', how='left')
    df['pct_daily'] = df['notional'] / df['daily_notional'].replace(0, np.nan)

    close_trades = df[df['in_close'] & (df['pct_daily'] > 0.20)]
    print(f"  Close-window trades (>20% day vol): {len(close_trades)}")
    for _, row in close_trades.iterrows():
        results.append({
            'symbol':         'XRPUSDT',
            'date':           row['date'],
            'trade_id':       row['trade_id'],
            'violation_type': 'ramping',
            'remarks': (
                f"Trade in close window (23:50–00:00) is "
                f"{row['pct_daily']*100:.1f}% of day total volume "
                f"({row['notional']:.2f} / {row['daily_notional']:.2f} USDT). "
                f"End-of-session price influence."
            ),
        })

    # ── Ramping: per trader, monotonically rising prices ──────
    df_s = df.sort_values(['wallet_id', 'timestamp'])
    for (wallet, date), wdf in df_s.groupby(['wallet_id', 'date']):
        if len(wdf) < 5:
            continue
        prices = wdf['price'].values
        diffs  = np.diff(prices)
        pct_up = (diffs > 0).sum() / len(diffs)
        if pct_up > 0.70:
            for _, row in wdf.iterrows():
                results.append({
                    'symbol':         'XRPUSDT',
                    'date':           date,
                    'trade_id':       row['trade_id'],
                    'violation_type': 'ramping',
                    'remarks': (
                        f"Trader {wallet}: {len(wdf)} trades on {date}, "
                        f"{pct_up*100:.0f}% at monotonically rising prices "
                        f"({prices.min():.5f}→{prices.max():.5f} XRP). "
                        f"Artificially advancing the bid."
                    ),
                })

# ── Chain layering (sequential BUY wallets at rising price) ─
    if 'side' in df.columns:
        buys = (df[df['side'] == 'BUY']
                .sort_values('timestamp')
                .reset_index(drop=True))
        buys['next_wallet'] = buys['wallet_id'].shift(-1)
        buys['next_price']  = buys['price'].shift(-1)
        buys['next_ts']     = buys['timestamp'].shift(-1)
        buys['gap_s']       = (buys['next_ts'] - buys['timestamp']).dt.total_seconds()
        hops = buys[
            (buys['wallet_id'] != buys['next_wallet']) &
            (buys['next_price'] > buys['price']) &
            buys['gap_s'].between(0, 180)
        ].copy()
        chains = []
        hops_list = hops.reset_index(drop=True)
        for i in range(len(hops_list) - 1):
            row_i  = hops_list.iloc[i]
            row_i1 = hops_list.iloc[i + 1]
            if row_i['next_wallet'] != row_i1['wallet_id']:
                continue
            wallets = {row_i['wallet_id'], row_i['next_wallet'], row_i1['next_wallet']}
            if len(wallets) < 3:
                continue
            total_gap = (row_i1['next_ts'] - row_i['timestamp']).total_seconds()
            if total_gap > 300:
                continue
            if not (row_i1['next_price'] > row_i['next_price'] > row_i['price']):
                continue
            chains.append((row_i, row_i1))
        already = {r['trade_id'] for r in results}
        for row_i, row_i1 in chains:
            for row in [row_i, row_i1]:
                if row['trade_id'] not in already:
                    already.add(row['trade_id'])
                    results.append({
                        'symbol':         'XRPUSDT',
                        'date':           row['date'],
                        'trade_id':       row['trade_id'],
                        'violation_type': 'chain_layering',
                        'remarks': (
                            f"3-hop chain: {row_i['wallet_id']} → "
                            f"{row_i['next_wallet']} → {row_i1['next_wallet']}. "
                            f"Prices: {row_i['price']:.5f} → {row_i['next_price']:.5f} → "
                            f"{row_i1['next_price']:.5f}. "
                            f"Total chain time: "
                            f"{(row_i1['next_ts']-row_i['timestamp']).total_seconds():.0f}s."
                        ),
                    })

    # ── Manager consolidation (uses manager_id) ────────────────
    if 'manager_id' in df.columns:
        mgr = df[df['manager_id'].notna() & (df['manager_id'] != '')].copy()
        if len(mgr) > 0:
            mgr_sum = (mgr.groupby(['manager_id', 'date'])
                          .agg(n_trades=('trade_id', 'count'),
                               n_traders=('wallet_id', 'nunique'),
                               max_notional=('notional', 'max'),
                               mean_notional=('notional', 'mean'))
                          .reset_index())
            cons = mgr_sum[
                (mgr_sum['max_notional'] > mgr_sum['mean_notional'] * 5) &
                (mgr_sum['n_traders'] >= 2) &
                (mgr_sum['n_trades'] >= 5)
            ]
            already = {r['trade_id'] for r in results}
            for _, c in cons.iterrows():
                sub_mgr = mgr[(mgr['manager_id'] == c['manager_id']) &
                               (mgr['date'] == c['date'])]
                big = sub_mgr[sub_mgr['notional'] == sub_mgr['notional'].max()]
                for _, row in big.iterrows():
                    if row['trade_id'] not in already:
                        results.append({
                            'symbol':         'XRPUSDT',
                            'date':           row['date'],
                            'trade_id':       row['trade_id'],
                            'violation_type': 'manager_consolidation',
                            'remarks': (
                                f"Manager {c['manager_id']}: {int(c['n_trades'])} trades "
                                f"from {int(c['n_traders'])} traders, then consolidation "
                                f"trade {c['max_notional']:.2f} USDT vs mean "
                                f"{c['mean_notional']:.2f} USDT ({c['max_notional']/c['mean_notional']:.1f}×)."
                            ),
                        })

    print(f"  XRP: {len(results)} total findings")
    return results


xrp_results = xrpusdt_detection(trades['XRPUSDT'])
findings.extend(xrp_results)
print(f"  → {len(xrp_results)} XRPUSDT findings queued.\n")

# ============================================================
# STEP 8: DEDUPLICATE + BUILD submission.csv
# ============================================================

print("=" * 60)
print("STEP 8: BUILD SUBMISSION")
print("=" * 60)

VTYPE_PRIORITY = [
    'peg_break', 'wash_volume_at_peg',
    'aml_structuring', 'coordinated_structuring',
    'threshold_testing', 'placement_smurfing',
    'chain_layering', 'manager_consolidation',
    'pump_and_dump', 'coordinated_pump',
    'round_trip_wash', 'ramping',
    'layering_echo', 'spoofing',
    'wash_trading',
]

def vtype_rank(vt):
    try:
        return VTYPE_PRIORITY.index(vt)
    except ValueError:
        return len(VTYPE_PRIORITY)

seen = {}
for f in findings:
    tid = f['trade_id']
    if tid not in seen or vtype_rank(f['violation_type']) < vtype_rank(seen[tid]['violation_type']):
        seen[tid] = f

final   = list(seen.values())
elapsed = time.time() - START_TIME

sub = (pd.DataFrame(final)[['symbol', 'date', 'trade_id', 'violation_type', 'remarks']]
         .sort_values(['symbol', 'date', 'trade_id'])
         .reset_index(drop=True))

sub.to_csv('submission.csv', index=False)

print(f"\n✓ submission.csv written — {len(sub)} rows")
print(f"  Runtime: {elapsed:.1f}s")
print(f"\n  Violation type breakdown:")
print(sub['violation_type'].value_counts().to_string())
print(f"\n  Symbol breakdown:")
print(sub['symbol'].value_counts().to_string())
print(f"\n  First 10 rows:")
print(sub.head(10).to_string(index=False))