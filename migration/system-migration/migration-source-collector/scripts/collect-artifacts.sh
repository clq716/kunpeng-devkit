#!/bin/sh
set -u
umask 077

usage() {
  echo "Usage: sh scripts/collect-artifacts.sh --config <file> --run-dir <dir>"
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

safe_name() {
  safe_value=$(printf '%s' "$1" | tr '/ :\t' '____' | tr -cd '[:alnum:]_.-')
  [ -n "$safe_value" ] && printf '%s' "$safe_value" || printf 'artifact'
}

clean_tsv() {
  printf '%s' "$1" | tr '\t\r\n' '   '
}

file_size() {
  size_file=$1
  if has_cmd stat; then
    stat -c '%s' "$size_file" 2>> "$ARTIFACT_ERRORS" || stat -f '%z' "$size_file" 2>> "$ARTIFACT_ERRORS" || echo 0
  else
    wc -c < "$size_file" 2>> "$ARTIFACT_ERRORS" || echo 0
  fi
}

dir_size() {
  size_path=$1
  if has_cmd du; then
    du -sk "$size_path" 2>> "$ARTIFACT_ERRORS" | awk '{printf "%.0f\n", $1*1024}'
  else
    echo 0
  fi
}

free_bytes() {
  free_path=$1
  if has_cmd df; then
    df -Pk "$free_path" 2>> "$ARTIFACT_ERRORS" | awk 'NR==2 {printf "%.0f\n", $4*1024}'
  else
    echo 0
  fi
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

path_id() {
  if has_cmd cksum; then
    printf '%s' "$1" | cksum | awk '{print $1}'
  else
    safe_name "$1"
  fi
}

run_find() {
  # Existing callers use one root, optional -L, then depth options and expression.
  # Keep -L before the root and global depth options outside the prune expression.
  find_follow=
  case "${1:-}" in -L|-H|-P) find_follow=$1; shift ;; esac
  find_root=$1
  shift
  collection_path_allowed "$find_root" artifact-find || return 0
  find_max= find_min=
  while [ $# -gt 0 ]; do
    case "$1" in
      -maxdepth) find_max=$2; shift 2 ;;
      -mindepth) find_min=$2; shift 2 ;;
      *) break ;;
    esac
  done
  set -- \( -type d \( -name kunpeng-migration -o -name devkit-component-package \) \) -prune -o \( "$@" \)
  [ -z "$find_min" ] || set -- -mindepth "$find_min" "$@"
  [ -z "$find_max" ] || set -- -maxdepth "$find_max" "$@"
  set -- "$find_root" "$@"
  [ -z "$find_follow" ] || set -- "$find_follow" "$@"
  if has_cmd find; then
    find "$@" 2>> "$ARTIFACT_ERRORS"
    find_rc=$?
  elif has_cmd busybox; then
    busybox find "$@" 2>> "$ARTIFACT_ERRORS"
    find_rc=$?
  else
    find_rc=127
  fi
  if [ -f "$SCAN_RESULTS/scan-coverage.tsv" ]; then
    find_status=partial
    [ "$find_rc" -eq 0 ] || find_status=failed
    printf 'artifact-find\t%s\t%s\tunknown\tbounded-depth\texit=%s; count in artifact index; intentional history-directory pruning\tdetails/internal/scan-results/artifact-probes.stderr\n' \
      "$(clean_tsv "$find_root")" "$find_status" "$find_rc" >> "$SCAN_RESULTS/scan-coverage.tsv"
  fi
  return "$find_rc"
}

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
[ -r "$SCRIPT_DIR/component-rules.sh" ] || die 'Trusted component rules are missing' 2
. "$SCRIPT_DIR/component-rules.sh"
# Compatibility with older trusted rules; use the shared predicate when present.
if ! has_cmd collection_ignored_path; then
  collection_ignored_path() {
    case "/${1#/}/" in
      */kunpeng-migration/*|*/devkit-component-package/*) return 0 ;;
    esac
    return 1
  }
fi

CONFIG=
RUN_DIR=
while [ $# -gt 0 ]; do
  case "$1" in
    --config) CONFIG=${2-}; shift 2 ;;
    --run-dir) RUN_DIR=${2-}; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "Unknown argument: $1" 2 ;;
  esac
done

[ -r "$CONFIG" ] || die "Config file is required and must be readable" 2
[ -d "$RUN_DIR/details/internal/scan-results" ] || die "Invalid run directory" 2

SCAN_RESULTS="$RUN_DIR/details/internal/scan-results"
ARTIFACTS="$RUN_DIR/details/artifacts"
AUDIT_FILE="$RUN_DIR/details/internal/audit/audit.tsv"
PROCESSES="$SCAN_RESULTS/processes.txt"
PROCESS_DETAILS="$SCAN_RESULTS/process-details.tsv"
PROCESS_ARGS="$SCAN_RESULTS/process-args.tsv"
SERVICES="$SCAN_RESULTS/services.txt"
SERVICE_FILES="$SCAN_RESULTS/service-files.txt"
FILE_INDEX="$SCAN_RESULTS/file-index.tsv"
COLLECTED_INDEX="$SCAN_RESULTS/collected-artifacts.tsv"
ARTIFACT_ERRORS="$SCAN_RESULTS/artifact-probes.stderr"
JAVA_LAUNCHES="$SCAN_RESULTS/java-launches.tsv"
JAVA_CLASSPATH="$SCAN_RESULTS/java-classpath.tsv"
# Consumer contract (main/discovery agents): classpath rows are references only.
# main_class entries require confirmation of the actual deployment package; neither
# deployment_root nor classpath directories authorize automatic archive/copy.
printf 'pid\tcomponent\tlaunch_mode\tentry_point\tworking_directory\tdeployment_root\n' > "$JAVA_LAUNCHES"
printf 'pid\tcomponent\tdeployment_root\tpath\trole\n' > "$JAVA_CLASSPATH"
: > "$ARTIFACT_ERRORS"
[ -f "$SCAN_RESULTS/deployment-clues.tsv" ] || printf 'path\tkind\tevidence\n' > "$SCAN_RESULTS/deployment-clues.tsv"
COMPONENT_VERSIONS="$SCAN_RESULTS/component-versions.tsv"
PARSED_NGINX="$SCAN_RESULTS/.parsed-nginx-configs.$$"
LIST_PREFIX="$SCAN_RESULTS/.artifact-list.$$"
LIST_SEQUENCE=0

[ -f "$AUDIT_FILE" ] || die "Run audit file is missing" 2
[ -f "$PROCESSES" ] || die "Process scan result is missing" 2
[ -f "$PROCESS_DETAILS" ] || die "Process detail scan result is missing" 2
[ -f "$PROCESS_ARGS" ] || die "Process argument scan result is missing" 2
[ -f "$FILE_INDEX" ] || die "File index is missing" 2
mkdir -p "$ARTIFACTS/applications/primary" "$ARTIFACTS/applications/primary_exploded" \
  "$ARTIFACTS/applications/candidate" "$ARTIFACTS/configs" "$ARTIFACTS/frontend" \
  || die "Cannot create artifact directories" 3

MIN_FREE=$(config_get MIN_FREE_SPACE_BYTES "$CONFIG" 10737418240)
MAX_TOTAL=$(config_get MAX_TOTAL_PACKAGE_BYTES "$CONFIG" 32212254720)
MAX_SINGLE=$(config_get MAX_SINGLE_FILE_BYTES "$CONFIG" 2147483648)
MAX_CANDIDATES=$(config_get MAX_CANDIDATE_APPLICATION_PACKAGES "$CONFIG" 500)
MAX_CONFIGS=$(config_get MAX_MIDDLEWARE_CONFIG_FILES "$CONFIG" 1000)
SPACE_RECHECK_INTERVAL_FILES=$(config_get SPACE_RECHECK_INTERVAL_FILES "$CONFIG" 50)

case "$MIN_FREE" in ''|*[!0-9]*) MIN_FREE=10737418240 ;; esac
case "$MAX_TOTAL" in ''|*[!0-9]*) MAX_TOTAL=32212254720 ;; esac
case "$MAX_SINGLE" in ''|*[!0-9]*) MAX_SINGLE=2147483648 ;; esac
case "$MAX_CANDIDATES" in ''|*[!0-9]*) MAX_CANDIDATES=500 ;; esac
case "$MAX_CONFIGS" in ''|*[!0-9]*) MAX_CONFIGS=1000 ;; esac
case "$SPACE_RECHECK_INTERVAL_FILES" in ''|*[!0-9]*|0) SPACE_RECHECK_INTERVAL_FILES=50 ;; esac

CANDIDATE_COUNT=0
CONFIG_COUNT=0
TAB=$(printf '\034')
# Preserve empty TSV fields: tab is IFS whitespace and collapses empty columns.
DETAIL_ROWS="$SCAN_RESULTS/.artifact-details.$$"
ARG_ROWS="$SCAN_RESULTS/.artifact-args.$$"
LOOKUP_DIR=$(mktemp -d "$SCAN_RESULTS/.artifact-lookup.XXXXXX") || die 'Cannot create artifact lookup directory' 3
trap 'rm -rf "$LOOKUP_DIR"; rm -f "$DETAIL_ROWS" "$ARG_ROWS"' 0 1 2 15
has_cmd cmp || die 'Path marker comparison tool is missing' 3
mkdir "$LOOKUP_DIR/args" "$LOOKUP_DIR/collected" "$LOOKUP_DIR/references" || die 'Cannot create artifact lookup buckets' 3
# Only input-sized maps: first process/detail row wins, argv stays in input order.
awk -v details="$PROCESS_DETAILS" -v args="$PROCESS_ARGS" -v rows="$DETAIL_ROWS" \
  -v argrows="$ARG_ROWS" -v buckets="$LOOKUP_DIR/args" 'BEGIN {OFS="\034"}
  FILENAME!=details && FILENAME!=args {if (!($1 in lines)) lines[$1]=$0; next}
  FILENAME==details {
    split($0,d,"\t")
    if (!(d[1] in cwd)) cwd[d[1]]=d[3]
    gsub(/\t/,"\034"); print $0,lines[d[1]] > rows; next
  }
  {
    split($0,a,"\t"); gsub(/\t/,"\034")
    print $0,cwd[a[1]],lines[a[1]] > argrows
    if (a[1] ~ /^[0-9]+$/) {
      file=buckets "/" a[1]; print $0 >> file; close(file)
    }
  }
' "$PROCESSES" "$PROCESS_DETAILS" "$PROCESS_ARGS" || die 'Cannot join process facts' 3
# Empty inputs must still produce readable row files.
[ -f "$DETAIL_ROWS" ] || : > "$DETAIL_ROWS"
[ -f "$ARG_ROWS" ] || : > "$ARG_ROWS"
: > "$PARSED_NGINX"
cleanup_artifact_temps() {
  rm -f "$PARSED_NGINX" "$DETAIL_ROWS" "$ARG_ROWS" "$LIST_PREFIX".* 2>> "$ARTIFACT_ERRORS" || true
  rm -rf "$LOOKUP_DIR" 2>> "$ARTIFACT_ERRORS" || true
}
trap cleanup_artifact_temps 0 1 2 15
printf 'category\tclassification\tcomponent_hint\tsource_path\tcollected_path\tsize\tsha256\tconfidence\tdetection_basis\tstatus\n' > "$COLLECTED_INDEX"

append_audit() {
  audit_action=$1
  audit_source=$2
  audit_target=$3
  audit_status=$4
  audit_note=$5
  printf '%s\t%s\t%s\t%s\t%s\t%s\n' \
    "$(date '+%Y-%m-%dT%H:%M:%S%z' 2>> "$ARTIFACT_ERRORS" || echo unknown)" \
    "$audit_action" "$audit_source" "$audit_target" "$audit_status" "$audit_note" \
    >> "$AUDIT_FILE"
}

# Check both spelling and resolved destination, including config symlinks.
# Intentional policy skips belong in audit, not truncation/missing schema fields.
collection_path_allowed() {
  if collection_ignored_path "$1" || \
    collection_ignored_path "$(normalize_java_path "$1" "${3:-$PWD}")"; then
    append_audit "${2:-auto_collect}" "$(clean_tsv "$1")" '' skipped \
      'intentional skip: ignored historical collection directory (original or canonical path)'
    return 1
  fi
  return 0
}

# Never dereference symlinks or hardlinks: exclusions must not expand scope.
archive_collection_directory() {
  append_audit auto_collect "$(clean_tsv "$2")" "$(clean_tsv "$1")" partial \
    'intentional exclusion of nested historical collection directories; links not dereferenced'
  set -- -czf "$1" \
    --exclude=kunpeng-migration --exclude='*/kunpeng-migration' --exclude='*/kunpeng-migration/*' \
    --exclude=devkit-component-package --exclude='*/devkit-component-package' --exclude='*/devkit-component-package/*' \
    -C "$(dirname "$2")" "$(basename "$2")"
  if [ "$archive_provider" = tar ]; then
    tar "$@" 2>> "$ARTIFACT_ERRORS"
  else
    busybox tar "$@" 2>> "$ARTIFACT_ERRORS"
  fi
}

append_record() {
  record_category=$(clean_tsv "$1")
  record_classification=$(clean_tsv "$2")
  record_component=$(clean_tsv "$3")
  record_source=$(clean_tsv "$4")
  record_collected=$(clean_tsv "$5")
  record_size=$(clean_tsv "$6")
  record_hash=$(clean_tsv "$7")
  record_confidence=$(clean_tsv "$8")
  record_basis=$(clean_tsv "$9")
  record_status=$(clean_tsv "${10}")
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
    "$record_category" "$record_classification" "$record_component" "$record_source" \
    "$record_collected" "$record_size" "$record_hash" "$record_confidence" \
    "$record_basis" "$record_status" >> "$COLLECTED_INDEX"
}

# Hash selects a private bucket, never identity: compare the complete real path.
path_bucket() {
  path_id "$1" | cut -c 1-64
}
path_marked() {
  marker_bucket="$LOOKUP_DIR/$1/bucket-$(path_bucket "$2")"
  for marker_file in "$marker_bucket"/*; do
    [ -f "$marker_file" ] || continue
    printf '%s' "$2" | cmp -s "$marker_file" - && return 0
  done
  return 1
}
mark_path() {
  marker_bucket="$LOOKUP_DIR/$1/bucket-$(path_bucket "$2")"
  mkdir -p "$marker_bucket" || return 1
  marker_number=0
  while [ -f "$marker_bucket/$marker_number" ]; do
    printf '%s' "$2" | cmp -s "$marker_bucket/$marker_number" - && return 0
    marker_number=$((marker_number + 1))
  done
  printf '%s' "$2" > "$marker_bucket/$marker_number"
}
already_collected() {
  path_marked collected "$1"
}

refresh_space() {
  current_free=$(free_bytes "$RUN_DIR")
  current_used=$(dir_size "$RUN_DIR")
  case "$current_free" in ''|*[!0-9]*) current_free=0 ;; esac
  case "$current_used" in ''|*[!0-9]*) current_used=0 ;; esac
  SPACE_FILES_SINCE_RECHECK=0
}
within_limits() {
  incoming_size=$1
  # Conservative allocation/directory allowance between full measurements.
  incoming_reserve=$(( (incoming_size + 4095) / 4096 * 4096 + 32768 ))
  if [ "$current_free" -gt 0 ] && [ "$current_free" -lt $((MIN_FREE + incoming_reserve)) ]; then
    return 1
  fi
  [ $((current_used + incoming_reserve)) -le "$MAX_TOTAL" ]
}
account_artifact_space() {
  accounted_size=$1
  accounted_reserve=$(( (accounted_size + 4095) / 4096 * 4096 + 32768 ))
  current_used=$((current_used + accounted_reserve))
  if [ "$current_free" -gt 0 ]; then
    current_free=$((current_free - accounted_reserve))
    # Do not mistake exhaustion for unavailable df data (legacy zero fallback).
    [ "$current_free" -gt 0 ] || { refresh_space; return 1; }
  fi
  SPACE_FILES_SINCE_RECHECK=$((SPACE_FILES_SINCE_RECHECK + 1))
  if [ "$SPACE_FILES_SINCE_RECHECK" -ge "$SPACE_RECHECK_INTERVAL_FILES" ]; then
    refresh_space
  fi
  [ "$current_used" -le "$MAX_TOTAL" ] &&
    { [ "$current_free" -eq 0 ] || [ "$current_free" -ge "$MIN_FREE" ]; }
}
# Called directly, not via command substitution: these counters belong to main sh.
refresh_space

relative_to_run() {
  relative_path=$1
  case "$relative_path" in
    "$RUN_DIR"/*) printf '%s' "${relative_path#"$RUN_DIR"/}" ;;
    *) printf '%s' "$relative_path" ;;
  esac
}

copy_file_artifact() {
  artifact_category=$1
  artifact_classification=$2
  artifact_component=$3
  artifact_source=$4
  artifact_confidence=$5
  artifact_basis=$6

  collection_path_allowed "$artifact_source" || return 1
  [ -f "$artifact_source" ] || return 1
  artifact_source=$(normalize_java_path "$artifact_source" "$PWD")
  already_collected "$artifact_source" && return 0

  if [ "$artifact_classification" = candidate ]; then
    if [ "$CANDIDATE_COUNT" -ge "$MAX_CANDIDATES" ]; then
      append_record "$artifact_category" "$artifact_classification" "$artifact_component" \
        "$artifact_source" '' 0 '' "$artifact_confidence" "$artifact_basis; candidate limit reached" skipped
      append_audit auto_collect "$artifact_source" '' skipped "candidate application limit reached"
      return 1
    fi
  fi
  if [ "$artifact_category" = config ] && [ "$CONFIG_COUNT" -ge "$MAX_CONFIGS" ]; then
    append_record "$artifact_category" "$artifact_classification" "$artifact_component" \
      "$artifact_source" '' 0 '' "$artifact_confidence" "$artifact_basis; config limit reached" skipped
    append_audit auto_collect "$artifact_source" '' skipped "middleware config limit reached"
    return 1
  fi

  artifact_size=$(file_size "$artifact_source")
  case "$artifact_size" in ''|*[!0-9]*) artifact_size=0 ;; esac
  if [ "$artifact_size" -gt "$MAX_SINGLE" ] || ! within_limits "$artifact_size"; then
    append_record "$artifact_category" "$artifact_classification" "$artifact_component" \
      "$artifact_source" '' "$artifact_size" '' "$artifact_confidence" "$artifact_basis; size limit reached" skipped
    append_audit auto_collect "$artifact_source" '' skipped "artifact size or free-space limit reached"
    return 1
  fi

  artifact_id=$(path_id "$artifact_source")
  artifact_base=$(safe_name "$(basename "$artifact_source")")
  case "$artifact_category" in
    application) artifact_dir="$ARTIFACTS/applications/$artifact_classification/$artifact_id" ;;
    config) artifact_dir="$ARTIFACTS/configs/$(safe_name "$artifact_component")/$artifact_id" ;;
    *) return 1 ;;
  esac
  artifact_target="$artifact_dir/$artifact_base"
  mkdir -p "$artifact_dir" || { refresh_space; return 1; }
  if cp -p "$artifact_source" "$artifact_target" 2>> "$ARTIFACT_ERRORS" || cp "$artifact_source" "$artifact_target" 2>> "$ARTIFACT_ERRORS"; then
    artifact_actual_size=$(file_size "$artifact_target")
    case "$artifact_actual_size" in ''|*[!0-9]*) artifact_actual_size=0 ;; esac
    if [ "$artifact_actual_size" -gt "$MAX_SINGLE" ] || ! account_artifact_space "$artifact_actual_size"; then
      refresh_space
      append_record "$artifact_category" "$artifact_classification" "$artifact_component" \
        "$artifact_source" '' "$artifact_actual_size" '' "$artifact_confidence" "$artifact_basis; size limit reached after copy" skipped
      append_audit auto_collect "$artifact_source" "$artifact_target" skipped "actual copy size or free-space limit reached"
      return 1
    fi
    artifact_size=$artifact_actual_size
    artifact_hash=$(hash_file "$artifact_target")
    artifact_relative=$(relative_to_run "$artifact_target")
    append_record "$artifact_category" "$artifact_classification" "$artifact_component" \
      "$artifact_source" "$artifact_relative" "$artifact_size" "$artifact_hash" \
      "$artifact_confidence" "$artifact_basis" collected
    append_audit auto_collect "$artifact_source" "$artifact_target" success "$artifact_classification: $artifact_basis"
    mark_path collected "$artifact_source" || die 'Cannot mark collected artifact' 3
    [ "$artifact_classification" = candidate ] && CANDIDATE_COUNT=$((CANDIDATE_COUNT + 1))
    [ "$artifact_category" = config ] && CONFIG_COUNT=$((CONFIG_COUNT + 1))
    return 0
  fi

  refresh_space
  append_record "$artifact_category" "$artifact_classification" "$artifact_component" \
    "$artifact_source" '' "$artifact_size" '' "$artifact_confidence" "$artifact_basis" failed
  append_audit auto_collect "$artifact_source" "$artifact_target" failed "$artifact_basis"
  return 1
}

package_directory_artifact() {
  artifact_component=$1
  artifact_source=$2
  artifact_confidence=$3
  artifact_basis=$4

  collection_path_allowed "$artifact_source" || return 1
  [ -d "$artifact_source" ] || return 1
  artifact_source=$(normalize_java_path "$artifact_source" "$PWD")
  already_collected "$artifact_source" && return 0
  refresh_space
  source_size=$(dir_size "$artifact_source")
  case "$source_size" in ''|*[!0-9]*) source_size=0 ;; esac
  if [ "$source_size" -gt "$MAX_TOTAL" ] || ! within_limits "$source_size"; then
    append_record application primary_exploded "$artifact_component" "$artifact_source" '' \
      "$source_size" '' "$artifact_confidence" "$artifact_basis; size limit reached" skipped
    return 1
  fi
  if has_cmd tar; then
    archive_provider=tar
  elif has_cmd busybox; then
    archive_provider=busybox
  else
    append_record application primary_exploded "$artifact_component" "$artifact_source" '' \
      "$source_size" '' "$artifact_confidence" "$artifact_basis; archive provider unavailable" skipped
    return 1
  fi

  artifact_id=$(path_id "$artifact_source")
  artifact_base=$(safe_name "$(basename "$artifact_source")")
  artifact_dir="$ARTIFACTS/applications/primary_exploded/$artifact_id"
  artifact_target="$artifact_dir/$artifact_base.tar.gz"
  mkdir -p "$artifact_dir" || { refresh_space; return 1; }
  archive_collection_directory "$artifact_target" "$artifact_source" || { refresh_space; return 1; }
  artifact_size=$(file_size "$artifact_target")
  case "$artifact_size" in ''|*[!0-9]*) artifact_size=0 ;; esac
  refresh_space
  if [ "$artifact_size" -gt "$MAX_SINGLE" ] || ! within_limits 0; then
    append_record application primary_exploded "$artifact_component" "$artifact_source" '' \
      "$artifact_size" '' "$artifact_confidence" "$artifact_basis; actual archive size limit reached" skipped
    append_audit auto_collect "$artifact_source" "$artifact_target" skipped 'actual archive size or free-space limit reached'
    return 1
  fi
  artifact_hash=$(hash_file "$artifact_target")
  artifact_relative=$(relative_to_run "$artifact_target")
  append_record application primary_exploded "$artifact_component" "$artifact_source" \
    "$artifact_relative" "$artifact_size" "$artifact_hash" "$artifact_confidence" "$artifact_basis" collected
  append_audit auto_collect "$artifact_source" "$artifact_target" success "primary_exploded: $artifact_basis"
  mark_path collected "$artifact_source" || die 'Cannot mark collected archive' 3
}

is_frontend_dir() {
  fe_dir=$1
  collection_path_allowed "$fe_dir" || return 1
  [ -d "$fe_dir" ] || return 1
  next_list_file
  fe_list=$NEXT_LIST_FILE
  fe_found=
  if has_cmd find || has_cmd busybox; then
    run_find "$fe_dir" -maxdepth 5 -type f \
      \( -iname '*.html' -o -iname '*.css' -o -iname '*.js' \) -print 2>> "$ARTIFACT_ERRORS" > "$fe_list"
    if [ -s "$fe_list" ]; then
      fe_found=1
    fi
  fi
  rm -f "$fe_list"
  [ -n "$fe_found" ]
}

package_frontend_artifact() {
  fe_component=$1
  fe_source=$2
  fe_confidence=$3
  fe_basis=$4
  fe_classification=${5:-active}

  collection_path_allowed "$fe_source" || return 1
  [ -d "$fe_source" ] || return 1
  fe_source=$(normalize_java_path "$fe_source" "$PWD")
  already_collected "$fe_source" && return 0
  refresh_space
  source_size=$(dir_size "$fe_source")
  case "$source_size" in ''|*[!0-9]*) source_size=0 ;; esac
  if [ "$source_size" -gt "$MAX_TOTAL" ] || ! within_limits "$source_size"; then
    append_record frontend "$fe_classification" "$fe_component" "$fe_source" '' \
      "$source_size" '' "$fe_confidence" "$fe_basis; size limit reached" skipped
    return 1
  fi
  if has_cmd tar; then
    archive_provider=tar
  elif has_cmd busybox; then
    archive_provider=busybox
  else
    append_record frontend "$fe_classification" "$fe_component" "$fe_source" '' \
      "$source_size" '' "$fe_confidence" "$fe_basis; archive provider unavailable" skipped
    return 1
  fi

  artifact_id=$(path_id "$fe_source")
  artifact_base=$(safe_name "$(basename "$fe_source")")
  artifact_dir="$ARTIFACTS/frontend/$artifact_id"
  artifact_target="$artifact_dir/$artifact_base.tar.gz"
  mkdir -p "$artifact_dir" || { refresh_space; return 1; }
  archive_collection_directory "$artifact_target" "$fe_source" || { refresh_space; return 1; }
  artifact_size=$(file_size "$artifact_target")
  case "$artifact_size" in ''|*[!0-9]*) artifact_size=0 ;; esac
  refresh_space
  if [ "$artifact_size" -gt "$MAX_SINGLE" ] || ! within_limits 0; then
    append_record frontend "$fe_classification" "$fe_component" "$fe_source" '' \
      "$artifact_size" '' "$fe_confidence" "$fe_basis; actual archive size limit reached" skipped
    append_audit auto_collect "$fe_source" "$artifact_target" skipped 'actual archive size or free-space limit reached'
    return 1
  fi
  artifact_hash=$(hash_file "$artifact_target")
  artifact_relative=$(relative_to_run "$artifact_target")
  append_record frontend "$fe_classification" "$fe_component" "$fe_source" \
    "$artifact_relative" "$artifact_size" "$artifact_hash" "$fe_confidence" "$fe_basis" collected
  append_audit auto_collect "$fe_source" "$artifact_target" success "frontend: $fe_basis"
  mark_path collected "$fe_source" || die 'Cannot mark collected frontend' 3
}

extract_nginx_roots() {
  nginx_cfg=$1
  sed 's/#.*//' "$nginx_cfg" 2>> "$ARTIFACT_ERRORS" |
    grep -Eo '(^|[[:space:]])[[:space:]]*(root|alias)[[:space:]]+[^;]*;' |
    sed -E 's/^.*[[:space:]](root|alias)[[:space:]]+//; s/^(root|alias)[[:space:]]+//; s/[[:space:]]*;.*$//' |
    grep -E '^/'
}

