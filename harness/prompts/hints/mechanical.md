# Mechanical method checklist

Project documents govern; replace any rule of thumb below with project values.

## 1. Thermal/fluids
- Q=ṁ·cp·ΔT [kW = kg/s·kJ/(kg·K)·K]. Water: Q[kW]≈4.19·(L/s)·ΔT[K]; Q[Btu/h]=500·gpm·ΔT[°F] (plain water; glycol ×SG·cp). Air: sensible Q[Btu/h]=1.08·cfm·ΔT[°F], latent 0.68·cfm·Δgr/lb, total 4.5·cfm·Δh[Btu/lb] (standard air 0.075 lb/ft³; correct for altitude); Q[kW]≈1.21·(m³/s)·ΔT[K].
- 1 ton=12,000 Btu/h=3.517 kW; 1 kW=3,412 Btu/h; kW/ton=3.517/COP=12/EER.
- Pump: P_hyd=ρ·g·Q·H; bhp=gpm·ft·SG/(3960·η_pump); input kW=0.746·bhp/(η_motor·η_VFD). Fan: bhp=cfm·in.wg/(6356·η); kW=(m³/s)·Pa/(1000·η). Affinity: Q∝N, H∝N², P∝N³; the cube law fails with static head or a fixed ΔP setpoint: intersect pump and system curves.
- Darcy-Weisbach: h_f=f·(L/D)·V²/(2g), f from Colebrook/Swamee-Jain at Re=ρVD/μ; fittings K·V²/(2g). Hazen-Williams (turbulent water only): h_f[ft/100 ft]=0.2083·(100/C)^1.852·gpm^1.852/d[in]^4.8655. V[ft/s]=0.4085·gpm/d[in]². 1 psi=2.31 ft water=6.895 kPa.
- Velocity/pressure-drop limits are project criteria; check every size.
- NPSHa=(P_surface,abs−P_vapour)/(ρg)+z_static−h_f,suction ≥ NPSHr+margin, at hottest fluid and maximum flow.
- Cooling tower: range=T_in−T_out; approach=T_out−entering wet-bulb; capacity holds only at stated flow, range, approach and design wet-bulb. Heat rejection = evaporator load + compressor input = load·(1+1/COP). Makeup=evaporation+drift+blowdown; E≈Q_rej/h_fg (upper bound; use the project/manufacturer factor if given); blowdown+drift=E/(COC−1).
- Redundancy: N = units needed for design load; N+1 one spare; 2N two independent full-capacity systems. Prove capacity with the largest unit out ≥ load, derated to project conditions.
- Troubleshooting: reconcile trends against sequence of operations, setpoints, sensor calibration and an energy balance; state root cause, evidence, fix.

## 2. Life-cycle cost (NIST HB 135/FEMP unless the project differs)
- Take base date, study period, discount rate, escalation tables and cash-flow timing from the project. Constant dollars↔real rate, current dollars↔nominal rate; (1+d_nom)=(1+d_real)(1+inflation). Never mix.
- SPV=1/(1+d)^t. UPV=[(1+d)^n−1]/[d·(1+d)^n]. Escalating annual cost (A₀ base-date prices, end-of-year, constant e): PV=A₀·UPV*, UPV*=a·(1−a^n)/(1−a), a=(1+e)/(1+d) (UPV*=n if e=d). With year-by-year escalation, discount each year separately.
- LCC = first cost + PV of replacements, energy, water/sewer/chemical treatment and maintenance/repair − PV(residual). Residual = cost × unexpired-life fraction of the last investment, discounted from study end.
- Energy: kWh=Σ(input kW×hours) over load/ambient bins, fans/pumps/heaters included; add demand charges if tariffed.
- Same study period for all alternatives; discard non-compliant ones; lowest LCC wins. SIR=PV(operating savings)/PV(added investment+replacements−residual); SIR and payback only if asked. Add a sensitivity note.

