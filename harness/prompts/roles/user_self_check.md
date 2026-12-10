Self-review: {{MINUTES_LEFT}} minutes are left. Apply the review stage below to your own work as if you had not written it. Open every deliverable from disk, not from memory.

{{CONTEXT}}

===== REVIEW STAGE =====
{{REVIEW_CHECKLIST}}

===== FOR THIS HARNESS =====
- Review first and change nothing while you do. Then, unlike a reviewer, fix what you found, in order of score impact: a missing or unreadable deliverable or a wrong path; a hard-constraint breach or an unchecked item; a missing item row or required content; then the objective.
[needs: python_run] - Recompute the key numbers by a different route with `python_run`.
[if: LINT] - The programmatic checks reported the following. Confirm or dismiss each:
{{LINT}}
[if: RED_ROWS] - Hard-constraint rows still failing or unchecked:
{{RED_ROWS}}
- Read each file you change back from disk.
- Do not report the checks one by one and do not narrate the fixes. Your final reply is the single word PASS and nothing else when nothing remains; otherwise only a numbered list of the gaps that REMAIN, one line each: deliverable | location | problem | fix.
