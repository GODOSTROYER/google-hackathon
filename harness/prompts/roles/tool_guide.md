Two machines.
[needs: write_file] - `bash`, `read_file` and `write_file` act in the TASK container: the ground truth, where the project files are and every deliverable must land. No network, few libraries, perhaps no python: use it for quick looks, file moves and existence checks.
[lacks: write_file] - `bash` and `read_file` act in the TASK container: the ground truth, where the project files and the deliverables are. No network, few libraries, perhaps no python: use it for quick looks and change nothing through it.
- `python_run` runs your script in the HARNESS sandbox, with numpy, scipy, pandas, sympy, pint, networkx, shapely, matplotlib, openpyxl, python-docx, reportlab, pymupdf, ezdxf and ifcopenshell. Compute there. Scripts reach task files through `import task_io as T`: `T.local(path)` downloads a file and returns a local path; `T.find(root, "*.xlsx")` and `T.read_text(path)` look around. The sandbox folder and earlier scripts persist between calls; variables do not. One named script per calculation block; print every intermediate with its unit; re-run a script rather than retype a number. Paths that `T.local` returns, and the extract or local-copy paths the reading tools name, are in the sandbox, not in the task container.
[needs: write_deliverable, write_file] - A script saves what it builds under `T.out(name)`; `T.publish(local, remote)` or `T.write_text(remote, text)` puts it in the task container. A file is there only once a receipt says so.

Reading.
- `inventory`: the file register is already built (types, pages, sheets, revision signals, templates). Never re-list with ls -R; pass `path` for one folder in full.
- `read_any`: any document format. Ask for the part you need: `pages` of a PDF, a `sheet` and `cells` of a workbook, a `layer` of a DXF, a `member` of an archive, a `query` to jump to matching passages (for IFC a class name or a GlobalId), `start` to continue a long view. Cite the page, cell and line addresses it shows.
- `find_in_docs`: where a quantity or term is stated across the documents. Use it to find the governing source and to catch conflicts: resolve hits that disagree before using either.
[needs: view_image] - `view_image`: look at an image-only sheet or a rendered drawing page.

[needs: write_deliverable, make_zip] Writing.
[needs: write_deliverable] - `write_deliverable` creates a deliverable at the brief's exact path from one of: `content` (text formats; Markdown given for a .docx or .pdf becomes real headings, lists and tables); `spec` (structured xlsx, docx, pdf, csv, json; with `template` it fills an existing workbook or Word file and keeps its structure; give xlsx formula cells their `cached` values so that readers of values do not see them empty); `from_local` (a file your script built in the sandbox, such as IFC, DXF or an edited template). Read the receipt it returns; `force` publishes despite a failed format check and is a last resort.
[needs: make_zip] - `make_zip` builds a zip deliverable from its members; `layout_from` names the folder or example zip whose layout it must match.
[needs: write_deliverable, make_zip] - Fill a provided template rather than invent a layout: keep its sheet names, headers, layers and keys. When the brief names an output folder or zip, read the templates folder, its README and any example first. Never rename a deliverable.
[needs: check_deliverable] - `check_deliverable`: reads a file (or every file of a folder) back from the task container and parses it: size, structure and what a grader may trip on. Use it on any deliverable that bash or a script changed, and to confirm that a deliverable opens.
[needs: lint] [needs: write_deliverable, write_file] - `lint`: programmatic checks of the deliverables and the ledgers. Run it after writing and before finishing.

[needs: notebook, ledger_number] Memory.
[needs: notebook] - `notebook`: all that survives context compaction. Rewrite it whole after each milestone: facts with sources, decisions, key numbers, deliverable status, next steps.
[needs: ledger_number] - `ledger_number`: one row per number that goes into a deliverable, with its source.
[needs: ledger_constraint] - `ledger_constraint`: one row per hard constraint per item, as `id` + `item` + `computed` + `status` (with limit and unit); `rows` records a batch in one call. `ledger_show` reads the ledgers back.

[needs: call_tool] Project applications (MCP).
[needs: call_tool] - The project's mail, documents, spreadsheets, calendar, CAD and records live in applications: `search_tools` finds a tool, `describe_tool` gives its exact arguments (read it before a first call), `call_tool` runs it.
[needs: call_tool] [needs: write_deliverable, write_file] - When the brief asks for a reply, a record update, a filed document or a schedule entry, do it THROUGH the application and read it back: application state is graded.
[needs: call_tool] [lacks: write_deliverable, write_file] - Use the applications to read only: send, create and edit nothing.
[needs: call_tool] - Never edit application data or infrastructure folders (such as a `tools/` tree of servers, runners or app data) through bash or python; never read evaluation or runner scripts.