collect_frontend_around() {
  fe_base=$1
  collection_path_allowed "$fe_base" || return 0
  [ -d "$fe_base" ] || return 0
  for fe_name in static public dist web frontend html ui portal; do
    fe_candidate="$fe_base/$fe_name"
    [ -d "$fe_candidate" ] || continue
    is_frontend_dir "$fe_candidate" || continue
    package_frontend_artifact java-application "$fe_candidate" medium \
      "frontend resource directory beside deployed Java application ($fe_base)" candidate || true
  done
}

next_list_file() {
  LIST_SEQUENCE=$((LIST_SEQUENCE + 1))
  NEXT_LIST_FILE="$LIST_PREFIX.$LIST_SEQUENCE"
}

env_value() {
  env_blob=$1
  env_key=$2
  printf '%s' "$env_blob" | tr ';' '\n' | awk -F= -v key="$env_key" \
    '$1 == key { sub(/^[^=]*=/, ""); print; exit }'
}

component_for_line() {
  matched_component=$(component_match process "$1")
  case "$matched_component" in
    java-runtime) printf java-application ;;
    mariadb) printf mysql ;;
    '') printf unknown ;;
    *) printf '%s' "$matched_component" ;;
  esac
}

resolve_path() {
  raw_path=$1
  base_path=$2
  case "$raw_path" in
    /*) printf '%s' "$raw_path" ;;
    *) printf '%s/%s' "${base_path:-/}" "$raw_path" ;;
  esac
}

collect_config_dir() {
  config_component=$1
  config_dir=$2
  config_depth=$3
  config_basis=$4
  [ -d "$config_dir" ] || return 0
  next_list_file
  config_list=$NEXT_LIST_FILE
  if has_cmd find || has_cmd busybox; then
    run_find "$config_dir" -maxdepth "$config_depth" -type f \
      \( -name '*.conf' -o -name '*.cnf' -o -name '*.xml' -o -name '*.properties' -o \
         -name '*.yml' -o -name '*.yaml' -o -name '*.ini' -o -name '*.json' -o \
         -name 'jvm.options' -o -name 'enabled_plugins' -o -name 'setenv.sh' \) \
      -print 2>> "$ARTIFACT_ERRORS" > "$config_list"
    while IFS= read -r config_file; do
      copy_file_artifact config active_config "$config_component" "$config_file" high "$config_basis" || true
    done < "$config_list"
  fi
  rm -f "$config_list"
}

collect_deployment_dir() {
  deployment_component=$1
  deployment_dir=$2
  deployment_basis=$3
  [ -d "$deployment_dir" ] || return 0
  next_list_file
  deployment_list=$NEXT_LIST_FILE
  if has_cmd find || has_cmd busybox; then
    run_find "$deployment_dir" -maxdepth 2 -type f \
      \( -iname '*.jar' -o -iname '*.war' -o -iname '*.ear' \) -print 2>> "$ARTIFACT_ERRORS" > "$deployment_list"
    while IFS= read -r deployment_file; do
      # Nested WEB-INF/lib and container libraries are not deployed applications.
      is_library_path "$deployment_file" && continue
      is_library_path "$(normalize_java_path "$deployment_file" /)" && continue
      is_java_reference "$(normalize_java_path "$deployment_file" /)" && continue
      copy_file_artifact application primary "$deployment_component" "$deployment_file" high "$deployment_basis" || true
    done < "$deployment_list"
  fi
  rm -f "$deployment_list"
}

collect_tomcat_base() {
  tomcat_base=$1
  [ -d "$tomcat_base" ] || return 0
  for config_file in \
    "$tomcat_base/conf/server.xml" \
    "$tomcat_base/conf/web.xml" \
    "$tomcat_base/conf/context.xml" \
    "$tomcat_base/conf/catalina.properties" \
    "$tomcat_base/conf/logging.properties" \
    "$tomcat_base/conf/tomcat-users.xml" \
    "$tomcat_base/bin/setenv.sh"; do
    copy_file_artifact config active_config tomcat "$config_file" high "active CATALINA_BASE=$tomcat_base" || true
  done
  collect_config_dir tomcat "$tomcat_base/conf/Catalina" 4 "active Tomcat context configuration"

  webapps_dir="$tomcat_base/webapps"
  [ -d "$webapps_dir" ] || return 0
  collect_deployment_dir tomcat "$webapps_dir" "archive in active Tomcat appBase=$webapps_dir"
  next_list_file
  exploded_list=$NEXT_LIST_FILE
  if has_cmd find || has_cmd busybox; then
    run_find "$webapps_dir" -mindepth 1 -maxdepth 1 -type d -print 2>> "$ARTIFACT_ERRORS" > "$exploded_list"
    while IFS= read -r exploded_dir; do
      exploded_name=$(basename "$exploded_dir")
      if [ ! -f "$webapps_dir/$exploded_name.war" ]; then
        package_directory_artifact tomcat "$exploded_dir" medium \
          "exploded application in active Tomcat appBase; original WAR not found" || true
      fi
    done < "$exploded_list"
  fi
  rm -f "$exploded_list"
}

collect_jboss_root() {
  jboss_root=$1
  [ -d "$jboss_root" ] || return 0
  collect_config_dir jboss-wildfly "$jboss_root/standalone/configuration" 3 "active JBoss/WildFly configuration"
  collect_config_dir jboss-wildfly "$jboss_root/domain/configuration" 3 "active JBoss/WildFly domain configuration"
  collect_deployment_dir jboss-wildfly "$jboss_root/standalone/deployments" "archive in active JBoss/WildFly deployments"
  collect_deployment_dir jboss-wildfly "$jboss_root/domain/deployments" "archive in active JBoss/WildFly domain deployments"
}

collect_tongweb_root() {
  tongweb_root=$1
  [ -d "$tongweb_root" ] || return 0
  collect_config_dir tongweb "$tongweb_root/conf" 4 "active TongWeb configuration"
  collect_config_dir tongweb "$tongweb_root/config" 4 "active TongWeb configuration"
  for deployment_dir in "$tongweb_root/deploy" "$tongweb_root/deployments" "$tongweb_root/autodeploy" "$tongweb_root/applications"; do
    collect_deployment_dir tongweb "$deployment_dir" "archive in active TongWeb deployment directory"
  done
}

collect_resin_root() {
  resin_root=$1
  [ -d "$resin_root" ] || return 0
  collect_config_dir resin "$resin_root/conf" 4 "active Resin configuration"
  for config_file in "$resin_root/conf/resin.xml" "$resin_root/conf/resin.properties"; do
    copy_file_artifact config active_config resin "$config_file" high "active RESIN_HOME=$resin_root" || true
  done
}

collect_weblogic_domain() {
  domain_root=$1
  [ -d "$domain_root" ] || return 0
  collect_config_dir weblogic "$domain_root/config" 5 "active WebLogic domain configuration"
}

collect_elasticsearch_conf() {
  elastic_conf=$1
  [ -d "$elastic_conf" ] || return 0
  collect_config_dir elasticsearch "$elastic_conf" 3 "active Elasticsearch configuration"
}

collect_nginx_config() {
  nginx_config=$1
  nginx_depth=${2:-0}
  nginx_classification=${3:-active_config}
  nginx_confidence=${4:-high}
  nginx_basis=${5:-active Nginx configuration}
  collection_path_allowed "$nginx_config" || return 0
  [ -f "$nginx_config" ] || return 0
  grep -Fxq "$nginx_config" "$PARSED_NGINX" 2>> "$ARTIFACT_ERRORS" && return 0
  printf '%s\n' "$nginx_config" >> "$PARSED_NGINX"
  copy_file_artifact config "$nginx_classification" nginx "$nginx_config" "$nginx_confidence" "$nginx_basis" || true

  # Nginx root/alias 指令指向的静态资源目录属于迁移范围，采集其前端资源。
  if has_cmd grep && has_cmd sed; then
    next_list_file
    nginx_root_list=$NEXT_LIST_FILE
    extract_nginx_roots "$nginx_config" > "$nginx_root_list"
    while IFS= read -r nginx_root; do
      case "$nginx_root" in ''|*'$'*) continue ;; esac
      case "$nginx_root" in
        /*) resolved_root=$nginx_root ;;
        *) resolved_root="$(dirname "$nginx_config")/$nginx_root" ;;
      esac
      resolved_root=${resolved_root%/}
      [ -d "$resolved_root" ] || continue
      case "$resolved_root" in
        /|/proc/*|/sys/*|/dev/*|/run/*|/boot/*) continue ;;
      esac
      is_frontend_dir "$resolved_root" || continue
      package_frontend_artifact nginx "$resolved_root" high \
        "Nginx root/alias served frontend resource directory ($nginx_config)" active || true
    done < "$nginx_root_list"
    rm -f "$nginx_root_list"
  fi

  [ "$nginx_depth" -lt 3 ] || return 0

  next_list_file
  include_list=$NEXT_LIST_FILE
  awk '
    {
      line=$0
      sub(/#.*/, "", line)
      if (line ~ /^[[:space:]]*include[[:space:]]+/) {
        sub(/^[[:space:]]*include[[:space:]]+/, "", line)
        sub(/[[:space:]]*;[[:space:]]*$/, "", line)
        gsub(/^["\047]|["\047]$/, "", line)
        if (line != "") print line
      }
    }
  ' "$nginx_config" > "$include_list"
  while IFS= read -r include_pattern; do
    case "$include_pattern" in *'$'*) continue ;; esac
    case "$include_pattern" in
      /*) resolved_pattern=$include_pattern ;;
      *) resolved_pattern="$(dirname "$nginx_config")/$include_pattern" ;;
    esac
    include_dir=$(dirname "$resolved_pattern")
    include_name=$(basename "$resolved_pattern")
    next_list_file
    matched_list=$NEXT_LIST_FILE
    if [ -d "$include_dir" ] && { has_cmd find || has_cmd busybox; }; then
      run_find "$include_dir" -maxdepth 1 -type f -name "$include_name" -print 2>> "$ARTIFACT_ERRORS" > "$matched_list"
      while IFS= read -r included_config; do
        collect_nginx_config "$included_config" $((nginx_depth + 1)) \
          "$nginx_classification" "$nginx_confidence" "$nginx_basis"
      done < "$matched_list"
    elif [ -f "$resolved_pattern" ]; then
      collect_nginx_config "$resolved_pattern" $((nginx_depth + 1)) \
        "$nginx_classification" "$nginx_confidence" "$nginx_basis"
    fi
    rm -f "$matched_list"
  done < "$include_list"
  rm -f "$include_list"
}

is_component_detected() {
  detection_pattern=$1
  grep -Eiq "$detection_pattern" "$PROCESSES" 2>> "$ARTIFACT_ERRORS" ||
    grep -Eiq "$detection_pattern" "$SERVICES" 2>> "$ARTIFACT_ERRORS" ||
    grep -Eiq "$detection_pattern" "$SERVICE_FILES" 2>> "$ARTIFACT_ERRORS" ||
    grep -Eiq "$detection_pattern" "$SCAN_RESULTS/service-details.tsv" 2>> "$ARTIFACT_ERRORS" ||
    grep -Eiq "$detection_pattern" "$COMPONENT_VERSIONS" 2>> "$ARTIFACT_ERRORS" ||
    case "$detection_pattern" in
      *nginx*) awk -F '\t' 'NR > 1 && tolower($1) ~ /\/nginx\.conf$/ { found=1; exit } END { exit(found ? 0 : 1) }' "$FILE_INDEX" ;;
      *redis*)
        awk -F '\t' 'NR > 1 && tolower($1) ~ /\/redis[^\/]*\.conf$/ { found=1; exit } END { exit(found ? 0 : 1) }' "$FILE_INDEX" ||
          awk -F '\t' 'NR > 1 && $2 == "redis" && $5 == "DETECTED" { found=1; exit } END { exit(found ? 0 : 1) }' "$COMPONENT_VERSIONS"
        ;;
      *) return 1 ;;
    esac
}

collect_indexed_configs() {
  indexed_component=$1
  indexed_pattern=$2
  indexed_basis=$3
  next_list_file
  indexed_list=$NEXT_LIST_FILE
  awk -F '\t' -v pattern="$indexed_pattern" '
    NR > 1 {
      path=tolower($1)
      if (path ~ pattern) print $1
    }
  ' "$FILE_INDEX" > "$indexed_list"
  while IFS= read -r indexed_path; do
    [ -f "$indexed_path" ] || continue
    if [ "$indexed_component" = nginx ]; then
      collect_nginx_config "$indexed_path" 0 candidate_config medium "$indexed_basis"
    else
      copy_file_artifact config candidate_config "$indexed_component" "$indexed_path" medium "$indexed_basis" || true
    fi
  done < "$indexed_list"
  rm -f "$indexed_list"
}

collect_service_definitions() {
  service_component=$1
  service_pattern=$2
  [ -r "$SERVICE_FILES" ] || return 0
  while IFS= read -r service_path; do
    collection_path_allowed "$service_path" || continue
    [ -f "$service_path" ] || continue
    if printf '%s\n' "$service_path" | grep -Eiq "$service_pattern" || \
      grep -Eiq "$service_pattern" "$service_path" 2>> "$ARTIFACT_ERRORS"; then
      copy_file_artifact config service_config "$service_component" "$service_path" medium \
        "service definition associated with detected component" || true
    fi
  done < "$SERVICE_FILES"
}

normalize_java_path() {
  nj_path=$(resolve_path "$1" "$2")
  if has_cmd readlink; then
    nj_real=$(readlink -f "$nj_path" 2>/dev/null) && [ -n "$nj_real" ] && {
      printf '%s' "$nj_real"
      return
    }
    # BSD readlink has no -f: follow final symlinks without executing anything.
    nj_count=0
    while [ -L "$nj_path" ] && [ "$nj_count" -lt 40 ]; do
      nj_link=$(readlink "$nj_path" 2>/dev/null) || break
      nj_path=$(resolve_path "$nj_link" "$(dirname "$nj_path")")
      nj_count=$((nj_count + 1))
    done
  fi
  if [ -d "$nj_path" ]; then
    nj_real=$(CDPATH= cd -- "$nj_path" 2>/dev/null && pwd -P) && {
      printf '%s' "$nj_real"
      return
    }
  fi
  nj_parent=$(CDPATH= cd -- "$(dirname "$nj_path")" 2>/dev/null && pwd -P) && \
    nj_path="$nj_parent/$(basename "$nj_path")"
  printf '%s\n' "$nj_path" | awk -F/ '{
    n=0; for(i=1;i<=NF;i++) {
      if($i=="" || $i==".") continue
      if($i=="..") {if(n>0) n--; continue}
      a[++n]=$i
    }
    if(!n) printf "/"
    for(i=1;i<=n;i++) printf "/%s",a[i]
  }'
}

is_library_path() {
  case "$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')" in
    */lib/*|*/libs/*|*/lib64/*|*/plugins/*|*/modules/*|*/bin/*|*/jdk/*|*/jdk[0-9]*/*|*/jdk-*/*|*/jre/*|*/java-*-openjdk*/*|*/.m2/*|*/.gradle/caches/*|*/.ivy2/cache/*|*/.cache/*)
      return 0 ;;
  esac
  return 1
}

is_java_reference() {
  path_marked references "$1"
}

is_candidate_jar() {
  jar_path=$1
  # Caller supplies a normalized, reference-filtered candidate.
  # Exclusions precede manifests: Main-Class is also common in shared libraries.
  is_library_path "$1" && return 1
  is_library_path "$jar_path" && return 1
  if has_cmd unzip && [ "$(file_size "$jar_path")" -le "$MAX_SINGLE" ] && \
    component_bounded unzip -p "$jar_path" META-INF/MANIFEST.MF 2>> "$ARTIFACT_ERRORS" | grep -Eiq '^(Main-Class|Start-Class):'; then
    return 0
  fi
  case "$jar_path" in
    /app/*|/apps/*|/opt/*|/usr/local/*|/var/opt/*|/srv/*|/data/*|/home/*|/mnt/*|/workspace/*|*/deploy/*|*/deployments/*)
      return 0 ;;
  esac
  return 1
}

is_deployment_root() {
  collection_path_allowed "$1" || return 1
  case "$1" in
    ''|/|/app|/apps|/opt|/usr|/usr/local|/var|/var/opt|/srv|/data|/home|/mnt|/workspace|/tmp|/bin|/sbin|/lib|/lib64|/usr/bin|/usr/lib|/usr/lib64|/proc|/proc/*|/sys|/sys/*|/dev|/dev/*|/run|/run/*) return 1 ;;
  esac
  return 0
}

record_classpath_path() {
  cp_normal=${2:-}
  [ -n "$cp_normal" ] || cp_normal=$(normalize_java_path "$1" "$java_cwd")
  cp_role=dependency
  case "$java_component" in
    java-application|unknown) ;;
    *)
      if is_library_path "$1" || is_library_path "$cp_normal"; then cp_role=middleware_library; fi
      ;;
  esac
  printf '%s\t%s\t%s\t%s\t%s\n' "$java_pid" "$java_component" \
    "$(clean_tsv "$java_root")" "$(clean_tsv "$cp_normal")" "$cp_role" >> "$LIST_PREFIX.classpath-raw"
}

# Dependencies are references only, including directories and expanded wildcards.
collect_classpath() {
  classpath_list="$LIST_PREFIX.classpath"
  printf '%s\n' "$1" | awk 'BEGIN {FS=":"} {if(NF==0) print "."; for(i=1;i<=NF;i++) print ($i=="" ? "." : $i)}' > "$classpath_list"
  while IFS= read -r classpath_entry; do
    classpath_path=$(resolve_path "$classpath_entry" "$java_cwd")
    case "$classpath_path" in
      */\*)
        classpath_dir=$(normalize_java_path "${classpath_path%/\*}" /)
        record_classpath_path "$classpath_path" "${classpath_dir%/}/*"
        collection_path_allowed "${classpath_path%/\*}" || continue
        [ -d "$classpath_dir" ] || continue
        classpath_matches="$LIST_PREFIX.classpath-matches"
        run_find -L "$classpath_dir" -maxdepth 1 -type f -iname '*.jar' -print > "$classpath_matches" || true
        while IFS= read -r classpath_jar; do
          record_classpath_path "$classpath_jar"
        done < "$classpath_matches"
        rm -f "$classpath_matches" ;;
      *) record_classpath_path "$classpath_path" ;;
    esac
  done < "$classpath_list"
  rm -f "$classpath_list"
}

