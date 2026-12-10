Stop working: no more tool calls. Write the closing summary now. It is sent as the final message of the task, and the grader's judge reads it together with the deliverable files.

At most {{WORDS}} words, plain text, no preamble, in this order:
1. Each deliverable: its absolute path and what it contains.
2. The key results and decisions, each as a plain sentence with value and unit; the recommendation or disposition when the brief asks for one.
3. The hard constraints verified, with the governing margin; the objective achieved against the naive baseline when there is one.
4. Actions taken in project applications (message sent and to whom, record updated), if any.
5. The governing documents used, the superseded ones set aside, and every assumption a reviewer must know.

[if: DELIVERABLES] Deliverables as last checked on disk (report a missing one as not delivered; claim no file that is not listed):
{{DELIVERABLES}}

[if: RED_ROWS] These hard-constraint rows are not passing. Declare each one plainly, as an open item or as an assumption, with its effect:
{{RED_ROWS}}

Use only numbers that are in the deliverables or the ledger. No apologies, no process narration, no questions, no offer of further work.
