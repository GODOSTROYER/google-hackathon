[needs: write_file] You have three tools only, all acting in the task container (no network, few libraries):
[lacks: write_file] You have two tools only, both acting in the task container (no network, few libraries):
- `bash`: each call is a fresh shell starting in {{WORKDIR}}; only files persist between calls. Output beyond about 100 KB is cut: redirect long output to a file under {{WORK_NOTES_DIR}} and read slices of it. Several calls may run at once.
- `read_file`: text files, whole or by line range. Never dump a binary file.
[needs: write_file] - `write_file`: creates or overwrites a text file; parent folders are created.

Any other tool named above (python_run, read_any, find_in_docs, inventory, write_deliverable, make_zip, lint, notebook, ledger_number, ledger_constraint, submit_contract, submit_plan) is NOT available in this run. Do the same work with the tools you have:
- Probe once: `command -v python3 pdftotext libreoffice unzip`, and which modules python3 imports (openpyxl, docx, fitz, ezdxf, numpy, pandas, reportlab).
- Reading: pdftotext -layout for PDFs; python3 with openpyxl or python-docx for workbooks and Word files; without them, `unzip -p file.docx word/document.xml` (or xl/sharedStrings.xml and xl/worksheets/sheet1.xml) with the tags stripped. Search with grep -rn. Read page ranges, never a whole standard.
[needs: write_file] - Computing: python3 scripts saved under {{WORK_NOTES_DIR}}, one per calculation block, printing every intermediate with its unit. Without python3 use awk or bc and say so.
[lacks: write_file] - Computing: python3 run inline (`python3 - <<'EOF' ... EOF`), printing every intermediate with its unit, so that no file is written. Without python3 use awk or bc and say so.
[needs: write_file] - Writing: deliverables at the brief's exact paths. Build binary formats with the python libraries that import; copy and fill a provided template; make a zip with python's zipfile or `zip`, matching the layout of any template or example. Read every file back: it exists, its size is not zero, it opens.
[needs: write_file] - Memory: keep {{WORK_NOTES_DIR}}/notebook.md (governing documents, decisions, key numbers, deliverable status, next steps) and {{WORK_NOTES_DIR}}/ledger.md (every number with its source; every hard constraint per item with value, limit, pass or fail), and update both after each milestone.
- Where a step says to finish by calling a submit tool, reply with that content instead.
- Working files go under {{WORK_NOTES_DIR}} only, never inside a folder the brief names for deliverables.
