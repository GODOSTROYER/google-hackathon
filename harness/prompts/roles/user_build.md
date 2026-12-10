[unless: REPAIR_MODE] Run the calculation blocks and write the deliverables for the task below.
[if: REPAIR_MODE] The task, its contract and its plan are below for reference. The deliverables were already built by an earlier conversation and are on disk: do not rebuild them; the request that follows says what to do.

===== TASK BRIEF (verbatim) =====
{{TASK}}

===== CONTRACT =====
{{CONTRACT}}

===== PLAN =====
{{PLAN}}

===== INVENTORY (digest) =====
{{INVENTORY_DIGEST}}

[if: NOTEBOOK] ===== NOTEBOOK (left by the earlier stage) =====
{{NOTEBOOK}}

===== HOW TO PROCEED =====
The requirement ledger is at {{LEDGER}}. The contract and the plan come from an earlier stage: follow them, and where the files prove them wrong, follow the files and record the correction in the notebook.
[if: INFRA] Off-limits folders (application infrastructure and data; never read, list or write there): {{INFRA}}
[unless: REPAIR_MODE] [if: DELIVERABLE_FIRST] Deliverable first. Before refining anything, write a valid first version of every contracted deliverable at its exact path: the right format, every required section, tab, column and key, every item row, the values already known from the governing documents, and a conservative compliant choice wherever the calculation is still to come. Then compute, replace the values and re-emit after each improvement. If time runs out, what is on disk is what gets graded.
[unless: REPAIR_MODE] When every deliverable is on disk, every hard constraint is checked for every item, and the optimisation pass is done and re-verified, reply in a few lines: what is delivered and what remains open.
[unless: REPAIR_MODE] {{MINUTES_LEFT}} minutes remain on the task clock; this step's budget is {{BUDGET}}.
