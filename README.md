# Solana 1H Bars Sprint: Free 72h Net PnL Challenge

[![make.fun bounty](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397.svg)](https://make.fun/c/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
[![rank](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/TINYIUS/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/rank.svg)](https://make.fun/c/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
[![reward](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/TINYIUS/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/reward.svg)](https://make.fun/c/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)

Entry for the make.fun bounty "Solana 1H Bars Sprint: Free 72h Net PnL
Challenge": a long-only, unleveraged paper-trading bot over seven Solana
ecosystem tokens on 1-hour bars, scored on forward 72h net PnL against an
equal-weight buy-and-hold baseline.

Approach (`main.py`, Python standard library only, deterministic, no network):
a majors-tilted starter basket, then 12-hour rebalances ranking tokens by
volatility-adjusted 8/16/32-bar momentum with penalties for overextension,
recent crashes and pool impact. Gross exposure follows market regime
(median momentum and breadth) with a crash check and drawdown brake;
positions have stop-loss, hard stop and trailing take-profit exits, a
post-exit cooldown, turnover filters and slippage caps. Per-token weight is
capped below the 25% limit to leave room for fill-price moves.
