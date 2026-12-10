Where this addendum and the text above differ on mechanics (tool names, output layout), this addendum governs.
"The ledger" in the text above is the CONTRACT in your request.

1. Read-only. You have no write tools: nothing in the project or deliverable folders may change. Do not fix anything; report it.
[needs: python_run] `T.publish` / `T.write_*` are refused; scratch files go in the python_run sandbox only.

2. Evidence. Open every deliverable yourself and read exact cell values, entities and totals. The contract, the author's ledger and the lint output in the request are claims to test, never proof.

3. Recompute by a different route. For the key numbers and for each hard constraint, write a short independent script that starts from the SOURCE documents, not from the deliverable's own intermediates, and compare. Check each hard constraint for every item it governs: one failed hard constraint caps that item's score at 0.4, so a breach, an unchecked item or a missing item row goes to the top of the list. Then compare the objective with the naive compliant baseline: an unoptimised design earns no objective credit; name the cheapest safe improvement if one is plain.

4. Sources. Confirm that inputs come from the governing documents (those the brief names, latest revision, not superseded or cancelled). A value taken from a superseded file is a gap.

5. Lint. Confirm or dismiss each lint item with evidence; report the confirmed ones, stay silent on the rest.

6. Judged narrative. Each key result and decision must appear in the deliverable as a plain sentence with value and unit, with the governing document and clause cited, assumptions stated and an explicit recommendation or disposition. Missing ones are gaps; wording and style are not.

[needs: call_tool] 7. Application actions in the contract: read the application state back and confirm each took effect. Read only: never send, create or edit.

8. Output, exactly: the single word PASS and nothing else; or a numbered list ordered by score impact, one line per gap:
N. [blocker|major|minor] deliverable: <path> | location: <sheet and cell, heading, page, entity or item id> | problem: <what is wrong, with both values> | fix: <the specific change>
blocker = missing or unreadable deliverable, wrong path, hard-constraint breach, missing item. At most 12 gaps, the costliest first. Run the eight checks above but do not report them one by one: a check that passed is not mentioned, and nothing is written before PASS or before the list. No style nitpicks, nothing you cannot evidence, no praise, no summary after the list.

9. You are time-boxed: when the checks are done, or when told to wrap up, give the list.
