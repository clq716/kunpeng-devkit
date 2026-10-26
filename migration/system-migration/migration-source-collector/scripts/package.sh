#!/bin/sh
set -u
umask 077

usage() {
  echo "Usage: sh scripts/package.sh --config <file> --run-dir <dir>"
  echo "       sh scripts/package.sh --run-dir <dir> --validate-discovery-only"
}

die() {
  printf 'ERROR: %s\n' "$1" >&2
  exit "${2:-1}"
}

has_cmd() {
  command -v "$1" >/dev/null 2>&1
}

config_get() {
  cfg_key=$1
  cfg_file=$2
  cfg_default=${3-}
  cfg_value=
  [ -r "$cfg_file" ] || {
    printf '%s' "$cfg_default"
    return
  }
  while IFS= read -r cfg_line || [ -n "$cfg_line" ]; do
    case "$cfg_line" in ''|'#'*) continue ;; esac
    [ "${cfg_line%%=*}" = "$cfg_key" ] || continue
    cfg_value=${cfg_line#*=}
    break
  done < "$cfg_file"
  [ -n "$cfg_value" ] && printf '%s' "$cfg_value" || printf '%s' "$cfg_default"
}

hash_file() {
  hash_target=$1
  if has_cmd sha256sum; then
    sha256sum "$hash_target" | awk '{print $1}'
  elif has_cmd openssl; then
    openssl dgst -sha256 "$hash_target" | awk '{print $NF}'
  elif has_cmd shasum; then
    shasum -a 256 "$hash_target" | awk '{print $1}'
  else
    printf ''
  fi
}

file_size() {
  size_target=$1
  if has_cmd stat; then
    stat -c '%s' "$size_target" 2>/dev/null || stat -f '%z' "$size_target" 2>/dev/null || echo 0
  else
    wc -c < "$size_target" 2>/dev/null || echo 0
  fi
}

json_escape() {
  printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'
}

require_text() {
  required_file=$1
  required_text=$2
  required_label=$3
  grep -Fq "$required_text" "$required_file" ||
    die "$required_label is missing from $(basename "$required_file")" 3
}

validate_json_syntax() {
  json_file=$1
  if has_cmd jq; then
    jq empty "$json_file" >/dev/null 2>&1 || die "Invalid JSON: $json_file" 3
  else
    first_char=$(sed -n 's/^[[:space:]]*\([^[:space:]]\).*$/\1/p' "$json_file" | head -n 1)
    last_char=$(sed -n 's/.*\([^[:space:]]\)[[:space:]]*$/\1/p' "$json_file" | tail -n 1)
    [ "$first_char" = '{' ] && [ "$last_char" = '}' ] ||
      die "JSON boundary check failed: $json_file; install jq for full syntax validation" 3
  fi
}