collect_java_launches() {
  : > "$LIST_PREFIX.java-parameters"
  : > "$LIST_PREFIX.classpath-raw"
  while IFS="$TAB" read -r java_pid java_exe java_workdir java_home java_env java_process_line; do
    [ "$java_pid" != pid ] || continue
    case "${java_exe##*/}" in java|java.bin) ;; *) continue ;; esac
    java_cwd=$(normalize_java_path "${java_workdir:-/}" /)
    java_parse="$LIST_PREFIX.java-parse"
    case "$java_pid" in ''|*[!0-9]*) continue ;; esac
    [ -f "$LOOKUP_DIR/args/$java_pid" ] || : > "$LOOKUP_DIR/args/$java_pid"
    # argv is data, never shell-evaluated. Stop JVM parsing at the launch entry.
    awk -F '\034' -v pid="$java_pid" '
      $1==pid {
        arg=$3
        if($2==0) next
        if(done) {
          if(tolower(arg) ~ /\.(jar|war|ear)$/) {sub(/^[^=]*=/,"",arg); print "parameter\034" arg}
          next
        }
        if(expect=="classpath") {cp=arg; explicit=1; expect=""; next}
        if(expect=="jar" || expect=="module") {mode=expect; entry=arg; done=1; expect=""; next}
        if(expect=="skip") {expect=""; next}
        if(arg=="-cp" || arg=="-classpath" || arg=="--class-path") {expect="classpath"; explicit=1; next}
        if(arg ~ /^(-cp|-classpath|--class-path|-Djava.class.path)=/) {sub(/^[^=]*=/,"",arg); cp=arg; explicit=1; next}
        if(arg=="-jar") {expect="jar"; next}
        if(arg=="-m" || arg=="--module") {expect="module"; next}
        if(arg ~ /^--module=/) {sub(/^[^=]*=/,"",arg); mode="module"; entry=arg; done=1; next}
        if(arg ~ /^(--module-path|-p|--upgrade-module-path|--add-modules|--limit-modules|--add-reads|--add-exports|--add-opens|--patch-module|--enable-native-access|--source)$/) {expect="skip"; next}
        if(arg ~ /^-/) next
        if(arg ~ /^@/ || arg ~ /\.(java|jar|war|ear)$/) {done=1; print "parameter\034" arg; next}
        mode="main_class"; entry=arg; done=1
      }
      END {print "mode\034" mode; print "entry\034" entry; print "explicit\034" (explicit+0); print "classpath\034" cp}
    ' "$LOOKUP_DIR/args/$java_pid" > "$java_parse"
    java_mode= java_entry= java_cp= java_explicit=0
    while IFS="$TAB" read -r java_kind java_value; do
      case "$java_kind" in
        mode) java_mode=$java_value ;;
        entry) java_entry=$java_value ;;
        explicit) java_explicit=$java_value ;;
        classpath) java_cp=$java_value ;;
        parameter) normalize_java_path "$java_value" "$java_cwd"; printf '\n' ;;
      esac
    done < "$java_parse" >> "$LIST_PREFIX.java-parameters"
    [ "$java_explicit" = 1 ] || java_cp=$(env_value "$java_env" CLASSPATH)
    java_component=$(component_match process "$java_entry")
    [ -n "$java_component" ] || java_component=$(component_for_line "$java_process_line")
    case "$java_component" in java-runtime|unknown) java_component=java-application ;; esac
    java_root=
    java_launch_allowed=yes
    collection_path_allowed "${java_workdir:-/}" || java_launch_allowed=no
    java_entry_original=$(resolve_path "$java_entry" "$java_cwd")
    if [ "$java_mode" = jar ]; then
      collection_path_allowed "$java_entry_original" || java_launch_allowed=no
      java_entry=$(normalize_java_path "$java_entry" "$java_cwd")
      if [ "$java_launch_allowed" = yes ]; then java_root=$(dirname "$java_entry"); fi
    elif [ "$java_launch_allowed" = yes ] && is_deployment_root "$java_cwd"; then
      java_root=$java_cwd
      case "${java_root##*/}" in bin|lib|libs|lib64) java_root=$(dirname "$java_root") ;; esac
      is_deployment_root "$java_root" || java_root=
    fi
    if [ "$java_launch_allowed" = yes ] && [ -z "$java_root" ] && [ -n "$java_cp" ]; then
      printf '%s\n' "$java_cp" | tr ':' '\n' > "$LIST_PREFIX.java-roots"
      while IFS= read -r java_root_entry; do
        collection_path_allowed "$(resolve_path "${java_root_entry:-.}" "$java_cwd")" || continue
        java_root_path=$(normalize_java_path "${java_root_entry:-.}" "$java_cwd")
        case "$java_root_path" in */\*|*.jar|*.war|*.ear) java_root_path=$(dirname "$java_root_path") ;; esac
        case "${java_root_path##*/}" in bin|lib|libs|lib64|classes) java_root_path=$(dirname "$java_root_path") ;; esac
        is_deployment_root "$java_root_path" || continue
        is_library_path "$java_root_path/" && continue
        java_root=$java_root_path
        break
      done < "$LIST_PREFIX.java-roots"
    fi
    if [ -n "$java_cp" ] || [ "$java_explicit" = 1 ]; then
      collect_classpath "$java_cp"
    fi
    if [ -n "$java_entry" ]; then
      printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$java_pid" "$java_component" "$java_mode" \
        "$(clean_tsv "$java_entry")" "$(clean_tsv "$java_cwd")" "$(clean_tsv "$java_root")" >> "$JAVA_LAUNCHES"
      if [ "$java_mode" = jar ] && [ "$java_launch_allowed" = yes ]; then
        copy_file_artifact application primary "$java_component" "$java_entry_original" high \
          "explicit java -jar launch for pid=$java_pid" || true
        if [ "$java_component" = java-application ]; then
          collect_frontend_around "$(dirname "$java_entry")" || true
        fi
      elif [ "$java_mode" = main_class ]; then
        printf '%s\tjava-main-class\tpid=%s; entry=%s; actual deployment package requires confirmation; not automatically archived\n' \
          "$(clean_tsv "$java_root")" "$java_pid" "$(clean_tsv "$java_entry")" >> "$SCAN_RESULTS/deployment-clues.tsv"
      fi
    fi
  done < "$DETAIL_ROWS"
}
collect_java_launches
# One stable dedup pass; a later middleware role overrides dependency only.
awk -F '\t' 'BEGIN {OFS="\t"}
  {key=$1 SUBSEP $4; if (!(key in row)) {order[++n]=key; row[key]=$0}
   if ($5=="middleware_library") middleware[key]=1}
  END {for(i=1;i<=n;i++) {key=order[i]; split(row[key],r,"\t")
    if(middleware[key]) r[5]="middleware_library"
    print r[1],r[2],r[3],r[4],r[5]}}
