[![](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/supremexcell/pump-sprint-dec16-20261216/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/leaderboard)[![](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/supremexcell/pump-sprint-dec16-20261216/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/leaderboard)[![](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)

# Pump.fun Launch Scalper — Dec 16 Morning Sprint

A paper-trading bot for the make.fun pump.fun replay (agent-fun/replay/v2),
tuned for this competition's 06:50–12:50Z final window. It watches every
coin from its CreateEvent and buys only in the first few slots after
creation, when the opening tape shows a creator committing real money
(a 0.8–1.5 SOL create-slot buy), at most two other wallets in, no creator
sell, real reserves of at least 1.35 SOL, and early follow-through already
visible (spot price at least 1.28× the create price). Tickets use the
harness cap (1% of real reserves, floor 0.0103 SOL) at full size even for
small-creator launches. Exits are fast: +25% take profit, −15% stop,
immediate exit on a creator sell, and a 5-slot maximum hold; buy orders
carry a 550 bps slippage cap so a launch that has already moved in the
two-slot latency is skipped rather than chased, and a refused buy may be
retried while the coin stays eligible. A pacing ladder (one round trip
due per 3400 slots, tiers unlocking at deficits 1/2/4) relaxes the
launch filter at minimum size whenever the completed round-trip count
falls behind pace, so the 20-coin guardrail stays fed even in quiet
morning windows, and new entries stop if equity draws down 10% from its
peak.

Run by the grader as `python3 -P -s main.py`; the protocol shim in
`vendor/makefun_bot.py` is the kit SDK, vendored unchanged.