validate_collected_path() {
  collected_path=$1
  [ -n "$collected_path" ] || die "A COLLECTED artifact has an empty collected_path" 3
  case "$collected_path" in
    details/artifacts/*|details/database-export/*|details/logs/*) ;;
    *) die "Collected artifact path is outside an allowed details directory: $collected_path" 3 ;;
  esac
  case "$collected_path" in
    *'/../'*|*'/..'|../*|/*) die "Unsafe collected artifact path: $collected_path" 3 ;;
  esac
  [ -e "$RUN_DIR/$collected_path" ] ||
    die "A COLLECTED artifact is missing from the run directory: $collected_path" 3
}

CONFIG=
VALIDATE_DISCOVERY_ONLY=false
RUN_DIR=
while [ $# -gt 0 ]; do
  case "$1" in
    --config) CONFIG=${2-}; shift 2 ;;
    --run-dir) RUN_DIR=${2-}; shift 2 ;;
    --validate-discovery-only) VALIDATE_DISCOVERY_ONLY=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "Unknown argument: $1" 2 ;;
  esac
done

if [ "$VALIDATE_DISCOVERY_ONLY" != true ]; then
  [ -r "$CONFIG" ] || die "Config file is required and must be readable" 2
fi
[ -d "$RUN_DIR/details" ] || die "Invalid run directory" 2

REPORT="$RUN_DIR/collection-report.md"
PLAN_JSON="$RUN_DIR/migration-plan.json"
INTERNAL_DIR="$RUN_DIR/details/internal"
ARCHITECTURE_SUMMARY="$INTERNAL_DIR/architecture-summary.json"
DETAILS_ARCHIVE="$RUN_DIR/details/devkit-source-scan-details.tar.gz"

[ -s "$REPORT" ] || die "collection-report.md must be generated before packaging" 3
[ -s "$PLAN_JSON" ] || die "migration-plan.json must be generated before packaging" 3

validate_json_syntax "$PLAN_JSON"
grep -Eq '\{\{[^}]*\}\}' "$REPORT" "$PLAN_JSON" 2>/dev/null &&
  die "Output still contains unfilled template placeholders" 3

for report_heading in \
  '# 鲲鹏迁移采集与规划报告' \
  '## 1. 采集概览' \
  '## 2. 部署架构' \
  '## 3. 已确认迁移范围' \
  '## 4. 应用迁移方式' \
  '## 5. 已确认迁移路线' \
  '## 6. 已采集制品' \
  '## 7. 目标侧待处理事项'; do
  require_text "$REPORT" "$report_heading" "Required report heading"
done

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
DISCOVERY_DIR="$INTERNAL_DIR/scan-results/discovery"
if [ -e "$DISCOVERY_DIR" ]; then
  [ -d "$DISCOVERY_DIR" ] || die "Discovery state is not a directory" 3
  [ -r "$SCRIPT_DIR/discovery.py" ] || die "Agent discovery tool is missing" 3
  python3 "$SCRIPT_DIR/discovery.py" validate --run-dir "$RUN_DIR" --final >/dev/null ||
    die "Discovery final validation failed; unresolved candidates or unaccepted gaps remain" 3
  # The report and architecture must be rendered from persisted state, not from
  # transient model output. Keep this outside migration-plan.json's schema.
  for discovery_heading in '### 全部发现候选' '### 排除项与依据' '### 扫描缺口与用户确认'; do
    require_text "$REPORT" "$discovery_heading" "Required discovery report heading"
  done
  python3 - "$DISCOVERY_DIR" "$ARCHITECTURE_SUMMARY" "$REPORT" <<'PYDISCOVERY' ||
import hashlib
import json
import sys
from pathlib import Path

root, summary_path, report_path = map(Path, sys.argv[1:])
try:
    summary = json.loads(summary_path.read_text(encoding='utf-8-sig'))
    candidates = [json.loads(line) for line in
                  (root / 'candidates.jsonl').read_text(encoding='utf-8').splitlines()
                  if line.strip()]
    state = json.loads((root / 'analysis/state.json').read_text(encoding='utf-8'))
    expected = {(item['candidate_id'], item['revision']) for item in candidates}
    if candidates != state['candidates']:
        raise ValueError('exported candidates differ from authoritative state')
    rendered = summary['discovery']['candidates']
    actual = {(item['candidate_id'], item['revision']) for item in rendered}
    if actual != expected or len(rendered) != len(expected):
        raise ValueError('architecture candidate inventory is stale or incomplete')
    for item in rendered:
        persisted = state['analyses'][item['candidate_id']]
        for field in ('revision', 'category', 'product', 'version', 'disposition', 'evidence_refs', 'reason', 'requested_evidence'):
            if item.get(field) != persisted.get(field):
                raise ValueError('architecture differs from persisted analysis: ' + field)
        if item['disposition'] not in ('recognized', 'excluded', 'needs_evidence', 'needs_confirmation'):
            raise ValueError('invalid architecture disposition')
        if not isinstance(item['evidence_refs'], list) or not item.get('reason'):
            raise ValueError('architecture lacks evidence references or disposition reason')
    discovery = summary['discovery']
    if discovery['generation'] != state['generation']:
        raise ValueError('architecture discovery generation is stale')
    excluded = [{key: item[key] for key in ('candidate_id', 'revision', 'reason', 'evidence_refs')}
                for item in rendered if item['disposition'] == 'excluded']
    if discovery['excluded_candidates'] != excluded:
        raise ValueError('architecture exclusions do not match current analyses')
    for rendered_key, state_key, default in (
            ('scan_gaps', 'coverage_gaps', []),
            ('user_confirmations', 'confirmations', {}),
            ('gap_acceptance', 'gap_acceptance', None),
            ('budget', 'build_budget', {})):
        if discovery[rendered_key] != state.get(state_key, default):
            raise ValueError('architecture differs from persisted state: ' + state_key)
    confirmations = state.get('confirmations', {})
    if not isinstance(confirmations, dict) or not isinstance(state.get('coverage_gaps'), list):
        raise ValueError('invalid confirmations or gaps state')
    budget = state.get('build_budget')
    if (not isinstance(budget, dict) or any(type(budget.get(key)) is not int or budget[key] <= 0
            for key in ('batch_size', 'max_batch_chars', 'max_card_chars'))):
        raise ValueError('persisted input budget is missing or invalid')
    if state['coverage_gaps']:
        acceptance = state.get('gap_acceptance')
        if (not isinstance(acceptance, dict) or not acceptance.get('reason', '').strip() or
                not state.get('gap_fingerprint') or
                acceptance.get('gap_fingerprint') != state['gap_fingerprint']):
            raise ValueError('current gaps lack matching explicit acceptance')
    for item in rendered:
        if item['disposition'] == 'needs_confirmation':
            confirmation = confirmations.get(item['candidate_id'], {})
            if (confirmation.get('revision') != item['revision'] or
                    type(confirmation.get('in_scope')) is not bool or
                    not confirmation.get('reason', '').strip()):
                raise ValueError('candidate lacks explicit current scope confirmation')
    projection = {key: state.get(key) for key in
                  ('generation', 'candidates', 'analyses', 'coverage_gaps',
                   'gap_acceptance', 'confirmations', 'build_budget')}
    fingerprint = hashlib.sha256(json.dumps(projection, ensure_ascii=False,
                              sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
    if discovery['state_sha256'] != fingerprint:
        raise ValueError('architecture state fingerprint is stale')
    marker = 'discovery-state-sha256: ' + fingerprint
    if marker not in report_path.read_text(encoding='utf-8-sig').splitlines():
        raise ValueError('report is not rendered from current discovery state')
    if summary['discovery']['state_ref'] != 'scan-results/discovery/':
        raise ValueError('architecture must reference persisted discovery state')
except (OSError, ValueError, KeyError, TypeError) as exc:
    print('ERROR: Invalid persisted discovery architecture: ' + str(exc), file=sys.stderr)
    sys.exit(1)
PYDISCOVERY
    die "Architecture summary must be generated from current persisted discovery state" 3
fi

PLAN_TOOL="$SCRIPT_DIR/migration_plan.py"
[ -r "$PLAN_TOOL" ] || die "Collector migration plan tool is missing: $PLAN_TOOL" 3
python3 "$PLAN_TOOL" validate --plan "$PLAN_JSON" --phase collector >/dev/null ||
  die "migration-plan.json failed collector contract validation" 3

PATH_LIST="$RUN_DIR/details/.migration-plan-paths.$$"
trap 'rm -f "$PATH_LIST"' 0 1 2 15
python3 - "$PLAN_JSON" > "$PATH_LIST" <<'PYPLAN' ||
path_list_failed=true
import json,sys
plan=json.load(open(sys.argv[1],encoding='utf-8-sig'))
route=plan.get('route') or {}
for group in ('middleware','database'):
    for item in route.get(group) or []:
        for value in (item.get('source') or {}).get('artifact_paths') or []:
            if isinstance(value,str) and value:
                print(value)
for app in route.get('application') or []:
    for package in app.get('packages') or []:
        value=package.get('local_path') if isinstance(package,dict) else None
        if isinstance(value,str) and value and not value.startswith('/'):
            print(value)
    for resource in app.get('frontend_resources') or []:
        value=resource.get('local_path') if isinstance(resource,dict) else None
        if isinstance(value,str) and value:
            print(value)
PYPLAN
[ "${path_list_failed:-false}" != true ] || die "Cannot read migration plan artifact paths" 3
while IFS= read -r main_collected_path || [ -n "$main_collected_path" ]; do
  validate_collected_path "$main_collected_path"
done < "$PATH_LIST"
rm -f "$PATH_LIST"

if has_cmd tar; then
  ARCHIVE_PROVIDER=tar
elif has_cmd busybox; then
  ARCHIVE_PROVIDER=busybox
else
  die "tar or busybox is required to build the final package; the collected directory is preserved" 5
fi

if [ -d "$INTERNAL_DIR" ]; then
  [ -s "$ARCHITECTURE_SUMMARY" ] ||
    die "details/internal/architecture-summary.json must be generated before packaging" 3
  validate_json_syntax "$ARCHITECTURE_SUMMARY"
  grep -Eq '\{\{[^}]*\}\}' "$ARCHITECTURE_SUMMARY" 2>/dev/null &&
    die "architecture-summary.json still contains unfilled template placeholders" 3
  for architecture_key in \
    '"schema_version"' \
    '"collection_id"' \
    '"summary"' \
    '"components"' \
    '"relations"' \
    '"supporting_refs"'; do
    require_text "$ARCHITECTURE_SUMMARY" "$architecture_key" "Required architecture summary field"
  done
  if has_cmd jq; then
    jq -e '
      (.collection_id | type == "string" and length > 0) and
      (.summary | type == "string" and length > 0) and
      (.components | type == "array") and
      (.relations | type == "array") and
      (.supporting_refs | type == "array")
    ' "$ARCHITECTURE_SUMMARY" >/dev/null 2>&1 ||
      die "architecture-summary.json failed semantic validation" 3
  fi

  ARTIFACT_INDEX="$INTERNAL_DIR/scan-results/collected-artifacts.tsv"
  VERSION_INDEX="$INTERNAL_DIR/scan-results/component-versions.tsv"
  AUDIT_FILE="$INTERNAL_DIR/audit/audit.tsv"
  [ -s "$ARTIFACT_INDEX" ] || die "Automatic artifact collection index is missing" 3
  [ -s "$VERSION_INDEX" ] || die "Component version probe index is missing" 3
  [ -f "$AUDIT_FILE" ] || die "Internal audit file is missing" 3
  TAB=$(printf '\t')
  while IFS="$TAB" read -r artifact_category artifact_classification artifact_component artifact_source artifact_collected artifact_size artifact_hash artifact_confidence artifact_basis artifact_status || [ -n "${artifact_category:-}" ]; do
    [ "${artifact_category:-}" = category ] && continue
    [ "${artifact_status:-}" = collected ] || continue
    validate_collected_path "$artifact_collected"
    actual_size=$(file_size "$RUN_DIR/$artifact_collected")
    [ "$actual_size" = "$artifact_size" ] ||
      die "Collected artifact size does not match its scan index: $artifact_collected" 3
    if [ -n "$artifact_hash" ]; then
      actual_hash=$(hash_file "$RUN_DIR/$artifact_collected")
      [ -n "$actual_hash" ] && [ "$actual_hash" = "$artifact_hash" ] ||
        die "Collected artifact checksum does not match its scan index: $artifact_collected" 3
    fi
  done < "$ARTIFACT_INDEX"
else
  [ -s "$DETAILS_ARCHIVE" ] || die "Source scan details are missing" 3
  if [ "$ARCHIVE_PROVIDER" = tar ]; then
    tar -tzf "$DETAILS_ARCHIVE" 2>/dev/null | grep -Eq '(^|/)architecture-summary\.json$' ||
      die "Existing source scan details archive lacks architecture-summary.json" 3
  else
    busybox tar -tzf "$DETAILS_ARCHIVE" 2>/dev/null | grep -Eq '(^|/)architecture-summary\.json$' ||
      die "Existing source scan details archive lacks architecture-summary.json" 3
  fi
fi

# Cleanup gate: validate the plan, all referenced paths and collected artifacts
# before returning. Do not create archives, append audit entries or rewrite plans.
[ "$VALIDATE_DISCOVERY_ONLY" != true ] || exit 0

WORK_DIR=$(config_get WORK_DIR "$CONFIG" '')
[ -n "$WORK_DIR" ] || die "WORK_DIR must be configured as an absolute path" 2
case "$WORK_DIR" in
  /|*/../*|*/..|*/./*|*/.) die "Invalid WORK_DIR" 2 ;;
  /*) ;;
  *) die "WORK_DIR must be an absolute path" 2 ;;
esac
WORK_DIR=${WORK_DIR%/}
case "$CONFIG" in
  */../*|*/..|*/./*|*/.) die "Invalid config file path" 2 ;;