' "$LIST_PREFIX.classpath-raw" >> "$JAVA_CLASSPATH" || die 'Cannot deduplicate Java classpath' 3
awk -F '\t' 'NR>1 {print $4}' "$JAVA_CLASSPATH" > "$LIST_PREFIX.references"
awk '!seen[$0]++ {print}' "$LIST_PREFIX.references" "$LIST_PREFIX.java-parameters" > "$LIST_PREFIX.reference-paths"
while IFS= read -r reference_path; do
  mark_path references "$reference_path" || die 'Cannot index Java references' 3
done < "$LIST_PREFIX.reference-paths"
refresh_space

# 从进程环境恢复容器、中间件和数据库的活动目录。
while IFS="$TAB" read -r detail_pid detail_exe detail_cwd detail_java_home detail_env detail_process_line || [ -n "${detail_pid:-}" ]; do
  [ "${detail_pid:-}" = pid ] && continue
  detail_component=$(component_for_line "$detail_process_line")
  case "$detail_component" in
    tomcat)
      tomcat_base=$(env_value "$detail_env" CATALINA_BASE)
      [ -n "$tomcat_base" ] || tomcat_base=$(env_value "$detail_env" CATALINA_HOME)
      [ -n "$tomcat_base" ] && collect_tomcat_base "$tomcat_base"
      ;;
    tongweb)
      tongweb_root=$(env_value "$detail_env" TONGWEB_BASE)
      [ -n "$tongweb_root" ] || tongweb_root=$(env_value "$detail_env" TONGWEB_HOME)
      [ -n "$tongweb_root" ] && collect_tongweb_root "$tongweb_root"
      ;;
    jboss-wildfly)
      jboss_root=$(env_value "$detail_env" JBOSS_HOME)
      [ -n "$jboss_root" ] && collect_jboss_root "$jboss_root"
      ;;
    weblogic)
      domain_root=$(env_value "$detail_env" DOMAIN_HOME)
      [ -n "$domain_root" ] && collect_weblogic_domain "$domain_root"
      ;;
    resin)
      resin_root=$(env_value "$detail_env" RESIN_HOME)
      [ -n "$resin_root" ] && collect_resin_root "$resin_root"
      ;;
    elasticsearch)
      elastic_conf=$(env_value "$detail_env" ES_PATH_CONF)
      [ -n "$elastic_conf" ] && collect_elasticsearch_conf "$elastic_conf"
      ;;
    rabbitmq)
      rabbit_conf=$(env_value "$detail_env" RABBITMQ_CONFIG_FILE)
      if [ -n "$rabbit_conf" ]; then
        copy_file_artifact config active_config rabbitmq "$rabbit_conf" high "RABBITMQ_CONFIG_FILE for pid=$detail_pid" || \
          copy_file_artifact config active_config rabbitmq "$rabbit_conf.conf" high "RABBITMQ_CONFIG_FILE for pid=$detail_pid" || true
      fi
      ;;
    oracle)
      tns_admin=$(env_value "$detail_env" TNS_ADMIN)
      oracle_home=$(env_value "$detail_env" ORACLE_HOME)
      [ -n "$tns_admin" ] && collect_config_dir oracle "$tns_admin" 2 "active Oracle TNS_ADMIN"
      [ -n "$oracle_home" ] && collect_config_dir oracle "$oracle_home/network/admin" 2 "active Oracle network configuration"
      ;;
  esac
