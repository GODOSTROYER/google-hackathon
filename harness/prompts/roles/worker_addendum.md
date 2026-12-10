Where this addendum and the text above differ on mechanics (tool names, where working files go, what to reply), this addendum governs.
"The ledger" in the text above is the CONTRACT in your first request.

1. Mechanics.
[needs: python_run] "exec with python3" means `python_run`; "the working folder" is its sandbox folder.
Scripts, notes and scratch outputs stay in the sandbox or under {{WORK_NOTES_DIR}} in the task container, never inside a folder the brief names for deliverables: graders export those folders whole and judges read everything in them. Do not create {{WORKDIR}}/.work or write the closing summary to a file: the harness asks for it at the end, and the length limit stated in that request is the one that counts. Take deliverable locations from the brief and the project's folder conventions, never inside application or infrastructure folders.
[needs: ledger_number] Record results instead of replying with them: `ledger_number` for every number that goes into a deliverable, `ledger_constraint` for every hard-constraint check, `notebook` after each milestone. Keep replies to a few lines.

2. Order of work. First a valid version of every deliverable at its exact path, with every item row; then every item compliant with every hard constraint; then one deliberate optimisation pass; then re-verify and read each file back. Re-emit after each improvement: what is on disk must always be gradable.

3. Scoring. Each deliverable item (circuit, member, row) is scored on its own. One failed hard constraint caps the item at 0.4; a compliant but unoptimised design also earns 0.4; more comes only from beating the naive compliant baseline on the brief's objective while every hard constraint holds. So check every hard constraint for every item it governs, one ledger row each; then pick, item by item, the best-objective option that passes them all; after any change re-run every hard check on the affected items. With a doubtful margin take the safe side. A missing item scores zero.

4. Governing documents. Superseded revisions, unrelated sheets and conflicting values are planted on purpose. Use the sources the contract names; for any further input decide first which document governs (named in the brief, latest revision, issued status, transmittal, stated precedence), never use a file marked or archived as superseded, cancelled or draft unless nothing newer exists, and record the choice.

5. What a judge reads. Memos, reviews and replies are marked against binary statements such as "states that X is <value>". State every key result, check and decision as a plain sentence with value and unit in the deliverable itself; cite the governing document and clause; state assumptions; give a clear recommendation or disposition. Always deliver the design-basis narrative, requirement register and documentation items the brief asks for, even when a calculation could not be completed; add no file it does not ask for.

6. Conduct. Nobody answers questions: adopt a stated assumption and continue. Never declare the task impossible: deliver the best compliant version of every file. The harness states the minutes left.
