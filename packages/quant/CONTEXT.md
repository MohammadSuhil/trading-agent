# ta_quant — orientation

Bars in, ranked trade plans out. **Zero LLM calls.** Every number on a card is
computed here; the LLM layer (M5) only selects among these and explains them.

Signatures: [docs/CODEMAP.md](../../docs/CODEMAP.md) § packages/quant.

| Module | Owns | Notes |
| --- | --- | --- |
| `pipeline.py` | `run_nightly`, `build_panel`, `score_universe`, `infer_regime`, `sector_aggregates` | **Pure** (frames in, frames out). Order: factors+trend → sector aggregates → hard gates → composite → barriers → risk gates + sizing → record |
| `nightly.py` | `execute_nightly`, `load_panel_inputs`, `persist`, `as_of_for` | All DB I/O for the run. Dedupes bars on `(symbol, d)`. `LOOKBACK_SESSIONS = 420`. `current_portfolio()` is empty until the M2 ledger exists |
| `factors/price.py` | `add_price_factors` | ~20 factors (target ~70). Polars `over("symbol")`, strictly trailing windows — a centred window would leak |
| `trend.py` | `add_trend_states`, `nw_lag` | Drift = HAC (Newey-West) t-stat of mean log return, not OLS slope |
| `regime.py` | `regime_series`, `regime_on`, `classify`, `apply_hysteresis` | Index rules on **Nifty 500** (ADR-0004): BEAR / HIGH_VOL / BULL / SIDEWAYS → TREND_DOWN / HIGH_VOL / TREND_UP / CHOP; RISK-26 hysteresis (tighten now, loosen after 3). **Live entry block** (ADR-0006): `EntryBlock` vetoes new buys while the index regime is bear/sideways; `nightly.LIVE_ENTRY_BLOCK`. Caps still follow `pipeline.infer_regime` (breadth). Frozen control never blocked |
| `barriers.py` | `build_path_library`, `estimate_barriers`, `BarrierModel`, `BarrierEstimate`, `known_paths` | `known_paths` = the one PIT cut (`exit_d <= d`, last 252 exit sessions) shared by live and backtest (ADR-0003). **Build one `BarrierModel` per session** and call `.estimate(atr_pct)` per candidate — per-candidate `estimate_barriers` was 92% of backtest time; a test caps cells computed per session |
| `barriers.py` (cont.) | `build_path_library`, `estimate_barriers`, `BarrierEstimate` | Empirical, one Dirichlet over target/stop/time; pessimistic same-bar → DOWN; refuses when thin |

**Reads:** `md.bars_1d`, `md.index_members`, `md.index_1d` (Nifty 500 OHLC, via `query_pit`), `ev.positions`
(open book). **Writes:** `md.sector_daily`, `md.trend_1d`, `md.breadth_daily`, `ev.recommendations`,
`ev.rejections`, `md.regime_daily` (nightly, non-replay: the informational index regime), `ev.backtest_runs`
(every control or regime-filter backtest, one row per line, keyed by window — stats + simulation + curve,
I-29), `ev.equity_daily` / `ev.outcomes` (latest FROZEN_CONTROL backtest only — regime-filter and
DETERMINISTIC backtests never write them, I-28). `ev.simulation` / `ev.backtest_variants` are deprecated.

**Replay caveat:** `md.index_members` holds dated snapshots from 2026-10-31 on, so a PIT replay of an
earlier session sees no membership and yields no cards. Backtests use the current snapshot for all
dates instead (survivorship — see M3 known traps).

**Empty placeholders:** `backtest/` (M3), `ml/` (M10), `screener/`.

**Known state:** the per-candidate EDGE term is 0.0 until ≥ 30 own trades resolve,
so tonight's cards are honestly "no demonstrated edge". `infer_regime` is a
four-threshold stand-in for the M10 HMM.

**Paper book exits (`nightly.step_paper_book` & `intraday.step_intraday_book`):**
`barrier_hit=UP` only when the bar's high touched the stored execution target (filled at target).
A SELL card closed at the close is `SIGNAL_SELL`/`ROTATE`/`VERTICAL`, never UP — the SWING
profit-take is `PROFIT_TAKE`, not `TARGET_REACHED` (ledger events ≤ seq 8 from 2026-11-17 still
carry the old UP label). `screen_session_v2` tests the stop on the bar **low**, matching the book.
Cards and `/api/portfolio` display realistic structural milestone targets & R:R via
`realistic_display_target` (~2R SWING, ~3R POSITIONAL), while POSITIONAL rows in `ev.positions`
keep the `entry × target_multiple` (5.0x) runner ceiling and use `runner_stage_rules` for
progressive profit protection: **17% trail + 200-DMA** early in the trade, tightening to
**12% trail + 50-DMA** once price reaches the first structural target (`+27%` / ~3R,
`profit_lock_gain_pct`) and **12% trail + 20-DMA** on climax extension (`+60%`, `climax_gain_pct`)
across 15m intraday candles, EOD screens, and historical backtests. The EOD paper book
iterates chronologically over all bars `opened < d <= res.d` and `execute_nightly` backfills
any missed sessions in `pending_sessions`.

**Tests:** `tests/test_market_regime.py`, `tests/test_action_semantics.py`. **No
golden vectors for factors or trend yet** — the biggest hole in the suite (M2).

**Before changing:**
- Barrier geometry must match the trade (stop at −1.5 ATR ⇒ measure P(touch −1.5 ATR)).
- Gate candidates sequentially against a growing book, never the starting one.
- Corporate actions are not adjusted yet: any return/MA/ATR crossing a split is wrong.
