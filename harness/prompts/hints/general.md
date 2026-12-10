# Method discipline (every discipline)

- Units. Carry a unit on every quantity and convert in code, once, at input (pint is available). Check each formula's dimensions. Usual traps: N and kN, mm and m, kPa and psf, kW and kVA, line-to-line and line-to-neutral, per-metre and per-foot, percent and fraction, gauge and absolute.
- Rounding. Keep full precision through the calculation; round only the written value, to the brief's rule or the governing table's precision. Never round a failing check into a pass.
- Utilisation = demand / capacity. State the limit (normally 1.0), the controlling case and the margin, item by item; never an average over items.
- Factors. Name every load, demand, derating, correction, safety or resistance factor with its value and its clause or table in the governing edition. Apply each once. Keep allowable-stress and factored-load quantities apart.
- Discrete choices. Select from the sizes, ratings and products the project's tables or catalogue list. Never interpolate to a size that cannot be bought or extrapolate beyond a table.
- Sanity. Estimate each result's order of magnitude by a one-line hand rule and compare it with any value in the record; investigate a gap above 20 %.
- Reconciliation. Rows sum to the stated totals. A quantity has one value and rounding across workbook, register, narrative and closing summary.
- Coverage. Address every row of the governing schedule; drop or merge none; copy identifiers exactly.
- Significant figures. Match the inputs and the brief; no false precision.
- Traceability. Every number has a source (file, page, cell or clause) and a script that reproduces it.
- Missing input. Search the whole record first; then use its most defensible value, conservative for a safety check, labelled as an assumption with its effect on the result.
