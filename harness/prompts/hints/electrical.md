# Electrical checklist

Project documents govern: first fix the adopted code edition, tariff/rule, owner criteria, current revisions. "Typical": default only; use the project's adopted edition and tables.

## Sizing order (every circuit)
1. Loads: connected→demand; continuous (typical ≥3 h) vs non-continuous. Three-phase I=kVA·1000/(√3·V_LL); single-phase I=kVA·1000/V. Motors: code-table FLC, not nameplate; typical 125% of largest plus rest.
2. Conductor passes both checks; take the larger:
   - Terminals: 1.25·I_cont+I_noncont ≤ ampacity in the termination-temperature column (typical 75°C where equipment is listed/marked for it, otherwise 60°C ≤100 A; 75°C above), no factors.
   - Conditions of use: load ≤ insulation-column ampacity×ambient correction×adjustment for current-carrying conductors. Neutral counts when carrying more than unbalance (nonlinear 4-wire wye loads; two phases plus neutral of a wye); EGC never.
3. Underground: use the supplied duct-bank table or Neher-McGrath factor (duct count, RHO, load factor, ambient, depth); it embeds grouping, so add no raceway adjustment unless told to.
4. OCPD≥1.25·I_cont+I_noncont (unless 100%-rated) and protects the conductor: ampacity (lesser of derated and termination-column values) ≥ OCPD rating; next standard rating above is permitted only up to 800 A and only when the ampacity is not itself a standard rating (typical). Small conductors: typical maximum 15/20/30 A for 14/12/10 AWG Cu. Tap, motor, transformer rules differ.
5. Voltage drop: L one-way; R (AC, operating temperature), X in Ω/length line-to-neutral; θ power-factor angle. I = design load current (not the 125% value or OCPD rating unless criteria say so).
   - three-phase: VD_LL=√3·I·L·(R·cosθ+X·sinθ), % of V_LL; single-phase 2-wire: VD=2·I·L·(R·cosθ+X·sinθ); DC: 2·I·L·R_dc
   - n parallel sets: R/n, X/n. R₂=R₁·(T+t₂)/(T+t₁); T=234.5 Cu, 228.1 Al (°C). Limit: project's feeder/branch/combined (typical 3/3/5%; advisory in NEC unless criteria mandate).
6. EGC by OCPD rating from its table; upsize by the phase circular-mil ratio when phases are upsized for voltage drop; full-size in each parallel raceway. Parallel sets: typical ≥1/0 AWG; identical length, material, size, insulation, termination.
7. Fault duty: interrupting rating/SCCR ≥ available fault. Transformer, infinite bus: I_sc=I_FL/Z_pu, plus motor contribution. Conductor withstand (ICEA): (I/A)²·t=0.0297·log₁₀[(T₂+234)/(T₁+234)] Cu; 0.0125·log₁₀[(T₂+228)/(T₁+228)] Al; A cmil, t s, T₁ initial, T₂ final °C.
8. Fill=Σ conductor areas (include EGC)/conduit internal area ≤ limit (typical 53% one, 31% two, 40% over two).

## MV conveyance
- Cable: voltage class, insulation level (100/133%), BIL, shield or concentric-neutral fault duty and bonding; ampacity from the table for the exact installation method.
- Pulling, per section, both directions, cumulative, against manufacturer's tension (eye vs grip) and sidewall-pressure limits (W weight/length, μ friction, w weight correction, R bend radius):
  - straight: T_out=T_in+w·μ·W·L; horizontal bend: T_out=T_in·e^(w·μ·θ), θ rad
  - sidewall pressure: one cable T_out/R; three cradled (3w−2)·T_out/(3R); triangular w·T_out/(2R)
  - three singles (d cable OD, D conduit ID): cradled w=1+(4/3)·(d/(D−d))²; triangular w=1/√(1−(d/(D−d))²)
- Typical: avoid jam ratio D/d≈2.8–3.2; bend radius 12×OD shielded, 8× unshielded; ≤360° of bends between pull points.
- Manhole spacing: lesser of owner maximum and pulling limit. Duct bank: count, spares, spacing, cover, encasement, utility separation per project table.
- Options: identical scope each (materials, civil, structures, terminations, labour). LCC=installed+present worth of losses (3·I²·R·L/1000 kW per set at peak current×sets×hours×loss factor×energy rate)+maintenance. Rank only options passing every hard check.

## Takeoff/BOM
Count by legend symbol per sheet (sheet×symbol tally); no double counts from enlarged plans or match lines; multiply typicals; exclude existing/demolished/future unless scoped. Reconcile with schedules and keyed notes; state which governs. Unit price from the given source only (exact item, unit of measure). Extended=qty×unit price. Waste, spares, markup, tax only if stated. Totals re-add; every row addressed.

## Specifications
Follow the given master: section numbers, titles, three-part format; UFGS/SpecsIntact tags and SD submittal classes. Edit to scope: delete inapplicable items with orphaned references and submittals; keep References, Submittals, Quality Assurance, field tests; ratings match drawings. Resolve every bracketed option; leave no brackets, blanks or editor notes.

## Interconnection/PV memos
- Apply the governing rule's screens in its order; each: clause, inputs, value, threshold, PASS/FAIL; on a fail add margin, required study or upgrade, who pays.
- Typical screens/thresholds: aggregate generation (existing+queued+proposed, nameplate AC) vs line-section peak load (15%) or minimum load (100%, supplemental review; daytime for PV); fault contribution vs primary fault current (10%) and interrupting ratings (87.5%); voltage/flicker; transformer/service configuration and grounding; shared-secondary and imbalance; inverter certification (UL 1741, IEEE 1547, anti-islanding); protection, disconnect, telemetry thresholds.
- Witness test: prerequisites; tests in sequence (as-built vs approved single-line, settings, loss-of-utility trip, reconnect delay, relay trips, disconnect, metering/telemetry); acceptance criterion and responsible party each; hold points; notice periods.
- PTO/backfeed: evidence for each prerequisite (executed agreement, AHJ inspection, utility work, meter, approved relay settings, accepted test reports, as-builts, switching procedure). State approved, conditionally approved or denied; effective date; each condition with owner and due date. Never approve on unevidenced prerequisites.

## Hard checks and objective
Hard, per item: derated ampacity ≥ load; OCPD protects conductor; VD, fill ≤ limit; interrupting/withstand ≥ fault; voltage, BIL, ampere ratings ≥ system; pulling limits; clearances, working space; standard catalog sizes.

Objective: least installed or life-cycle cost. Start at the smallest passing standard size; upsize only as the governing check requires. Aluminium or parallel sets only if permitted. Re-run every hard check after each economy.

## Traps
Mixed temperature columns; confusing nameplate/demand, kW/kVA, per-phase/total, V_LL/V_LN, DC/AC resistance; doubling L when 2 or √3 already covers the return; R, X per 1000 ft vs km; ft/m; AWG/kcmil/mm² (1 kcmil=0.5067 mm²); superseded schedule or single-line; rounding sizes down.

## State explicitly
One sentence per load-bearing result: value, unit, limit, utilisation (demand/capacity), PASS/FAIL, governing document and clause. Then numbered assumptions, disposition, conditions, next action.