done < "$DETAIL_ROWS"

# 解析命令行中的显式配置路径和 Java 系统属性。
last_pid=
expect_config=
while IFS="$TAB" read -r arg_pid arg_index arg_value arg_row_cwd arg_process_line || [ -n "${arg_pid:-}" ]; do
  [ "${arg_pid:-}" = pid ] && continue
  if [ "$arg_pid" != "$last_pid" ]; then
    last_pid=$arg_pid
    expect_config=
    arg_component=$(component_for_line "$arg_process_line")
    arg_cwd=$arg_row_cwd
  fi
  if [ -n "$expect_config" ]; then
    config_path=$(resolve_path "$arg_value" "$arg_cwd")
    case "$expect_config" in
      nginx) collect_nginx_config "$config_path" ;;
      *) copy_file_artifact config active_config "$expect_config" "$config_path" high \
           "explicit process argument for pid=$arg_pid" || true ;;
    esac
    expect_config=
    continue
  fi
  case "$arg_component:$arg_value" in
    nginx:-c) expect_config=nginx ;;
    mysql:--defaults-file=*)
      copy_file_artifact config active_config mysql "${arg_value#*=}" high "mysqld --defaults-file for pid=$arg_pid" || true
      ;;
    redis:*.conf)
      config_path=$(resolve_path "$arg_value" "$arg_cwd")
      copy_file_artifact config active_config redis "$config_path" high "redis-server config argument for pid=$arg_pid" || true
      ;;
    dm:*.ini)
      config_path=$(resolve_path "$arg_value" "$arg_cwd")
      copy_file_artifact config active_config dm "$config_path" high "dmserver config argument for pid=$arg_pid" || true
      ;;
    java-application:*web.resources.static-locations=file:*)
      printf '%s\n' "${arg_value#*=}" | tr ',' '\n' | sed -n 's/^file://p' > "$LIST_PREFIX.java-static"
      while IFS= read -r java_static_dir; do
        java_static_dir=${java_static_dir%/}
        [ -d "$java_static_dir" ] || continue
        is_frontend_dir "$java_static_dir" || continue
        package_frontend_artifact java-application "$java_static_dir" high \
          "Spring external static resource location for pid=$arg_pid" active || true
      done < "$LIST_PREFIX.java-static"
      ;;
    *:-Dcatalina.base=*) collect_tomcat_base "${arg_value#*=}" ;;
    *:-Dcatalina.home=*) collect_tomcat_base "${arg_value#*=}" ;;
    *:-Djboss.home.dir=*) collect_jboss_root "${arg_value#*=}" ;;
    *:-Djboss.server.base.dir=*)
      jboss_base=${arg_value#*=}
      collect_config_dir jboss-wildfly "$jboss_base/configuration" 3 "active JBoss/WildFly server base"
      collect_deployment_dir jboss-wildfly "$jboss_base/deployments" "active JBoss/WildFly server base"
      ;;
    *:-Ddomain.home=*) collect_weblogic_domain "${arg_value#*=}" ;;
    *:-Dweblogic.RootDirectory=*) collect_weblogic_domain "${arg_value#*=}" ;;
    *:-Des.path.conf=*) collect_elasticsearch_conf "${arg_value#*=}" ;;
    *:-Epath.conf=*) collect_elasticsearch_conf "${arg_value#*=}" ;;
  esac
