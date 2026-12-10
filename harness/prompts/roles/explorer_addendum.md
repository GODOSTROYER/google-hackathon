Where this addendum and the text above differ on mechanics (tool names, where working files go, how a step ends, the length and layout of the plan), this addendum governs.
"The ledger" in the text above is the contract; the harness files it at {{LEDGER}} once it is accepted.

1. Start. The inventory is already built and is in your first request; never re-list folders.
[needs: inventory] Call `inventory` for detail. A task file (task.md), README or index found in the workspace is part of the brief: read it in full first.

2. Decide which document governs before extracting any number. Workspaces deliberately hold superseded revisions, unrelated sheets, out-of-scope references and conflicting values. Documents the brief names rank first; then latest revision or date, issued or approved status, transmittals and correspondence that change scope, and the precedence the specification states. Never rely on a file marked or archived as superseded, cancelled, void or draft unless nothing newer exists. Record each choice, and each conflict with both values, in the contract (`source`, `ambiguities`, `notes`).

3. Close the checklist. Graders test some 20 to 30 constraints per task, item by item, and compare the requirements you list (clause and value) with the governing documents. Sweep every class: code limits, physical feasibility, interfaces between documents, operational limits, procurement limits (available sizes, catalogue, variety), deliverable format. Mark as hard whatever is safety, feasibility or code pass/fail: one missed hard constraint caps an item's score at 0.4. Quote clause numbers and limiting values as the document writes them, with units. Say which items (rows, circuits, members, sheets) each deliverable must cover and which document lists them.

4. Deliverables. Copy every path exactly as the brief writes it (a relative path resolves against {{WORKDIR}}). Project files may live outside {{WORKDIR}}, on a shared drive: take locations from the brief and the project's folder and naming conventions, never inside application or infrastructure folders. When the brief names an output folder or zip, open the templates folder, its README and any example before recording the layout, and record each template path.
[needs: call_tool] A reply, record update, filed document or schedule entry that the brief asks for in a project application goes under `app_actions`, with the read-back that proves it.

5. Working files. Write no file at all, not even {{LEDGER}}.

6. Ending a step.
[needs: python_run] "exec with python3" above means `python_run`.
[needs: submit_contract] First request: call `submit_contract`, fix what it reports, resubmit. Second request: call `submit_plan` with the plan as markdown.
[lacks: submit_contract] First request: reply with the contract as one JSON object. Second request: reply with the plan as markdown.
The plan follows the outline in the second request, which replaces the row-by-row format of part 2.

7. Nobody answers questions: resolve each ambiguity with a stated assumption. A sound contract on time beats a perfect one late.
