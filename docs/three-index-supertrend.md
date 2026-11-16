# Three-Index Supertrend

**28 October update:** Nifty N2 is now [Nifty ST](n2-nifty-st.md), using only
Nifty 5m and 3m Supertrends for arming. Its former three-index entry requirements
below are superseded. Sensex S2 now requires **all three indices on both 5m and
3m** (six aligned completed ST 21,1 checks), followed by the same two 1m option
checks. S2's default exit is Sensex index 3m, independent of the new 5m entry
checks. Its exit selector contains only ST (21,1) choices for Sensex index,
held strike, or opposite strike at 1m, 3m, and 5m. The dashboard presents eight
entry conditions per side.

Two independent dashboard cards: **Nifty Three-Index Supertrend** and
**Sensex Three-Index Supertrend**. Strategy IDs are `NIFTY_INDEX_CONSENSUS`
and `SENSEX_INDEX_CONSENSUS`. Both start paused in paper mode, following the
existing restart policy. Bank Nifty is a signal source only.

The index gate uses completed, aligned 3-minute Supertrend candles with Wilder
ATR, period 21 and multiplier 1. Both Nifty and Sensex require Nifty, Sensex
and Bank Nifty to align (3/3). Index alignment only arms the side.
For Sensex S2, the latest completed aligned 5-minute and 3-minute Sensex/Bank
Nifty Supertrends select and hold the CALL or PUT direction. Sensex and Bank
Nifty 1-minute candles are not entry conditions. Entry occurs when the selected
option is green while the opposite option is red on aligned fresh completed
1-minute candles. A later 5-minute or 3-minute direction change
updates or clears the arm. Nifty N2 retains its own staged entry behavior.

N2 accepts new entries from **09:15:00 through 14:59:59 IST** when it is
resumed; the operator controls its effective start with Start/Pause. S2 keeps
its **09:31:00 through 14:59:59 IST** entry window.
Their Supertrends use preceding-session candles as the warm-up required for
ST(21,1), but only a fresh completed current-session candle may authorize an
entry.
While an N2/S2 position is open, its latest configured entry lots are the
dynamic target size. If the held size is lower, the strategy re-enters exactly
the missing whole lots (for example, target 5 minus held 3 adds 2). Updating
entry lots during an open trade updates this target immediately; lowering the
target never forces an exit. Re-entry does not wait for a fresh full alignment and needs
the current completed 5-minute and 3-minute direction to remain aligned with
the held side, the selected direction's latest completed same-day 1-minute
option Supertrend to remain green, a current quote, and the normal risk gate.
The opposite strike is not part of this partial re-entry check. Re-entry is
also disabled at and after 15:00.
History is warmed from the preceding seven calendar days and backfilled
after feed reconnection.

Buy the nearest-expiry CALL immediately below spot or PUT immediately above
spot, using 50-point Nifty and 100-point Sensex spacing. For Nifty spot between
23050 and 23100, select 23050 CALL and 23100 PUT. At an exact strike choose
the adjacent strike on each side (23100 spot: 23050 CALL and 23150 PUT).
Refresh strikes while
flat and require a recent index and selected-option quote before entry.
Keep the selected contract while the position is open.

Choose a Supertrend exit rule under Entry and exit settings:

- **Nifty two-of-three 1-minute reversal** (Nifty default): evaluate the
  completed 1-minute Supertrends of Nifty, the held strike, and the opposite
  strike. Exit when any two oppose the held trade. For a CALL, red Nifty, red
  held CALL, and green opposite PUT are opposing signals. For a PUT, green
  Nifty, red held PUT, and green opposite CALL are opposing signals.
- **Bank Nifty 3-minute reversal** (Sensex default): Sensex positions exit
  when Bank Nifty's completed 3-minute Supertrend opposes the position.
- **Two index Supertrends reverse**: at least two of the three
  completed index signals oppose the held side.
