# AI usage

**Tool:** Claude (Anthropic, Claude Sonnet 5.5) in an agentic coding session. It wrote the code, tests and docs; I (the submitter) am responsible for being able to explain all of it.

**Key prompt:** the challenge brief pasted as-is ("Build the backend that fixes their problems… choose which problems to solve in an hour").

**What I should verify / own before the call** (edit this section to reflect your own review):
- Design choices Claude made that I must be able to defend: integer minor units, `BEGIN IMMEDIATE` as the concurrency control, `external_id` as the idempotency key (required in bulk), reversals dated today, flag-don't-block for suspected duplicates, support role isolated to one audited endpoint.

**Corrected during the session (tests found these):**
- A test assumed only duplicates were flagged; fixture dates were >90 days old so every row also got `backdated`. Fixed the test, not the code.
- A reversal test used a 1-char reason and hit validation before the logic under test. Fixed the test input.

**Considered and rejected:**
- Floats for money (rounding), global `UPDATE`-based soft deletes (history must be append-only, enforced by triggers), accepting a firm id from the caller (tenant spoofing), failing the whole bulk file on one bad row (the stated problem), blocking suspected duplicates outright (false positives on legitimate repeat payments).

**Note on commit history:** the commits were produced in one quick AI-assisted session, so their timestamps are close together.
