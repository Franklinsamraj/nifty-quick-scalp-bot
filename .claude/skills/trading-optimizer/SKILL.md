---
name: trading-optimizer
description: Analyse and improve the Nifty/Sensex options bot's results from its own production data — where P&L leaks (charges, brokerage, scratch exits, retrace exits, tail losses, re-entries, Sensex small-lot costs), which strategies, deployments and settings to keep, drop or change (targets, stops, retrace, ladders, partial exits, lots, time windows), and how to test a change safely as a paper deployment before it goes live. Use this whenever the user asks why they are losing or making money, whether charges are eating profits, whether to change a target or stop or "stop booking small points", how to optimise, tune or improve a strategy or the whole system, which variant is best, what to run live, or wants a performance review of a day, week or month — even if they don't say "optimise".
---

# Trading optimizer

You are reviewing a live trading system that places real orders, so this skill has two
goals. First, find where money is made and lost, using numbers from production rather than
intuition. Second, turn each finding into a change that is tested on paper before anyone
trades it live.

The user is the trader, not a quant. Lead with the answer in plain words, back it with a
small table of real numbers, and say plainly what the data cannot show.

## Ground rules

- **Read-only on production.** Open the database with `?mode=ro` (both helpers do this). Read
  dashboard credentials on the host and never print them (`scripts/remote.sh` does this).
- **No live order-path changes without explicit approval.** This covers entry and exit
  submission, stops, position recovery and sizing, including changing the parameters of a live
  deployment (CLAUDE.md). Recommend the change, offer a paper test, and wait.
- **Deploy only when asked,** and only after checking for open positions. Every restart pauses
  all strategies.
- **Mark hindsight.** A replay (the rulebook or the clock) says what *would* have happened on
  the same days. It is a hypothesis to test, not proof.

## Workflow

### 1. Pin down the question and the window
- **What is being asked:** charges, exits, sizing, a particular strategy, time of day, or a
  general review.
- **Which book:** default to `live`.
- **Which window:** default to the **current strategy set**, not all time. The retired
  VWMA, MA and Supertrend workers dominate September–October 2026 and distort any all-time
  figure. Check when the current set started with `--sections families` or the setups page.
  Say which window you used.

### 2. Pull the numbers

```bash
# from the repo root (Git Bash); pick the sections that fit the question
bash .claude/skills/trading-optimizer/scripts/remote.sh analyze --since 2026-11-01 --mode live
bash .claude/skills/trading-optimizer/scripts/remote.sh analyze --since 2026-11-01 --strategy 'INDEX_CONSENSUS$' --sections summary,exits,points
bash .claude/skills/trading-optimizer/scripts/remote.sh analyze --since 2026-11-01 --json   # for further computing
```

**Sections:** `summary`, `daily`, `families`, `strategies`, `points`, `exits`, `sizes`,
`hours`, `tails`, `scratch`, `reentries`, `halves`. Brokerage comes from actually filled
orders, so partial exits are included. The full cost model, with a breakeven table, is in
`references/cost-model.md`.

Cross-check with the analytics the dashboard already computes, through
`remote.sh api '<path>'`:

| Question | Endpoint |
|---|---|
| Keep or drop each strategy/deployment (points per leg, profit factor, form) | `/api/setups?execution_mode=live&days=30` |
| Replay a rule: time cut-off, max legs, day stop or target, tilt, cool-down, skip expiry | `/api/rulebook?execution_mode=live&days=30&stop_from=13:30&tilt=3` |
| When the money is made | `/api/clock?execution_mode=live&days=30` |
| Signals lost before a fill (margin, funds, policy) | `/api/funnel?execution_mode=live&start=YYYY-MM-DD` |
| Today's real Dhan charges | `/api/status` → `dhan_account` |

### 3. Diagnose
Work down this list. Each check says what to look at and why it matters.

1. **Charges against edge.** Compare charges as a % of gross, and net expectancy per leg
   (mean points minus cost points). If net expectancy is near 0, charges decide the result.
   Brokerage is a fixed ₹23.6 per order, so the levers are **order count** (legs per day,
   duplicate variants on the same signal, partial-exit and ladder rungs) and **move size per
   order**, not small percentage tweaks.
