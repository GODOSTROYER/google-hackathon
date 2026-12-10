{{PACK_USER}}

-----
How this step ends. Its budget is {{BUDGET}}; {{MINUTES_LEFT}} minutes remain on the task clock.

The contract IS the requirement ledger (sections A to G as structured rows). Do not write {{LEDGER}} or any other file: the harness writes the ledger file from the accepted contract.
[needs: submit_contract] 1. Call `submit_contract` with the contract: one JSON object of the shape below. Fix what the tool reports and submit it again in full.
[lacks: submit_contract] 1. Reply with the contract and nothing else: one JSON object of the shape below.

{{CONTRACT_SHAPE}}

Rules for the contract:
- `path`: absolute and exactly as the brief writes it, same case and extension. One entry per file the brief asks for; the members of a zip go in `layout`.
- `task_type`, `discipline`: your reading of the brief. Use "mixed" when calculation files and a judged narrative are both required.
- Every safety, feasibility or code limit is a row of `hard_constraints`: name the items it applies to in the statement, give the limit with its unit and a `check` that can be run. Every other requirement is a row of `requirements`.
- `objective.baseline`: the naive design that complies without any optimisation.
- `notes`: the governing documents with their revisions, and the superseded or out-of-scope ones set aside.
[needs: submit_contract] 2. Once the contract is accepted, reply in at most five lines: the row count per section and the three requirements most likely to be missed.