- **Any one index Supertrend reverses**: at least one of the three index
  signals opposes the held side.
- **Current strike Supertrend reverses**: the held CALL or PUT option's
  completed 1-minute Supertrend (21,1) turns from green to red. Both are long
  options, so red is the exit direction for either side. If the option is
  already red at entry, wait for green followed by red. Only candles closing
  after entry can trigger this exit; stale/forming candles cannot.

The legacy multi-index alternatives use completed 1-minute signals. The
chosen rule exits the entire remaining position and is saved with the
trade. Existing saved trades without a rule keep the two-index default.
Changes to the selector apply to the next entry.
Pausing prevents entries but does not disable exits.

Entry lots, optional target points and optional SL points are separate for
each card. Blank/zero disables the corresponding override. Positive values
are option-premium points, not index points. These exits can close earlier;
the selected Supertrend exit rule remains active. A positive SL requests a broker
protective stop; with SL disabled, no fixed broker stop is submitted. Existing
global risk controls, manual exits and mandatory session square-off apply.
Strategy settings changes apply to the next entry. Open-position controls can
update the target, SL, Supertrend exit rule and optional retrace threshold.
Both Nifty and Sensex open positions also have partial-exit lots and an absolute
option-premium price. Save a positive lot count smaller than the remaining lots
to exit that quantity once the premium reaches or exceeds the price. Zero lots
disables it; a one-lot position cannot partially exit. Full-position SL, target
and retrace exits take priority when triggered on the same tick. The remaining
lots keep their exit rules. The partial instruction is consumed before submission
and is not automatically retried on rejection or uncertain execution; inspect
the displayed result and reconcile pending execution before saving another.

The completed 3m indices arm the direction; they do not have to reverse to
unlock another trade. After an exit, a valid aligned completed 1m option pair
must first lose confirmation (selected option not green or opposite option
not red), then restore selected green/opposite red on a later completed
1m candle. That transition is a fresh signal for N2, S2 and N4 even when the
3m arm is unchanged. The reset is tied to the same side and option contracts;
changing strikes, stale data, warm-up/neutral readings and repeated evaluation
of the same candle cannot manufacture a fresh signal. Existing risk, pause,
entry-time and fresh-quote gates remain mandatory.

Separately, entry is allowed again from the next completed minute when
the fixed option-premium target was hit, all three signals remain aligned in
the same direction, and the normal entry gates permit it. The strategy never
re-enters in the exit minute. SL, retrace, Supertrend, profit-P/L and manual
exits lock repeat entries until a fresh 1m option confirmation or a fresh, completed
loss of three-index alignment resets that cycle; subsequent alignment on
either side permits a new entry. Opposite alignment also starts a new cycle.
Stale, missing or misaligned candle data never resets the lock. Existing
configured entry start and MA mandatory exit times bound the trading window.

Immediate reversal exception: when an index-Supertrend exit has all three
indices aligned opposite to the held option, a confirmed full exit is followed
by an opposite selected-strike entry in the same processing cycle (CALL to PUT or PUT to
CALL). This bypasses only the next-minute delay. Pause state, entry hours,
fresh aligned candles, fresh index/option quotes and normal risk checks still
apply. Two opposing indices close the trade without an immediate reverse entry.
Failed or unconfirmed exits never open the opposite position.

All enabled exits remain active together. The first trigger observed by the
engine closes the position: broker/fixed SL, fixed option target, position
profit-P/L target, retrace, selected Supertrend rule, or a manual exit. A
partial target reduces quantity and leaves the remaining position under every
other enabled exit. When more than one price condition is crossed by the same
option tick, protective/fixed SL is evaluated first, followed by the fixed
option target and retrace; the position P/L target is evaluated immediately
after tick processing. Re-entry is enabled only when the recorded full exit
reason is `Fixed Target Hit`.

Nifty controls: `/strategies/index-consensus/{action}`.
Sensex controls: `/strategies/sensex/s7/{action}`.