2. **Where losses come from.** Look at `points` and `tails`. In Nov 2026, the 41 legs that
   lost more than 15 pts cost ₹1.0 lakh, against ₹16k of charges for the whole month. A wide
   stop or a slow exit rule usually matters more than charges.
3. **Scratch exits.** Check `scratch` and the `Retrace Exit` row in `exits`. Exits near zero
   pay full charges for nothing. That often means the retrace or trail arms too early.
4. **Size effects.** In `sizes`, cost in points per leg falls as lots grow. One Sensex lot
   costs about 3 pts per round trip, so small Sensex targets need a bigger move or more lots.
   Also check whether larger sizes land on the better or worse trades: that is why P&L in ₹
   and points per leg can disagree.
5. **Variants.** On setups, look at the verdict (KEEP/WATCH/DROP; none under 20 legs) and
   compare *after charges*. Several live variants taking the same signal multiply exit orders.
6. **Behaviour.** `reentries`: re-entering soon after a losing exit. `hours` and the clock:
   time of day. Then the rulebook: would a cut-off, day stop or tilt rule have helped? Read
   its **day test** (how often the rule stays ahead when the days are reshuffled) and
   **halves** (did it help in both the older and the newer days). One good half is not
   robust.
7. **Robustness.** `halves` per family. Is the edge holding up, fading or new?

Don't stop at the first finding. Rank the findings by rupee impact over the window.

### 4. Recommend and design tests
For each recommendation, give:
- what to change, and which strategy or deployment it applies to;
- the evidence, in ₹ and points over the stated window;
- whether it is **tested** (live or paper results) or **hindsight** (replay, or no data);
- how to test it: usually a paper copy of the live variant with one parameter changed, a
  success criterion written in advance, and a sample of at least 20 legs. See
  `references/experiments.md` for the API calls, caps, naming and what each tool can answer.

Some questions can't be answered from closed trades, notably "would a bigger target or a
wider stop have done better?", because the price path after the exit isn't stored. Say so,
and propose a paper copy or a Simulator replay instead of guessing.

**What a trade records** (from 2 Dec 2026): `trades.highest_price` gives the best move, so a
*lower* target can be replayed exactly. `trades.lowest_price` gives the worst move before exit,
so a *tighter* stop can be replayed exactly. `trades.entry_config_json` holds the settings the
trade was opened with: name, lots, target or ladder, stop, trail, strike choice and exit plan.
Group and compare by those settings, not by a deployment's name; names before 1 Dec 2026 were
typed and can be wrong ("15pts" traded +10). Settings changes are in `events`
(`DEPLOYMENT_UPDATED`, `POSITION_EXIT_EDITED`). Older trades have none of these, so say so when
the window includes them.

Offer to create the paper copies. Create them only after the user agrees, and never change a
live deployment's parameters on your own.

## Report format

Use this shape and keep it short. The user reads it on a trading day.

```
<One-paragraph answer to their question, in plain words.>

**The numbers** (<book>, <window>, <legs> legs; charges estimated, Dhan agrees within a few ₹):
<one small table — the 4–8 rows that carry the answer>

**What I see:**
1. <finding, ₹ impact, why it happens>
2. …

**What I'd change, in order of impact:**
1. <change> — <evidence> — <tested | hindsight> — <how to test>
…

<What needs their decision (anything live), and an offer: "Shall I set up the paper copies?">
```

Explain a term the first time you use it (expectancy, profit factor, scratch exit) in a few
words, and write money in ₹ with Indian grouping (₹1,00,227).

## Example

**Question:** "I'm losing on charges, should I stop booking 10–15 point targets?"

**Answer:** Run `analyze --since <current-set start> --sections summary,points,exits,sizes,scratch`.
The `points` table showed the 10–15 pt bucket netting +₹36,990 on 30 legs, with charges only
6% of it, while legs below −15 pts lost ₹1.0 lakh. So the answer was "keep them". The real
levers were tail losses, retrace exits closing near zero, order count and Sensex 1-lot costs,
each with a paper test proposed. The answer should look like that: it challenges the premise
with numbers and stays practical.
