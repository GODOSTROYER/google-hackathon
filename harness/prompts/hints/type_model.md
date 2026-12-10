# Model, drawing or code deliverable (IFC, DXF, routing/layout solution)

Feasibility is usually all-or-nothing: one clash, one unserved element or an unreadable file can score zero. Never ship a known violation.

## 1. Read the contract first
- Read the README, API notes, schema, stub and any example output before the drawings. Record and preserve: path and filename, function names and signatures, units, coordinate origin and axes, entity types, layers, property sets, identifiers, naming patterns.
- Overwrite a stub in place; keep its interface.
- Extract source geometry into one data table (elements, coordinates, sizes, elevations, obstacles, keep-out zones, connection points). Cross-check dimensions between plan, section and schedule; resolve scale and datum explicitly.

## 2. Build in code
- Generate all geometry programmatically from that table, with explicit units.
- List every hard rule with its numeric limit: containment, clearances, no overlaps or clashes, end-to-end connectivity, every required element served, counts, slopes, permitted sizes and elevations.

## 3. Independent verifier
- A separate script re-opens the written file with the library that reads the format and re-derives geometry from it, not from the builder's variables.
- Check every hard rule, all pairs, with a stated tolerance. Use real extents (width, depth, radius, clearance envelope), not centrelines. Treat touching and near-misses between unconnected elements as violations unless the contract allows them.
- Print pass/fail per rule with offending element ids. Zero failures is the only shippable state.
- Verify counts and identifiers against the source schedule.

## 4. Baseline, then improve
- Write a feasible baseline to the deliverable path early.
- Compute the objective (length, cost, area) yourself. Replace the baseline only when a candidate passes the same verifier and scores better; keep the last good file.
- Prefer margin on hard rules over the last few percent of objective.

## 5. Output hygiene
- Deterministic: fixed seeds, stable ordering.
- Code deliverables: import only what the stub or task container provides; run the delivered file from a clean directory; verify its output.

## 6. Drawing revisions
- Change only what the instruction or markup requires; compare entity counts per layer before and after.
- Keep layers, blocks, text styles and title-block conventions; update the revision block, revision tags and sheet index consistently; give every comment a disposition.