## 3. MEP routing (code deliverables)
- Read README/API/example solution and any workspace-supplied checker first; keep exact function names, signatures, units, output schema.
- Model obstacles on the task grid: columns, beams, walls, equipment, keep-out and maintenance zones, existing services. Inflate by half the service outer size plus required clearance.
- Reserve an elevation band per system; route largest, least flexible services first; orthogonal 3-D grid, deterministic A*/Dijkstra (`networkx` if importable, else `heapq`); mark routed cells as obstacles.
- Verify independently: every segment–segment and segment–obstacle pair (axis-aligned box overlap on all three axes, the brief's tolerance; exempt only intended same-system joints); every required terminal/connection point served and graph-connected to its source; slopes, bend radii, maximum lengths if specified.
- Only then reduce cost (length, fittings, elevation changes), re-verifying after each change. Never ship a known clash or unserved terminal; if optimisation fails, ship the feasible baseline.
- Run the file from a fresh import (call the entry point).

## 4. Fire tests and simulations
- Validation: list what the test measured (furnace temperature history, thermocouple locations, failure times for insulation/integrity/load-bearing). Drive the model with the measured furnace exposure where available. Compare at the same locations and times; base relative differences on temperature rise, not absolute temperature. Use the project's metric (peak difference, time-to-criterion difference, normalised error) and acceptance band; say whether the deviation is conservative. E119 unexposed-face limits are rises of 139 °C average/181 °C single point (confirm in the report; ISO 834/EN 1363-1: 140/180 K). Discuss input uncertainty: temperature-dependent properties, moisture, emissivity, convective coefficients, boundary conditions.
- LES mesh: D*=(Q̇/(ρ∞·cp·T∞·√g))^(2/5) [Q̇ kW, cp kJ/(kg·K), T∞ K, D* m]. Report D*/δx; the commonly cited 4 (coarse) to 16 (fine) is guidance, not proof. Require near-cubic cells, aligned mesh interfaces with integer refinement ratios, and grid-sensitivity evidence on the quantity of interest. CFL ties δt to δx, so halving δx costs ≈16×.
- Non-converging solve: find the first symptom in the log (pressure iterations at maximum, velocity error, time-step collapse, instability warnings, mesh-interface errors) with time and location. Tabulate candidate causes (mesh quality/alignment, time step/CFL, vents/boundaries, material/reaction inputs, solver tolerance, initial conditions) with evidence for each. Disposition: accept with justification, rerun with specified changes, or reject; state which results may and may not be relied on.

## 5. Procedures (flush, clean, passivate, commission)
Prerequisites; LOTO/isolation; bypass sensitive equipment; temporary strainers/filters; flow for the specified velocity in the largest pipe, checked against pump capability; numbered steps with hold points and sign-offs; chemical dosing, contact time, PPE, neutralisation; sampling points, method and acceptance limits from the specification; disposal; contingency and roll-back; records.

## 6. Equivalency and service life
- Compare point-by-point with the basis of design at project conditions, not catalogue ratings: capacity, efficiency, electrical, dimensions/weight/clearances, connections, materials, controls/interfaces, certifications, warranty. Flag each deviation with impact; conclude accept, reject, or accept with conditions.
- Corrosion rate=(t_previous−t_measured)/interval; remaining life=(t_measured−t_minimum)/rate at the governing location; cite the inspection data.
- Tank shell (API 650/653 one-foot method, confirm edition): t=2.6·D·(H−1)·G/S+CA [in, ft, psi]; in-service t_min=2.6·(H−1)·D·G/(S·E).

## 7. Usually-hard constraints; traps
- Hard: capacity ≥ design load with redundancy; velocity/pressure limits; clearances, no clashes; temperature/pressure ratings; code-mandated efficiency/safety provisions; acceptance criteria.
- Traps: gpm↔L/s; ft head↔psi/kPa; tons↔kW; temperature differences (1 K=1.8 °F) converted as absolute temperatures; wet-bulb vs dry-bulb; design-day vs annual-average; per-unit vs total capacity; real vs nominal rates; undiscounted sums; superseded submittals or runs.