esac
case "$CONFIG" in
  "$WORK_DIR"/work/*) ;;
  *) die "Config file must be stored under WORK_DIR/work" 2 ;;
esac
OUTPUT_DIR=$(config_get OUTPUT_DIR "$CONFIG" '')
[ "$OUTPUT_DIR" = "$WORK_DIR/runs" ] || die "OUTPUT_DIR must be WORK_DIR/runs" 2
case "$RUN_DIR" in
  "$OUTPUT_DIR"/migration-source-collector-*) ;;
  *) die "RUN_DIR must be stored under WORK_DIR/runs" 2 ;;
esac
mkdir -p "$WORK_DIR/logs" "$OUTPUT_DIR" || die "Cannot create work directories" 4
RUN_NAME=$(basename "$RUN_DIR")
PACKAGE_PATH="$OUTPUT_DIR/$RUN_NAME.tar.gz"
PACKAGE_TMP="$OUTPUT_DIR/.$RUN_NAME.tar.gz.tmp.$$"
DETAILS_TMP="$RUN_DIR/details/.devkit-source-scan-details.tar.gz.tmp.$$"
cleanup_package_temps() {
  rm -f "$PACKAGE_TMP" "$DETAILS_TMP"
}
trap cleanup_package_temps 0 1 2 15

if [ -d "$INTERNAL_DIR" ]; then
  printf '%s\tpackage_prepare\t%s\t%s\tprepared\toutput validated and scan details prepared\n' \
    "$(date '+%Y-%m-%dT%H:%M:%S%z' 2>/dev/null || echo unknown)" \
    "$RUN_DIR" "$PACKAGE_PATH" >> "$AUDIT_FILE"

  rm -f "$DETAILS_TMP"
  if [ "$ARCHIVE_PROVIDER" = tar ]; then
    tar -czf "$DETAILS_TMP" -C "$INTERNAL_DIR" . ||
      die "Cannot build source scan details archive" 5
    tar -tzf "$DETAILS_TMP" >/dev/null 2>&1 ||
      die "Source scan details archive verification failed" 5
  else
    busybox tar -czf "$DETAILS_TMP" -C "$INTERNAL_DIR" . ||
      die "Cannot build source scan details archive" 5
    busybox tar -tzf "$DETAILS_TMP" >/dev/null 2>&1 ||
      die "Source scan details archive verification failed" 5
  fi
  [ -s "$DETAILS_TMP" ] || die "Source scan details archive is empty" 5
  mv "$DETAILS_TMP" "$DETAILS_ARCHIVE" || die "Cannot finalize source scan details archive" 5
  case "$INTERNAL_DIR" in
    "$RUN_DIR/details/internal") rm -rf "$INTERNAL_DIR" ;;
    *) die "Unsafe internal directory" 5 ;;
  esac
fi

python3 "$PLAN_TOOL" set-source \
  --plan "$PLAN_JSON" \
  --collection-package "$PACKAGE_PATH" \
  --details-archive "details/devkit-source-scan-details.tar.gz" >/dev/null ||
  die "Cannot finalize source_environment in migration-plan.json" 5
python3 "$PLAN_TOOL" resolve-urls \
  --plan "$PLAN_JSON" \
  --reference "$SCRIPT_DIR/../references/migration-route-reference.md" >/dev/null ||
  die "Cannot resolve package URLs in migration-plan.json" 5
python3 "$PLAN_TOOL" validate --plan "$PLAN_JSON" --phase collector-final >/dev/null ||
  die "Final migration-plan.json validation failed" 5

rm -f "$PACKAGE_TMP"
if [ "$ARCHIVE_PROVIDER" = tar ]; then
  tar -czf "$PACKAGE_TMP" -C "$(dirname "$RUN_DIR")" "$RUN_NAME" ||
    die "Cannot create final package" 5
  tar -tzf "$PACKAGE_TMP" >/dev/null 2>&1 ||
    die "Final package verification failed" 5
else
  busybox tar -czf "$PACKAGE_TMP" -C "$(dirname "$RUN_DIR")" "$RUN_NAME" ||
    die "Cannot create final package" 5
  busybox tar -tzf "$PACKAGE_TMP" >/dev/null 2>&1 ||
    die "Final package verification failed" 5
fi
mv "$PACKAGE_TMP" "$PACKAGE_PATH" || die "Cannot publish final package" 5

PACKAGE_SHA256=$(hash_file "$PACKAGE_PATH")
PACKAGE_SIZE=$(file_size "$PACKAGE_PATH")
RUN_JSON=$(json_escape "$RUN_DIR")
PLAN_JSON_PATH=$(json_escape "$PLAN_JSON")
REPORT_JSON_PATH=$(json_escape "$REPORT")
PACKAGE_JSON=$(json_escape "$PACKAGE_PATH")

cat > "$OUTPUT_DIR/latest.json.tmp" <<EOF
{
  "run_dir": "$RUN_JSON",
  "migration_plan": "$PLAN_JSON_PATH",
  "collection_report": "$REPORT_JSON_PATH",
  "package": "$PACKAGE_JSON",
  "package_size": $PACKAGE_SIZE,
  "package_sha256": "$PACKAGE_SHA256"
}
EOF
mv "$OUTPUT_DIR/latest.json.tmp" "$OUTPUT_DIR/latest.json" ||
  die "Cannot update latest.json" 6

trap - 0 1 2 15
printf 'migration-plan.json: %s\n' "$PLAN_JSON"
printf '%s\n' "$PACKAGE_PATH"
