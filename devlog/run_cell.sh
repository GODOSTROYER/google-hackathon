#!/usr/bin/env bash
# Run one experiment cell: write the cell into the entry, run eval/run.py, put the entry back.
#
#   devlog/run_cell.sh devlog/cells/<cell>.toml [extra eval/run.py args...]
#
# Started from the build spec's source (devlog/spec/orig/run_cell.sh); every deviation is
# marked `# fix:` here and listed in devlog/CHANGES.md.
#
# Environment (all optional):
#   PLE_DIR      the competition kit            (default: <devkit>/../ple)
#   HARNESS_DIR  the entry                      (default: <devkit>/../ple-harness)
#   RUNS_DIR     where run dirs go              (default: <devkit>/runs; must be outside the entry)
#   ENV_FILE     eval/run.py --env-file         (default: $PLE_DIR/local.env)
#   TASKS        comma-separated task ids, or "all" for the 29 dev tasks
#                (default: the cell's task_set; core-8 when the cell has none)
#   CONCURRENCY  eval/run.py --trials, i.e. how many tasks run AT ONCE (not repeats).
#                Unset: eval/run.py sizes it from Docker's CPUs and memory. TRIALS is an alias.
#   MODEL        fills the MODEL placeholder in a cell's cell_id / model_api (stage B, C, E cells)
#   CELL_SUFFIX  appended to the cell_id ("-<suffix>"), so a smoke run or a run on other tasks is
#                not pooled with the cell's real runs
#   EXPORT=1     final-artifacts run: no --no-export, and the cell must already be the entry's
#                committed config (nothing is rewritten, nothing is restored)
#   APPLY_ONLY=1 write the cell into the entry and stop (to commit it before an EXPORT=1 run)
#   DRY_RUN=1    print eval/run.py's command line and the cell record; the entry is not touched
#                (except together with EXPORT=1, where the cell is applied for the git check and put back)
#   PYTHON       interpreter for the TOML conversion (default: python3; needs >= 3.11)
set -euo pipefail
cell=${1:?usage: run_cell.sh devlog/cells/<cell>.toml [extra eval/run.py args...]}
shift
extra_args=("$@")   # fix: extra arguments go to eval/run.py (e.g. --rebuild, --attempts 1)

