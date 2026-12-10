# Civil/geotechnical checklist

Project documents (current geotechnical report, owner criteria, agency manual edition, latest revision) govern. RoT = rule of thumb, only where they are silent.

## 1 Foundations, settlement
- Allowables and settlement limits pair with **service (unfactored) loads** in the report's load case (factored only against factored resistances).
- `q_ult=c·Nc·sc+q·Nq·sq+0.5·γ·B·Nγ·sγ`, report's factors; q is effective overburden at base. Undrained clay (φ=0): Nq=1, Nγ=0, so `q_ult,net=su·Nc·sc`. `q_all=q_ult/FS`, report's FS (RoT 3); net with net.
- Net allowable: compare `(P+footing+backfill)/A−γ·Df` (≈P/A); gross: omit the −γ·Df. Eccentricity: `B'=B−2e`.
- Groundwater at or above base: buoyant γ' in the γ term and effective q; within B below base, interpolate γ.
- Stress increase per the report: 2:1, `Δσ=Q/[(B+z)(L+z)]`, z below base, Q net; or Boussinesq.
- Consolidation per thin sublayer (σ'0, Δσ at mid-height; down to Δσ≈0.1σ'0, RoT):
  - NC: `S=Cc·H/(1+e0)·log10[(σ'0+Δσ)/σ'0]`
  - OC, σ'0+Δσ≤σ'p: same with Cr
  - OC, σ'0+Δσ>σ'p: `S=H/(1+e0)·[Cr·log10(σ'p/σ'0)+Cc·log10((σ'0+Δσ)/σ'p)]`
  - Strain-based indices, Cc/(1+e0), already include 1+e0.
- Immediate: `Si=q_net·B·(1−ν²)·I/Es`, report's modulus and influence factor. Total: immediate+primary (+secondary if required).
- Time rate: `Tv=cv·t/Hdr²`; Hdr=H/2 double-drained, H single-drained. U≤60%: `Tv=(π/4)(U%/100)²`; above: `Tv=1.781−0.933·log10(100−U%)`.
- Differential: between adjacent footings (or report's fraction of total); angular distortion: differential/span; both vs project limits.
- Iterate B until bearing, total and differential settlement all pass.
- Ground improvement per pad: aggregate piers (Ra=pier area/footing area; reinforced-zone modulus ≈ `Ra·Epier+(1−Ra)·Esoil`; add settlement below pier tips), over-excavation, preload (time from Tv; with drains use radial consolidation: c_h, spacing, `U=1−(1−Uv)(1−Ur)`). Pick the cheapest meeting all criteria and schedule.

## 2 Hydrology, hydraulics
- Design storm, method, coefficients: agency manual.
- Rational: `Q[cfs]=C·i[in/hr]·A[acres]`; SI `Q[m³/s]=C·i[mm/hr]·A[ha]/360`. i at duration Tc (manual's minimum Tc, area limit); area-weight C.
- NRCS: `Q=(P−Ia)²/(P−Ia+S)` inches, `S=1000/CN−10`, Ia=0.2S unless stated; zero if P≤Ia.
- Weir: `Q=C·L·H^1.5`, H above crest; C from the manual (RoT US: sharp-crested 3.33, broad-crested 2.6–3.1; SI ×0.552).
- Orifice: `Q=Cd·A·√(2gH)`; H to centroid, or headwater minus tailwater if submerged; Cd≈0.6 (RoT).
- Manning: `V=(k/n)·R^(2/3)·S^(1/2)`, k=1.486 US, 1.0 SI; R=area/wetted perimeter; Q=V·A.
- Spillway: head required for the design event vs available (embankment top less freeboard less crest), under the manual's principal-outlet assumption (often blocked); check tailwater and exit velocity. Route only with stage-storage data; else pass peak inflow (conservative).
- Plan-check response: comment, criterion and clause, calculation, result with margin, disposition.

## 3 Compaction acceptance
- `γd=γwet/(1+w%/100)`; `RC%=100·γd,field/γd,max`, against the Proctor curve for that material by the spec's method (standard D698 vs modified D1557), oversize-corrected (D4718) where applicable. Points above the zero-air-voids line are errors.
- Per test: RC≥spec, moisture within the window about optimum, lift thickness, location/elevation; frequency per lift and area.
- Failures close only by rework and a passing retest at that location and lift; no averaging unless specified.
- Disposition per area/lift with test IDs: accept, rework-and-retest or reject; untested lifts stay open.

## 4 Shoring verification
- Report's pressure basis: `Ka=tan²(45−φ/2)`, `Kp=tan²(45+φ/2)`, `K0=1−sinφ`; `σa=Ka·σ'v−2c·√Ka` (no tension); apparent-pressure envelopes for braced or multi-tieback walls.
- Add surcharge (K·q; traffic, footings, cranes, spoil) and unbalanced water (buoyant weight below water table plus hydrostatic).
- Check every stage (cantilever before first support, each level, support removal): embedment with FS on passive, strut/tieback/waler/wall demand vs capacity, deflection near structures, basal heave `FS=Nc·su/(γH+q)` in soft clay, global stability.
- OSHA Subpart P: protective system at ≥5 ft; engineer-designed beyond 20 ft; maximum slopes (H:V, ≤20 ft) A ¾:1, B 1:1, C 1½:1.
- Tabulate previous vs revised item-by-item: change, justified or not, resulting demand/capacity.

## 5 Site layout, IFC
- Register every rule first: setbacks, easements, buffers, separations, fire-access widths/radii, grades, parking, utility clearances, service connections.
- Lay out in coordinates; verify with shapely: `within(parcel.buffer(-setback))` or per-edge distances, `distance`≥required, no overlaps, every element served by road and each required utility; keep a small margin.
- Write IFC (ifcopenshell) with required entity types, names, property sets, units; re-open and re-run every check on the written file.
- Feasibility first; then cut cost (earthwork balance, pavement, utility length).

## 6 Sequencing, temporary works
- Per stage: load path, temporary supports and removal order, existing structure under construction loads, protection and egress of occupied areas.
- Lifts: load+rigging+block ≤ chart capacity at actual radius and configuration, with project margin; outrigger pressure ≤ ground capacity.
- Hold points, inspections, logistics, schedule logic (predecessors, durations, calendars); cite drawing/spec per claim.

## 7 Estimates, fees
- Earthwork: average-end-area; bank/loose/compacted via swell and shrinkage.
- Verify quantities, units, unit-cost source and date, escalation by index ratio, location factor.
- Markups in the project's order and base; recompute every extension, subtotal, total.
- Compare with bids/benchmarks: % variance, driver items, supportable or not, corrections. Fees: contract basis, scope change, hours×rates.

## 8 Hard constraints, traps
- Usually hard: bearing, settlement, FS, capacity≥design flow with freeboard, RC≥spec, setbacks/clearances/grades, staged stability.
- Traps: ksf/psf/tsf/kPa (1 ksf=47.88 kPa, 1 tsf=2 ksf); pcf vs kN/m³ (62.4 pcf=9.81 kN/m³); total vs effective stress; net vs gross; factored loads vs allowables; log10 not ln; wrong Proctor; superseded revision; intensity units; one- vs two-way drainage.

## 9 State explicitly
Governing document, edition, clause; each value with unit; limit and margin or FS; assumptions; pass/fail; disposition with conditions and actions.
