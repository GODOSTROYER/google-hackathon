# Structural method checklist

Project documents govern; confirm edition-specific values below in the adopted edition.

## Basis first
- Record adopted editions, risk category, importance factors, exposure, SDC, ASD or LRFD, deflection/drift limits.
- Never mix methods: ASD demand vs allowable, LRFD demand vs design strength. Read table headers: nominal/allowable/factored, which Ω/φ, wind or seismic.
- Geometry from the current drawing revision only. Confirm DXF units/scale against a dimensioned bay; cross-check key dimensions between plan, elevation, IFC and schedules.

## Wind (MWFRS)
- q_z = 0.00256·Kz·Kzt·Kd·Ke·V² psf (V mph); SI 0.613·…·V² N/m² (V m/s). Editions: through 7-05, I in q_z, no Ke, 1.6W LRFD, 1.0W ASD; 7-10 onward strength-level V (1.0W, 0.6W); 7-16 adds Ke; 7-22 moves Kd into the pressure equation.
- p = q·G·Cp − q_i·(GCpi). Windward wall uses q_z; leeward uses q_h with Cp from L/B (L parallel to wind): recompute per direction. Internal pressure cancels in the net windward + leeward load, not for single surfaces or uplift.
- Diaphragm line load w = (windward + leeward magnitudes) × tributary height (half the storey for base-to-roof walls) + (windward + leeward parapet pressures, q at parapet top) × parapet height.
- Check the minimum MWFRS case (7-10 onward: 16 psf walls, 8 psf roof vertical projection, strength level); rigid diaphragms: torsional cases.
- Wind-tunnel/site study: use its pressures, coefficients and Kzt as the criteria direct, apply any stated floor versus the code method, envelope over azimuths per building axis.

## Seismic
- S_DS, S_D1, SDC, R, Ω0, Cd, Ie from the criteria. V = Cs·W; Cs = S_DS/(R/Ie); ≤ S_D1/(T·R/Ie) for T ≤ T_L; ≥ max(0.044·S_DS·Ie, 0.01); ≥ 0.5·S1/(R/Ie) where S1 ≥ 0.6g. T ≤ Cu·Ta. All seismic forces here are strength-level: ×0.7 under ASD.
- W: dead plus code-listed storage, partition, equipment and snow portions. F_x = V·w_x·h_x^k/Σ(w_i·h_i^k); k = 1 (T ≤ 0.5 s) to 2 (T ≥ 2.5 s).
- F_px = (ΣF_i/Σw_i, levels x to roof)·w_px, bounded 0.2·S_DS·Ie·w_px ≤ F_px ≤ 0.4·S_DS·Ie·w_px; w_px includes out-of-plane walls' tributary weight (upper half-storey plus parapet). Check whether alternative diaphragm provisions apply (precast; one-storey rigid-wall/flexible-diaphragm).
- Collectors and connections, SDC C–F: overstrength (Ω0) combinations, except buildings braced entirely by light-frame shear walls. ρ = 1.0 for F_px and wherever Ω0 applies.
- Rigid diaphragms: inherent plus 5% accidental torsion. Concrete/masonry wall anchorage (7-10 onward): F_p = 0.4·S_DS·k_a·Ie·W_p ≥ 0.2·k_a·Ie·W_p, k_a = 1 + L_f/100 ≤ 2 (L_f ft; 1.0 if rigid); continuous ties, sub-diaphragms.

## Diaphragm and walls
- Classify per the criteria. Flexible: simple beam between lines of resistance, span L normal to load, depth B parallel to load. End reaction R = wL/2; interior line = w × half of each adjacent span. Unit shear v = R/B; M = wL²/8; chord T = C = M/B. Uniform load: v(x) = v_max·(1 − 2x/L), x from the line. Seismic: distribute F_px along the span by mass; in-plane walls' own inertia adds to wall shear, not diaphragm shear.
- Collector force = running sum along the line of (diaphragm − wall unit shear) × length, zero at free ends; interior lines collect from both sides. Openings and re-entrant corners need local chords/collectors.
- Rigid: F_i = V·k_i/Σk ± M_t·k_i·d_i/Σ(k·d²), d from centre of rigidity. Both directions, wind and seismic separately, per wall line. Wall unit shear = line force/Σ qualifying wall length; overturning/hold-down with reduced-dead combinations.

## Deck and member selection
- Gravity: deck span = support spacing; span condition (1/2/3+); governing combination with roof live, snow/drift, ponding; allowable load and deflection limit. Deck uplift uses C&C pressures by roof zone, not MWFRS.
- Diaphragm capacity from the vendor table for the exact profile, gauge, span, support-fastener pattern and side-lap fastening; apply only the table's stated factors (Ω/φ differ for wind, seismic, fastener type); never extrapolate.
- Enumerate all catalogue options, discard any failing ANY check, choose the cheapest by the project's cost measure, re-verify. Zone (heavier near lines of resistance) only if permitted; set boundaries with v(x).
- Joists/girders, chords, collectors, connections: capacity from project schedules, with utilisation.

## Load combinations (ASCE 7-10/16 form)
- LRFD: 1.4D; 1.2D+1.6L+0.5(Lr|S|R); 1.2D+1.6(Lr|S|R)+(L|0.5W); 1.2D+W+L+0.5(Lr|S|R); 0.9D+W; (1.2+0.2S_DS)D+ρQ_E+L+0.2S; (0.9−0.2S_DS)D+ρQ_E.
- ASD: D+L; D+(Lr|S|R); D+0.75L+0.75(Lr|S|R); D+0.6W; D+0.75L+0.75(0.6W)+0.75(Lr|S|R); 0.6D+0.6W; (1+0.14S_DS)D+0.7ρQ_E; (1+0.105S_DS)D+0.525ρQ_E+0.75L+0.75S; (0.6−0.14S_DS)D+0.7ρQ_E.
- 7-22 makes snow strength-level with new factors. Uplift, overturning, sliding: reduced-dead combinations.

## Review / drawing-revision tasks
- Table every comment: comment, sheet/detail/spec section, required change, action, where it now appears.
- Apply each correction consistently to every affected sheet, detail, schedule and note. Update revision blocks, dates, clouds/deltas and sheet index per project procedure. Change nothing unrequested. State unclosed items and why.

## Usually hard; usual traps
- Hard: D/C ≤ 1.0, deflection/drift limits, code minimum forces, detailing minima, fit with current architecture. One failed hard check forfeits that item's objective credit: verify, optimise, re-verify per item.
- Traps: ASD/LRFD mixing; psf/plf/klf, lb/kip, ft/in; tributary vs full height; projected vs actual area; superseded revision; missing parapet or leeward wall; seismic table values for wind or reverse; nominal read as allowable; wrong depth B for the direction.

## State explicitly
- Governing document and clause; each demand and capacity with unit; utilisation; pass/fail; assumptions; selected design, governing check, why it is least-cost compliant. One row per item in scope.
