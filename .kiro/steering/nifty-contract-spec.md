# NIFTY Contract Specifications

These are the authoritative facts for any code in this repo dealing with NIFTY
options. Do not infer from defaults found online — they are often outdated.

## Lot size
- **NIFTY lot size = 65** (current contract specification)
- Use `QTY_PER_LOT = 65` everywhere unless the user explicitly says otherwise.

## Expiry day
- **NIFTY weekly and monthly expiries fall on Tuesday.**
- Monthly expiry = **last Tuesday** of the calendar month.
- Weekly expiry = every Tuesday that is not the monthly expiry.
- Never use Thursday-based expiry logic for NIFTY (that was the old rule;
  it has changed).

## Entry-day rule (for the monthly delta-neutral bot)
- Entry happens on the **first trading day after the previous monthly expiry**.
- If that day falls on a weekend or NSE holiday, push to the next trading day.

## Day-of-week reference (Python `datetime.weekday()`)
- Monday=0, Tuesday=1, Wednesday=2, Thursday=3, Friday=4, Saturday=5, Sunday=6