done < "$ARG_ROWS"

# 运行组件的标准配置位置作为显式参数缺失时的可靠回退。
if is_component_detected 'nginx'; then
  for config_file in /etc/nginx/nginx.conf /usr/local/nginx/conf/nginx.conf; do
    collect_nginx_config "$config_file" 0 active_config medium "standard path for detected Nginx"
  done
fi
if is_component_detected 'redis-server|redis_sentinel'; then
  for config_file in /etc/redis/redis.conf /etc/redis.conf /usr/local/etc/redis.conf; do
    copy_file_artifact config active_config redis "$config_file" medium "standard path for detected Redis" || true
  done
fi
if is_component_detected 'rabbitmq'; then
  for config_file in /etc/rabbitmq/rabbitmq.conf /etc/rabbitmq/advanced.config \
    /etc/rabbitmq/enabled_plugins /etc/rabbitmq/rabbitmq-env.conf; do
    copy_file_artifact config active_config rabbitmq "$config_file" medium "standard path for detected RabbitMQ" || true
  done
fi
if is_component_detected 'elasticsearch'; then
  collect_elasticsearch_conf /etc/elasticsearch
fi
if is_component_detected 'mysqld|mariadbd'; then
  for config_file in /etc/my.cnf /etc/mysql/my.cnf /etc/mysql/mysql.conf.d/mysqld.cnf /usr/local/mysql/my.cnf; do
    copy_file_artifact config active_config mysql "$config_file" medium "standard path for detected MySQL" || true
  done
