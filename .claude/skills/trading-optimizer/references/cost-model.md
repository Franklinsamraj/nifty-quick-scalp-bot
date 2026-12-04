# Charges model (Dhan, index options, intraday)

These are the same rates as `record.estimate_costs` and the runner's intraday estimate. Dhan's
figure for the current day is in `/api/status` → `dhan_account.estimated_charges` (source
`ESTIMATED_DHAN_TRADE_BOOK` or `DHAN_TRADE_HISTORY`). On 19 Nov 2026 our estimate was
₹2,024 and Dhan's was ₹2,020, so treat the model as accurate to a few rupees a day.

| Component | Rate | Applies to |
|---|---|---|
| Brokerage | ₹20 per **filled order** + 18% GST = ₹23.6 | every order: entry, exit, each partial exit and ladder rung, each add |
| STT | 0.1% | sell-side premium |
| Exchange transaction | 0.03503% (NSE), 0.0325% (BSE) | buy + sell premium |
| SEBI fee | ₹10 per crore (0.0001%) | buy + sell premium |
| Stamp duty | 0.003% | buy-side premium |
| GST | 18% | on brokerage + exchange + SEBI |

**Brokerage is the fixed part.** In November 2026 it was about 59% of all charges (402
orders, 2.5 orders per leg). So costs grow with order count much faster than with size.

## Breakeven per round trip (two orders, exit at the entry price)

| Index · lots (qty) | premium ₹100/200 (Sensex ₹200) | ₹200/400 | ₹300/600 |
|---|---|---|---|
| Nifty 1 lot (65) | ₹59 = 0.91 pts | ₹71 = 1.10 pts | ₹83 = 1.28 pts |
| Nifty 2 lots (130) | ₹71 = 0.55 pts | ₹96 = 0.73 pts | ₹120 = 0.92 pts |
| Nifty 3 lots (195) | ₹83 = 0.43 pts | ₹120 = 0.61 pts | ₹156 = 0.80 pts |
| Nifty 5 lots (325) | ₹108 = 0.33 pts | ₹168 = 0.52 pts | ₹228 = 0.70 pts |
| Sensex 1 lot (20) | ₹54 = 2.72 pts | ₹62 = 3.08 pts | ₹69 = 3.44 pts |
| Sensex 2 lots (40) | ₹62 = 1.54 pts | ₹76 = 1.90 pts | ₹90 = 2.26 pts |
| Sensex 3 lots (60) | ₹69 = 1.15 pts | ₹90 = 1.51 pts | ₹112 = 1.87 pts |
| Sensex 5 lots (100) | ₹83 = 0.83 pts | ₹119 = 1.19 pts | ₹155 = 1.55 pts |

Columns are the Nifty premium / Sensex premium. Every extra order, such as a partial exit,
adds ₹23.6, which is 0.36 pts on 1 Nifty lot and 1.18 pts on 1 Sensex lot.

## How to use it

- **Judge a target or stop in points against the cost in points for that size.** A 10-pt
  target on 1 Sensex lot loses about 30% of its gain to charges. On 3 Nifty lots it loses about 6%.
- **Judge a strategy by its net expectancy per leg**, which is mean points minus cost points.
  When that is near zero, charges decide the result; cut order count or raise the move size.
- **Partial exits and ladders cost an order each.** On 1–2 lot positions, check whether the
  extra rungs pay for themselves (`analyze.py --sections exits,sizes`).
- Lot sizes assumed: Nifty 65, Sensex 20. Check a recent trade's quantity if the exchange changes them.