# fix: paths are configurable and do not depend on the current directory (CHANGES #26)
devkit=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
PLE_DIR=${PLE_DIR:-$devkit/../ple}
HARNESS_DIR=${HARNESS_DIR:-$devkit/../ple-harness}
RUNS_DIR=${RUNS_DIR:-$devkit/runs}
PYTHON=${PYTHON:-python3}
die() { echo "run_cell.sh: $*" >&2; exit 2; }
[ -f "$cell" ] || die "cell file $cell not found"
[ -f "$PLE_DIR/eval/run.py" ] || die "no eval/run.py under PLE_DIR=$PLE_DIR"
[ -f "$HARNESS_DIR/submission.yaml" ] || die "no submission.yaml under HARNESS_DIR=$HARNESS_DIR"
PLE_DIR=$(cd "$PLE_DIR" && pwd)
HARNESS_DIR=$(cd "$HARNESS_DIR" && pwd -P)
cell=$(cd "$(dirname "$cell")" && pwd)/$(basename "$cell")
ENV_FILE=${ENV_FILE:-$PLE_DIR/local.env}
RUNS_DIR=$(realpath -m "$RUNS_DIR")
case "$RUNS_DIR/" in "$HARNESS_DIR"/*) die "RUNS_DIR must be outside the entry (eval/run.py refuses it, and it would change the harness digest)";; esac
mkdir -p "$RUNS_DIR"

core8=seismic-diaphragm-shear,foundation-strategy,lv-cable-sizing,mv-conveyance-study,pre-application-capacity-response,data-hall-mep-routing,heat-rejection-life-cycle-cost,fire-test-validation-memo

# fix: the cell is parsed as TOML, once, on Python >= 3.11, and a failure stops the run. The
# spec read ids with grep/cut and wrote "{}" as the harness config when tomllib was missing,
# which would have run every cell with the default knobs under the cell's name (CHANGES #27)
work=$(mktemp -d)
"$PYTHON" - "$cell" "${MODEL:-}" "$work/harness_config.json" "${CELL_SUFFIX:-}" > "$work/vars" <<'PY'
import json, sys
if sys.version_info < (3, 11):
    sys.exit(f"run_cell.sh: {sys.executable} is Python {sys.version.split()[0]}; the cell conversion needs >= 3.11 (tomllib). Set PYTHON.")
import tomllib
path, model, out, suffix = sys.argv[1:5]
with open(path, "rb") as f:
    cell = tomllib.load(f)
for key in ("cell_id", "model_api"):
    if not isinstance(cell.get(key), str) or not cell[key]:
        sys.exit(f"run_cell.sh: {path} has no {key}")
if any(isinstance(v, (dict, list)) for v in cell.values()):
    sys.exit(f"run_cell.sh: {path} must be flat (the harness reads a flat harness_config.json)")
if "MODEL" in cell["cell_id"] or "MODEL" in cell["model_api"]:
    if not model:
        sys.exit(f"run_cell.sh: {path} uses the MODEL placeholder: set MODEL=<model id>, e.g. MODEL=gemini-3.8-flash")
    cell["cell_id"] = cell["cell_id"].replace("MODEL", model)
    cell["model_api"] = cell["model_api"].replace("MODEL", model)
if suffix:
    cell["cell_id"] += "-" + suffix
if not cell["model_api"].startswith("google-cloud/"):
    sys.exit(f"run_cell.sh: model_api {cell['model_api']!r} is not a google-cloud/<id> model")
if any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for c in cell["cell_id"]):
    sys.exit(f"run_cell.sh: cell_id {cell['cell_id']!r} must be letters, digits, '.', '_' or '-'")
with open(out, "w") as f:
    f.write(json.dumps(cell, indent=2) + "\n")
print(cell["cell_id"]); print(cell["model_api"]); print(cell.get("task_set", "core8"))
PY
{ read -r id; read -r model; read -r task_set; } < "$work/vars"

# TASKS: env wins, then the cell's task_set
case "${TASKS:-$task_set}" in
  all|dev29) tasks="" ;;
  core8)     tasks=$core8 ;;
  *)         tasks=${TASKS:-} ; [ -n "$tasks" ] || die "unknown task_set '$task_set' in $cell" ;;
esac
# fix: --trials is CONCURRENCY (Harbor n_concurrent_trials), not repeats. Unset, eval/run.py sizes
# it from Docker's resources; the spec's fixed 8 oversubscribes any box under 48 CPUs / 130 GB,
# and contended CPUs lower timed scores (CHANGES #28)
conc=${CONCURRENCY:-${TRIALS:-}}

run_dir="$RUNS_DIR/${id}-$(date +%Y%m%d-%H%M%S)"
[ -e "$run_dir" ] && die "$run_dir exists already"
sidecar="$run_dir.cell.json"

# Put submission.yaml and harness_config.json back from the records in directory $1 (backup.<f> =
# a copy, clean.<f> = tracked and unmodified so `git checkout` is enough, absent.<f> = the file did
# not exist). Never stops half-way: a failing `git checkout` (for example .git/index.lock held by
# another git process) falls back to the copy, and the second file is handled whatever happened
# to the first. Returns 1 if a file could not be put back.
restore_from() {
  local dir=$1 f rc=0
  for f in submission.yaml harness_config.json; do
    if [ -e "$dir/clean.$f" ] && git -C "$HARNESS_DIR" checkout -- "$f" 2>/dev/null; then
      :
    elif [ -e "$dir/backup.$f" ]; then
      cp -p "$dir/backup.$f" "$HARNESS_DIR/$f" || rc=1
    elif [ -e "$dir/absent.$f" ]; then
      rm -f "$HARNESS_DIR/$f" || rc=1      # the file did not exist before the run
    else
      rc=1
    fi
  done
  return "$rc"
}

# one cell at a time per entry: two runs would overwrite each other's config. The lock directory
# also holds the backups of the two entry files, OUTSIDE the entry, so a run that was killed
# without a chance to clean up (SIGKILL, power loss) can still be undone by the next run.
lock="$RUNS_DIR/.lock-$(printf %s "$HARNESS_DIR" | cksum | cut -d' ' -f1)"
if ! mkdir "$lock" 2>/dev/null; then
  owner=$(cat "$lock/pid" 2>/dev/null || true)
  if [ -n "$owner" ] && ! kill -0 "$owner" 2>/dev/null; then
    # fix: a stale lock is recovered, not just reported (CHANGES #31)
    if [ -e "$lock/applied" ]; then
      restore_from "$lock" || die "stale lock $lock: run_cell.sh (pid $owner) died with its cell written into $HARNESS_DIR and the entry could not be put back. The original files are $lock/backup.*: copy them back by hand, then remove $lock."
      echo "run_cell.sh: stale lock: an earlier run_cell.sh (pid $owner) died with its cell still written into the entry. Restored submission.yaml and harness_config.json in $HARNESS_DIR from $lock." >&2
    else
      echo "run_cell.sh: removed the stale lock of an earlier run_cell.sh (pid $owner); the entry had not been modified." >&2
    fi
    rm -rf "$lock"
    mkdir "$lock" 2>/dev/null || die "another run_cell.sh took $lock just now"
  else
    die "another run_cell.sh is using $HARNESS_DIR (remove $lock if that is stale; if it holds backup.* files, copy them back into the entry first)"
  fi
fi
echo $$ > "$lock/pid"

in_git=0; entry_commit=""; entry_dirty=false
if [ "$(git -C "$HARNESS_DIR" rev-parse --show-toplevel 2>/dev/null)" = "$HARNESS_DIR" ]; then
  in_git=1
  # fix: --verify -q prints nothing in a repository without commits (plain `rev-parse HEAD`
  # prints the word HEAD before failing, which was recorded as the commit) (CHANGES #32)
  entry_commit=$(git -C "$HARNESS_DIR" rev-parse --verify -q HEAD 2>/dev/null || true)
  [ -z "$(git -C "$HARNESS_DIR" status --porcelain 2>/dev/null)" ] || entry_dirty=true
fi

# fix: put the entry back however the run ends (the spec's last line never ran when eval/run.py
# exited 1, which it does whenever a task is unmeasured). `git checkout` is used only for a file
# that is tracked and had no uncommitted edits; anything else is restored from a copy kept
# OUTSIDE the entry, so the owner's uncommitted work is never discarded (CHANGES #29)
restore=0; restore_failed=0
restore_entry() {
  [ "$restore" = 1 ] || return 0
  restore=0
  if restore_from "$lock"; then
    rm -f "$lock/applied"
    return 0
  fi
  restore_failed=1
  echo "run_cell.sh: COULD NOT RESTORE $HARNESS_DIR: submission.yaml / harness_config.json may still hold cell $id. The original files are $lock/backup.*; copy them back, then remove $lock." >&2
  return 1
}
finish() {
  code=$?
  set +e      # fix: nothing in the clean-up may stop the rest of it (CHANGES #29)
  restore_entry
  # the run dir must be empty when eval/run.py starts, so the cell record waits next to it
  if [ -d "$run_dir" ] && [ -e "$sidecar" ]; then mv "$sidecar" "$run_dir/cell.json"; else rm -f "$sidecar"; fi
  # the lock (and the backups in it) stays only when the entry could not be put back
  if [ "$restore_failed" = 0 ]; then rm -rf "$lock"; elif [ "$code" = 0 ]; then code=1; fi
  rm -rf "$work"
  exit "$code"
}
trap finish EXIT
trap 'exit 130' INT TERM

grep -q '^model_api:' "$HARNESS_DIR/submission.yaml" || die "submission.yaml has no model_api line"

# fix: a dry run does not touch the entry at all (it used to write the cell and rely on the
# clean-up to undo it). Only DRY_RUN=1 with EXPORT=1 still applies the cell, because the
# "entry equals its last commit with this cell applied" check needs it (CHANGES #33)
apply=1
if [ "${DRY_RUN:-}" = 1 ] && [ "${EXPORT:-}" != 1 ] && [ "${APPLY_ONLY:-}" != 1 ]; then apply=0; fi

if [ "$apply" = 1 ]; then
  for f in submission.yaml harness_config.json; do
    if [ ! -e "$HARNESS_DIR/$f" ]; then
      : > "$lock/absent.$f"
      continue
    fi
    cp -p "$HARNESS_DIR/$f" "$lock/backup.$f"
    if [ "$in_git" = 1 ] && git -C "$HARNESS_DIR" ls-files --error-unmatch "$f" >/dev/null 2>&1 \
        && git -C "$HARNESS_DIR" diff --quiet HEAD -- "$f" 2>/dev/null; then
      : > "$lock/clean.$f"
    fi
  done

  # model goes in submission.yaml, knobs go in the config file the harness reads
  : > "$lock/applied"
  restore=1
  sed -i "s|^model_api:.*|model_api: $model|" "$HARNESS_DIR/submission.yaml"
  cp "$work/harness_config.json" "$HARNESS_DIR/harness_config.json"
fi

if [ "${APPLY_ONLY:-}" = 1 ]; then
  restore=0
  rm -f "$lock/applied"
  echo "wrote $model and the knobs of $id into $HARNESS_DIR (submission.yaml, harness_config.json); nothing was run"
  exit 0
fi

export_flag=(--no-export)
if [ "${EXPORT:-}" = 1 ]; then
  # the artifacts must come from the committed harness: the cell has to be what is committed
  [ "$in_git" = 1 ] || { restore_entry; die "EXPORT=1 needs the entry to be a git repository"; }
  if [ -n "$(git -C "$HARNESS_DIR" status --porcelain)" ]; then
    restore_entry
    die "EXPORT=1: with this cell applied the entry differs from its last commit. Run APPLY_ONLY=1 $0 <cell>, commit the entry, then run EXPORT=1 again."
  fi
  restore=0
  rm -f "$lock/applied"
  export_flag=()
fi

cmd=(uv run python eval/run.py "$HARNESS_DIR" --env-file "$ENV_FILE" ${export_flag[@]+"${export_flag[@]}"})
[ -n "$tasks" ] && cmd+=(--tasks "$tasks")
[ -n "$conc" ] && cmd+=(--trials "$conc")
cmd+=(--out "$run_dir" ${extra_args[@]+"${extra_args[@]}"})

# fix: record which cell and which entry commit a run dir belongs to, so `collect.py --all`
# needs no --cell (CHANGES #30)
"$PYTHON" - "$work/harness_config.json" "$cell" "$sidecar" "$entry_commit" "$entry_dirty" \
    "$tasks" "$conc" "${EXPORT:-0}" "$HARNESS_DIR" "${CELL_SUFFIX:-}" ${extra_args[@]+"${extra_args[@]}"} <<'PY'
import json, sys, time
cfg, cell_file, out, commit, dirty, tasks, conc, export, entry, suffix = sys.argv[1:11]
json.dump({
    "cell_file": cell_file,
    "cell": json.load(open(cfg)),
    "entry": entry,
    "entry_commit": commit or None,
    "entry_dirty": dirty == "true",
    "tasks": tasks.split(",") if tasks else "all",
    "concurrency": int(conc) if conc else None,
    "export": export == "1",
    "cell_suffix": suffix or None,     # collect.py keeps suffixed (smoke) runs out of the per-model table
    "extra_args": sys.argv[11:],
    "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}, open(out, "w"), indent=2)
PY

if [ "${DRY_RUN:-}" = 1 ]; then
  printf 'DRY_RUN (cd %q &&' "$PLE_DIR"; printf ' %q' "${cmd[@]}"; printf ')\n'
  printf 'DRY_RUN cell.json: '; "$PYTHON" -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))))' "$sidecar"
  exit 0
fi

[ -f "$ENV_FILE" ] || die "env file $ENV_FILE not found (MODEL_PROXY_URL, MODEL_PROXY_KEY, HF_TOKEN; see README)"
set +e
(cd "$PLE_DIR" && "${cmd[@]}")
code=$?
set -e
# 0 = every task measured, 1 = some task unmeasured (the run is still usable), 130 = interrupted
echo "run_cell.sh: $id -> $run_dir (eval/run.py exit $code)"
exit "$code"