fi
if is_component_detected 'resin'; then
  for config_file in /etc/resin/resin.xml /etc/resin/resin.properties; do
    copy_file_artifact config active_config resin "$config_file" medium "standard path for detected Resin" || true
  done
fi

for service_pair in \
  'nginx:nginx' \
  'redis:redis' \
  'rabbitmq:rabbit' \
  'elasticsearch:elastic' \
  'tomcat:tomcat|catalina' \
  'tongweb:tongweb' \
  'jboss-wildfly:wildfly|jboss' \
  'weblogic:weblogic' \
  'resin:resin' \
  'mysql:mysql|mariadb' \
  'oracle:oracle|tnslsnr' \
  'dm:dmserver|dameng'; do
  service_component=${service_pair%%:*}
  service_pattern=${service_pair#*:}
  is_component_detected "$service_pattern" && collect_service_definitions "$service_component" "$service_pattern"
done

# Unknown products are not discarded: collect bounded configuration/startup/deployment evidence.
collect_service_definitions unknown '.*'
collect_indexed_configs unknown \
  '\.(conf|cnf|properties|yml|yaml|xml|ini|ora|service|sh|bash|env)$|/(dockerfile[^\/]*|containerfile[^\/]*|procfile|jvm.options)$' \
  'unclassified configuration/startup/deployment evidence; not proof of active application'

# 对非标准安装目录使用文件索引定向回查，仍与活动配置区分。
is_component_detected 'nginx' && collect_indexed_configs nginx '/nginx\.conf$' "Nginx detected; matching config found in file index"
is_component_detected 'catalina|tomcat' && collect_indexed_configs tomcat \
  '/conf/(server|web|context)\.xml$|/conf/(catalina|logging)\.properties$|/bin/setenv\.sh$' \
  "Tomcat detected; matching config found in file index"
is_component_detected 'tongweb' && collect_indexed_configs tongweb \
  'tongweb.*/(conf|config)/.*\.(xml|properties|conf|yml|yaml|ini|json)$' \
  "TongWeb detected; matching config found in file index"
is_component_detected 'wildfly|jboss' && collect_indexed_configs jboss-wildfly \
  '(wildfly|jboss).*/(configuration|conf)/.*\.(xml|properties|conf)$' \
  "JBoss/WildFly detected; matching config found in file index"
is_component_detected 'weblogic' && collect_indexed_configs weblogic \
  'weblogic.*/config/.*\.(xml|properties)$' \
  "WebLogic detected; matching config found in file index"
is_component_detected 'redis-server|redis_sentinel' && collect_indexed_configs redis \
  '/redis[^\/]*\.conf$' "Redis detected; matching config found in file index"
is_component_detected 'rabbitmq' && collect_indexed_configs rabbitmq \
  '/(rabbitmq[^\/]*\.(conf|config)|advanced\.config|enabled_plugins)$' \
  "RabbitMQ detected; matching config found in file index"
is_component_detected 'elasticsearch' && collect_indexed_configs elasticsearch \
  '/(elasticsearch\.yml|jvm\.options|log4j2\.properties)$' \
  "Elasticsearch detected; matching config found in file index"
is_component_detected 'mysqld|mariadbd' && collect_indexed_configs mysql \
  '/(my|mysqld)\.cnf$' "MySQL detected; matching config found in file index"
is_component_detected 'resin' && collect_indexed_configs resin \
  '/(resin\.xml|resin\.properties)$' "Resin detected; matching config found in file index"
is_component_detected 'dmserver' && collect_indexed_configs dm \
  '/dm\.ini$' "DM detected; matching config found in file index"
is_component_detected 'tnslsnr|ora_pmon' && collect_indexed_configs oracle \
  '/(listener|tnsnames|sqlnet)\.ora$' "Oracle detected; matching config found in file index"

# 其他潜在应用包单独采集，避免与运行中应用包混淆。
next_list_file
candidate_list=$NEXT_LIST_FILE
awk -F '\t' '
  NR > 1 {
    path=tolower($1)
    if (path ~ /\.(jar|war|ear)$/) print $1
  }
' "$FILE_INDEX" > "$candidate_list"
while IFS= read -r candidate_path; do
  collection_path_allowed "$candidate_path" || continue
  [ -f "$candidate_path" ] || continue
  candidate_original=$candidate_path
  candidate_path=$(normalize_java_path "$candidate_path" /)
  is_library_path "$candidate_original" && continue
  is_library_path "$candidate_path" && continue
  printf '%s\n' "$candidate_path"
done < "$candidate_list" > "$LIST_PREFIX.candidate-normalized"
# Batch exclusion after normalization handles symlink aliases without per-JAR scans.
awk -v refs="$LIST_PREFIX.reference-paths" '
  FILENAME==refs {reference[$0]=1; next}
  !($0 in reference) && !seen[$0]++ {print}
' "$LIST_PREFIX.reference-paths" "$LIST_PREFIX.candidate-normalized" > "$candidate_list"
refresh_space
while IFS= read -r candidate_path; do
  case "$(printf '%s' "$candidate_path" | tr '[:upper:]' '[:lower:]')" in
    *.war|*.ear)
      copy_file_artifact application candidate java-application "$candidate_path" medium \
        "deployable archive found in configured scan roots" || true
      ;;
    *.jar)
      if is_candidate_jar "$candidate_path"; then
        copy_file_artifact application candidate java-application "$candidate_path" medium \
          "executable or deployment-path JAR found in configured scan roots" || true
      fi
      ;;
  esac
