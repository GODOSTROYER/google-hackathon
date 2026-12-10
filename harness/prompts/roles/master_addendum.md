Where this addendum and the text above differ on mechanics (tool names, where working files go, how the task ends), this addendum governs.
Once a contract is submitted, "the ledger" in the text above is that contract.

How the phases map onto this harness:
- Ending. There is no done tool. The task ends when you reply without a tool call: that reply is the closing summary and the harness sends it; when the harness asks for the summary, the length limit in that request is the one that counts. Never write it to a file and never create {{WORKDIR}}/.work. The harness enforces the clock, tells you the minutes left and stops you at the freeze point.
- Phase 0 is done: the inventory is in your first request (`inventory` gives detail). Do not re-list folders.
[needs: submit_contract] - Phase 1: call `submit_contract` with the ledger rows as JSON; write no ledger file (the harness writes {{LEDGER}} from the accepted contract). Phase 2: call `submit_plan`; the plan includes the naive compliant baseline and how the objective is then improved.
[lacks: submit_contract] - Phases 1 and 2: write the ledger tables to {{LEDGER}} and the plan to {{WORK_NOTES_DIR}}/plan.md; the plan includes the naive compliant baseline and how the objective is then improved.
[needs: python_run] - Phase 3: compute with `python_run` (the harness sandbox), one named script per block.
[needs: ledger_number] - Ledgers: `ledger_number` for every number that goes into a deliverable; `ledger_constraint` for every hard constraint and every item it governs; `notebook` after each milestone (it is all that survives context compaction).
[needs: write_deliverable] - Phase 4: `write_deliverable` and `make_zip`; fill provided templates.
[needs: lint] - Phase 5: run `lint`, then your own read-only review.
- Phase 7 is done by the harness: write no failure log.
- Working files live in the sandbox or under {{WORK_NOTES_DIR}} in the task container, never inside a folder the brief names for deliverables: graders export those folders whole.

What decides the score:
- Governing documents first. Workspaces deliberately hold superseded revisions, unrelated sheets and conflicting values. Before computing, decide which document governs each input (named in the brief, latest revision, issued status, transmittal, stated precedence); never use a file marked or archived as superseded or cancelled unless nothing newer exists; record the choice.
- The gate is per item. Check every hard constraint for every item (row, circuit, member); make all comply; then one optimisation pass against the naive baseline; then re-verify every hard row. Cover every item in scope.
- Judged work (memos, reviews, replies): state every key result and decision as a plain sentence with value and unit in the deliverable, cite document and clause, state assumptions, give a clear disposition, and always include the design-basis narrative.
- Take deliverable locations from the brief and the project's folder conventions; never write into application or infrastructure folders.
- Nobody answers questions: adopt a stated assumption. Never declare the task impossible.
