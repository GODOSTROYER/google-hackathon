#!/usr/bin/env bash
set -euo pipefail
cell=${1:?usage: run_cell.sh devlog/cells/<cell>.toml}
id=$(grep -E '^cell_id' "$cell" | cut -d'"' -f2)
model=$(grep -E '^model_api' "$cell" | cut -d'"' -f2)
tasks=${TASKS:-seismic-diaphragm-shear,foundation-strategy,lv-cable-sizing,mv-conveyance-study,pre-application-capacity-response,data-hall-mep-routing,heat-rejection-life-cycle-cost,fire-test-validation-memo}
trials=${TRIALS:-8}

# model goes in submission.yaml, knobs go in the config file the harness reads
sed -i "s|^model_api:.*|model_api: $model|" ../my-harness/submission.yaml
python3 - "$cell" > ../my-harness/harness_config.json <<'PY'
import sys, json
try:
    import tomllib
    print(json.dumps(tomllib.loads(open(sys.argv[1]).read()), indent=2))
except ModuleNotFoundError:
    print("{}")   # fall back to tomli or hand-write the json on Python < 3.11
PY

uv run python eval/run.py ../my-harness --env-file local.env --no-export \
  --tasks "$tasks" --trials "$trials" --out "runs/${id}-$(date +%Y%m%d-%H%M)"

git -C ../my-harness checkout submission.yaml harness_config.json || true
