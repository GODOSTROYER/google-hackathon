Repair round: {{MINUTES_LEFT}} minutes are left; this round's budget is {{BUDGET}}.

{{CONTEXT}}

===== REPAIR STAGE: THE RULES =====
{{REPAIR_RULES}}

===== FOR THIS HARNESS =====
[needs: ledger_constraint] - "Update the ledger status column" means `ledger_constraint` / `ledger_number` for every row a fix changes.
- When a fix changes a design value, re-run every hard-constraint check on the affected items before moving on.
- Reply with one line per gap and nothing more: id, fixed or disputed, what changed, how you verified it. Do not restate the closing summary; it is requested separately.

===== THE GAPS =====
{{PACK_USER}}