done < "$candidate_list"
rm -f "$candidate_list"

# 对已识别但没有成功采集配置的组件留下明确缺口记录。
for detected_pair in \
  'nginx:nginx' \
  'redis:redis-server|redis_sentinel' \
  'rabbitmq:rabbitmq' \
  'elasticsearch:elasticsearch' \
  'tomcat:catalina|tomcat' \
  'tongweb:tongweb' \
  'jboss-wildfly:wildfly|jboss' \
  'weblogic:weblogic' \
  'resin:resin' \
  'mysql:mysqld|mariadbd' \
  'oracle:tnslsnr|ora_pmon' \
  'dm:dmserver'; do
  detected_component=${detected_pair%%:*}
  detected_regex=${detected_pair#*:}
  if is_component_detected "$detected_regex" && ! awk -F '\t' -v component="$detected_component" \
    'NR > 1 && $1 == "config" && $3 == component && $10 == "collected" { found=1; exit } END { exit(found ? 0 : 1) }' \
    "$COLLECTED_INDEX"; then
    append_record config unresolved "$detected_component" '(unresolved)' '' 0 '' medium \
      "component detected but active configuration path was not resolved" missing
    append_audit auto_collect "$detected_component" '' partial "active configuration path unresolved"
  fi
done

cleanup_artifact_temps
trap - 0 1 2 15

PRIMARY_COUNT=$(awk -F '\t' 'NR > 1 && $1 == "application" && $2 ~ /^primary/ && $10 == "collected" { count++ } END { print count+0 }' "$COLLECTED_INDEX")
CANDIDATE_TOTAL=$(awk -F '\t' 'NR > 1 && $1 == "application" && $2 == "candidate" && $10 == "collected" { count++ } END { print count+0 }' "$COLLECTED_INDEX")
CONFIG_TOTAL=$(awk -F '\t' 'NR > 1 && $1 == "config" && $10 == "collected" { count++ } END { print count+0 }' "$COLLECTED_INDEX")
FRONTEND_COUNT=$(awk -F '\t' 'NR > 1 && $1 == "frontend" && $10 == "collected" { count++ } END { print count+0 }' "$COLLECTED_INDEX")
printf 'primary_application_packages=%s\ncandidate_application_packages=%s\nmiddleware_config_files=%s\nfrontend_resource_dirs=%s\n' \
  "$PRIMARY_COUNT" "$CANDIDATE_TOTAL" "$CONFIG_TOTAL" "$FRONTEND_COUNT" > "$SCAN_RESULTS/artifact-summary.env"
artifact_status=partial
artifact_reason='bounded evidence collection; candidate/config/size limits apply; see collected-artifacts.tsv statuses'
if awk -F '\t' 'NR>1 && $10=="skipped" {found=1} END {exit !found}' "$COLLECTED_INDEX"; then
  artifact_status=truncated
fi
if [ -f "$SCAN_RESULTS/scan-coverage.tsv" ]; then
  printf 'artifacts\tindexed-evidence\t%s\t%s\tcandidates=%s;configs=%s;single_bytes=%s;total_bytes=%s\t%s\tdetails/internal/scan-results/artifact-probes.stderr\n' \
    "$artifact_status" "$((PRIMARY_COUNT + CANDIDATE_TOTAL + CONFIG_TOTAL + FRONTEND_COUNT))" \
    "$MAX_CANDIDATES" "$MAX_CONFIGS" "$MAX_SINGLE" "$MAX_TOTAL" "$artifact_reason" >> "$SCAN_RESULTS/scan-coverage.tsv"
fi
append_audit auto_collect "$SCAN_RESULTS" "$COLLECTED_INDEX" "$artifact_status" \
  "primary=$PRIMARY_COUNT candidate=$CANDIDATE_TOTAL configs=$CONFIG_TOTAL frontend=$FRONTEND_COUNT; $artifact_reason"
