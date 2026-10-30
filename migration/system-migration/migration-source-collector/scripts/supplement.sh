#!/bin/sh
# Restricted source-side supplement collector. No Python, eval or startup execution.
set -u
umask 077

usage() { printf '%s\n' 'Usage: sh scripts/supplement.sh --config <file> --run-dir <dir> --plan <tsv>'; }
die() { printf 'ERROR: %s\n' "$1" >&2; exit 2; }
has_cmd() { command -v "$1" >/dev/null 2>&1; }
config_get() {
  cfg_result=$3
  while IFS= read -r cfg_line || [ -n "$cfg_line" ]; do
    case "$cfg_line" in ''|'#'*) continue ;; esac
    if [ "${cfg_line%%=*}" = "$1" ]; then cfg_result=${cfg_line#*=}; break; fi
  done < "$2"
  printf '%s' "$cfg_result"
}
number() {
  case "$2" in ''|*[!0-9]*) die "$1 must be a positive integer" ;; esac
  [ "$2" -gt 0 ] && [ "$2" -le "$3" ] || die "$1 exceeds its hard budget"
}
is_true() { case "$1" in true|TRUE|1|yes|YES) return 0 ;; *) return 1 ;; esac; }
file_size() { bounded stat -c '%s' "$1" 2>/dev/null || bounded stat -f '%z' "$1" 2>/dev/null; }
file_mtime() { bounded stat -c '%Y' "$1" 2>/dev/null || bounded stat -f '%m' "$1" 2>/dev/null || printf '0\n'; }
hash_file() {
  if has_cmd sha256sum; then bounded sha256sum "$1" > "$TEMP/hash" || return 1
  elif has_cmd shasum; then bounded shasum -a 256 "$1" > "$TEMP/hash" || return 1
  else return 1; fi
  awk '{print $1}' "$TEMP/hash"
}
artifact_directory() {
  case "$category" in
    application|unknown) artifact_dir="$RUN_DIR/details/artifacts/applications/candidate" ;;
    config) artifact_dir="$RUN_DIR/details/artifacts/configs/supplemental" ;;
    frontend) artifact_dir="$RUN_DIR/details/artifacts/frontend" ;;
    component|database|middleware|runtime) artifact_dir="$RUN_DIR/details/artifacts/components" ;;
    service) artifact_dir="$RUN_DIR/details/artifacts/services" ;;
    source) artifact_dir="$RUN_DIR/details/artifacts/sources" ;;
    business_data) artifact_dir="$RUN_DIR/details/artifacts/business-data" ;;
    log) artifact_dir="$RUN_DIR/details/logs" ;;
    *) return 1 ;;
  esac
  # Check every ancestor, including category subdirectories supplied by prior runs.
  artifact_check=$artifact_dir
  while [ "$artifact_check" != "$RUN_DIR" ]; do
    [ ! -L "$artifact_check" ] || return 1
    [ ! -e "$artifact_check" ] || [ -d "$artifact_check" ] || return 1
    artifact_check=${artifact_check%/*}
  done
  mkdir -p "$artifact_dir"
}
sensitive() {
  # Conservative component/name denylist applies to both metadata and archive content.
  printf '%s\n' "$1" | LC_ALL=C grep -Eiq '(^|/)(dev|proc|sys|run|\.ssh|\.aws|\.gnupg|\.kube|credentials?|secrets?|licenses?)(/|$)|(^|/)(shadow|gshadow|id_rsa|id_ed25519|authorized_keys)(/|$)|(^|/)[^/]*(password|passwd|token|credential|secret|license)[^/]*($|/)|\.(pem|key|p12|pfx|jks|keystore|lic|license)$'
}
historical_path() {
  # Match whole components, including ancestors; never match similar prefixes.
  # Historical migration output is excluded independently of the sensitive denylist.
  case "/${1#/}/" in
    */kunpeng-migration/*|*/devkit-component-package/*) return 0 ;;
    *) return 1 ;;
  esac
}
safe_path() {
  sp=$1
  case "$sp" in /|'') return 1 ;; esac
  case "$sp" in /*) ;; *) return 1 ;; esac
  case "$sp" in *//*|*/./*|*/.|*/../*|*/..|*/) return 1 ;; esac
  # Controls and TSV/newline injection are never permitted.
  [ "$(printf '%s' "$sp" | LC_ALL=C tr -d '[:cntrl:]')" = "$sp" ] || return 1
  historical_path "$sp" && return 1
  sensitive "$sp" && return 1
  # Reject symlinks in EVERY path component, including intermediate ancestors.
  sp_current=$sp
  while [ "$sp_current" != / ]; do
    [ ! -L "$sp_current" ] || return 1
    sp_current=${sp_current%/*}
    [ -n "$sp_current" ] || sp_current=/
  done
  allowed=no
  saved_ifs=$IFS; IFS=:
  for allowed_root in $ALLOWED_ROOTS; do
    case "$sp" in "$allowed_root"|"$allowed_root"/*) allowed=yes; break ;; esac
  done
  IFS=$saved_ifs
  [ "$allowed" = yes ] && { [ -f "$sp" ] || [ -d "$sp" ]; }
}

CONFIG= RUN_DIR= PLAN=
while [ $# -gt 0 ]; do
  case "$1" in
    --config|--run-dir|--plan)
      [ $# -ge 2 ] || die "Missing option value"
      case "$1" in --config) CONFIG=$2 ;; --run-dir) RUN_DIR=$2 ;; --plan) PLAN=$2 ;; esac
      shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "Unknown argument: $1" ;;
  esac
done
[ -f "$CONFIG" ] && [ -r "$CONFIG" ] || die 'Readable config required'
[ -f "$PLAN" ] && [ -r "$PLAN" ] || die 'Readable plan required'
case "$RUN_DIR" in /*) ;; *) die 'Absolute run directory required' ;; esac
# Output must not traverse a symlink either; canonical directory only.
case "$RUN_DIR" in /|*//*|*/./*|*/.|*/../*|*/..|*/) die 'Non-normalized run directory' ;; esac
out_check=$RUN_DIR
while [ "$out_check" != / ]; do
  [ ! -L "$out_check" ] || die 'Symlink in run directory'
  out_check=${out_check%/*}; [ -n "$out_check" ] || out_check=/
done
SCAN="$RUN_DIR/details/internal/scan-results"
[ -d "$SCAN" ] || die 'Invalid run directory'
AUDIT="$RUN_DIR/details/internal/audit/audit.tsv"
[ -f "$AUDIT" ] || die 'Run audit file missing'
# Reject substituted output paths before opening them.
for out_check in "$RUN_DIR/details" "$RUN_DIR/details/internal" "$SCAN" "$RUN_DIR/details/internal/audit" "$AUDIT" "$SCAN/file-index.tsv" "$SCAN/collected-artifacts.tsv" "$SCAN/supplement-evidence.tsv" "$SCAN/scan-coverage.tsv" "$RUN_DIR/details/artifacts" "$RUN_DIR/details/logs" "$RUN_DIR/details/internal/supplement"; do
  [ ! -L "$out_check" ] || die 'Symlink in output path'
done
LOCK="$SCAN/.supplement.lock"
mkdir "$LOCK" 2>/dev/null || die 'Supplement already running; inspect stale lock before retry'
TEMP=
cleanup() { [ -z "$TEMP" ] || rm -rf "$TEMP"; rmdir "$LOCK" 2>/dev/null || :; }
trap cleanup 0
trap 'exit 2' 1 2 15
mkdir -p "$RUN_DIR/details/internal/supplement" || die 'Cannot create evidence directory'
TEMP=$(mktemp -d "$RUN_DIR/details/internal/supplement/.work.XXXXXX") || die 'Cannot create private workspace'

ALLOWED_ROOTS=$(config_get SUPPLEMENT_ALLOWED_ROOTS "$CONFIG" '/opt:/srv:/app:/apps:/data:/home:/usr/local:/etc:/var/www:/var/lib')
# Root permission is never implicitly widened to /, /dev, /proc, /sys or /run.
saved_ifs=$IFS; IFS=:
for allowed_root in $ALLOWED_ROOTS; do
  case "$allowed_root" in /|''|/dev*|/proc*|/sys*|/run*|*..*|*/|*//*|*/./*) die 'Unsafe allowed root' ;; /*) ;; *) die 'Allowed roots must be absolute' ;; esac
done
IFS=$saved_ifs
MAX_REQUESTS=$(config_get SUPPLEMENT_MAX_REQUESTS "$CONFIG" 20)
MAX_ENTRIES=$(config_get SUPPLEMENT_MAX_ENTRIES "$CONFIG" 1000)
MAX_DEPTH=$(config_get SUPPLEMENT_MAX_DEPTH "$CONFIG" 4)
MAX_TEXT=$(config_get SUPPLEMENT_MAX_TEXT_BYTES "$CONFIG" 65536)
MAX_SECONDS=$(config_get SUPPLEMENT_MAX_SECONDS "$CONFIG" 60)
COMMAND_SECONDS=$(config_get SUPPLEMENT_COMMAND_SECONDS "$CONFIG" 10)
MAX_BYTES=$(config_get SUPPLEMENT_MAX_BYTES "$CONFIG" 16777216)
MAX_SINGLE=$(config_get MAX_SINGLE_FILE_BYTES "$CONFIG" 2147483648)
MAX_TOTAL=$(config_get MAX_TOTAL_PACKAGE_BYTES "$CONFIG" 32212254720)
MIN_FREE=$(config_get MIN_FREE_SPACE_BYTES "$CONFIG" 10737418240)
MAX_INDEX=$(config_get MAX_INDEX_FILES "$CONFIG" 2000000)
for pair in "requests:$MAX_REQUESTS:20" "entries:$MAX_ENTRIES:10000" "depth:$MAX_DEPTH:10" "text:$MAX_TEXT:262144" "seconds:$MAX_SECONDS:300" "command_seconds:$COMMAND_SECONDS:30" "bytes:$MAX_BYTES:67108864" "single:$MAX_SINGLE:2147483648" "total:$MAX_TOTAL:1099511627776" "free:$MIN_FREE:1099511627776" "index:$MAX_INDEX:10000000"; do
  key=${pair%%:*}; remainder=${pair#*:}; number "$key" "${remainder%%:*}" "${remainder#*:}"
done
if has_cmd timeout; then TIMEOUT=timeout
elif has_cmd busybox && busybox timeout --help >/dev/null 2>&1; then TIMEOUT=busybox
else die 'timeout (or busybox timeout) required for enforceable source command budgets'; fi
START=$(date +%s)
bounded() {
  remaining=$((MAX_SECONDS - $(date +%s) + START))
  [ "$remaining" -gt 0 ] || return 124
  duration=$COMMAND_SECONDS
  [ "$duration" -le "$remaining" ] || duration=$remaining
  if [ "$TIMEOUT" = timeout ]; then timeout -s KILL "$duration" "$@"
  else busybox timeout -s KILL "$duration" "$@"; fi
}
INDEX="$SCAN/file-index.tsv"
COLLECTED="$SCAN/collected-artifacts.tsv"
EVIDENCE="$SCAN/supplement-evidence.tsv"
COVERAGE="$SCAN/scan-coverage.tsv"
[ -f "$INDEX" ] || printf 'path\tsize\tmtime\thint\n' > "$INDEX"
[ -f "$COLLECTED" ] || printf 'category\tclassification\tcomponent_hint\tsource_path\tcollected_path\tsize\tsha256\tconfidence\tdetection_basis\tstatus\n' > "$COLLECTED"
[ -f "$EVIDENCE" ] || printf 'action\tcategory\tsource_path\tevidence_path\tstatus\ttruncated\treason\n' > "$EVIDENCE"
[ -f "$COVERAGE" ] || printf 'probe\tscope\tstatus\tcount\tlimit\treason\terror_ref\n' > "$COVERAGE"
# Compute wc only once, not once per discovered file.
INDEX_COUNT=$(bounded wc -l < "$INDEX" | tr -d ' ')
case "$INDEX_COUNT" in ''|*[!0-9]*) die 'Unable to count file index within time budget' ;; esac
USED_BYTES=0
used=$(bounded du -sk "$RUN_DIR" 2>/dev/null | awk '{printf "%.0f", $1*1024}')
case "$used" in ''|*[!0-9]*) die 'Cannot determine package size within time budget' ;; esac
free=$(bounded df -Pk "$RUN_DIR" 2>/dev/null | awk 'NR==2 {printf "%.0f", $4*1024}')
case "$free" in ''|*[!0-9]*) die 'Cannot determine available space' ;; esac
[ "$free" -ge "$MIN_FREE" ] || die 'Free space threshold reached'
[ "$used" -lt "$MAX_TOTAL" ] || die 'Total package budget reached'

# Redact complete lines bearing credentials rather than attempting lossy partial parsing.
redact_text() {
  LC_ALL=C awk '
    BEGIN {blocked=0}
    /-----BEGIN .*PRIVATE KEY-----|-----BEGIN CERTIFICATE-----/ {blocked=1; print "[REDACTED BODY]"; next}
    /-----END / {if(blocked) {blocked=0; next}}
    blocked {next}
    {low=tolower($0)}
    low ~ /license[ :_-]*(agreement|certificate)|begin[ _-]*license/ {blocked=1; print "[REDACTED LICENSE BODY]"; next}
    low ~ /password|passwd|secret|token|credential|private[_-]?key/ && low ~ /[:=][ ]*[|>][ ]*$/ {blocked=1; print "[REDACTED SENSITIVE BODY]"; next}
    low ~ /password|passwd|pwd[=: ]|secret|token|credential|authorization|api[_-]?key|access[_-]?key|private[_-]?key|license|bearer |basic |[a-z]+:\/\/[^ \/]+:[^ \/]+@/ {print "[REDACTED SENSITIVE LINE]"; next}
    {gsub(/[\r\t]/," "); print}
  '
}
audit() {
  note=$(printf '%s' "$1" | tr '\t\r\n' '   ')
  printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$action" "$source" "${target:-}" "$status" "$note" >> "$AUDIT"
}
record() {
  clean_reason=$(printf '%s' "$reason" | redact_text | tr '\t\r\n' '   ')
  rel=
  [ -z "${target:-}" ] || rel=${target#"$RUN_DIR/"}
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$action" "$category" "$source" "$rel" "$status" "$truncated" "$clean_reason" >> "$EVIDENCE"
  printf 'supplement:%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$action" "$source" "$status" "$ENTRIES" "$MAX_ENTRIES" "$clean_reason" "$rel" >> "$COVERAGE"
  audit "$clean_reason"
}

# No find pipe: a bounded recursive walk stops traversal, not just its output.
walk() {
  [ "$ENTRIES" -lt "$MAX_ENTRIES" ] || { truncated=true; return; }
  [ $(( $(date +%s) - START )) -lt "$MAX_SECONDS" ] || { truncated=true; return; }
  ENTRIES=$((ENTRIES + 1))
  if historical_path "$1"; then
    truncated=true; reason='historical migration directory excluded from traversal'; return
  fi
  if ! safe_path "$1"; then truncated=true; return; fi
  if [ -f "$1" ]; then
    size=$(file_size "$1") || { truncated=true; return; }
    case "$size" in ''|*[!0-9]*) truncated=true; return ;; esac
    case "$mode" in
      INDEX_PATH)
        case "$1" in *.jar|*.war|*.properties|*.yml|*.yaml|*.xml|*.conf|*.cnf|*.ora|*.ini|*.json|*.service|*.sh|*.sql|*.so|*/build.gradle|*/settings.gradle|*/MANIFEST.MF)
          if [ "$INDEX_COUNT" -ge "$MAX_INDEX" ]; then truncated=true; return; fi
          printf '%s\t%s\t%s\t%s\n' "$1" "$size" "$(file_mtime "$1")" "${1##*.}" >> "$INDEX"
          INDEX_COUNT=$((INDEX_COUNT + 1)) ;;
        esac ;;
      PACKAGE_PATH|COLLECT_LOGS)
        if [ "$size" -gt "$MAX_SINGLE" ] || [ $((TREE_BYTES + size)) -gt "$MAX_BYTES" ] || [ $((USED_BYTES + TREE_BYTES + size)) -gt "$MAX_BYTES" ] || [ $((used + USED_BYTES + TREE_BYTES + size)) -ge "$MAX_TOTAL" ]; then truncated=true; return; fi
        if [ "$mode" = COLLECT_LOGS ]; then
          is_true "$(config_get INCLUDE_LOGS "$CONFIG" false)" || { truncated=true; return; }
          age=$(( $(date +%s) - $(file_mtime "$1") ))
          [ "$age" -le 604800 ] || return
          [ "$FILE_COUNT" -lt 20 ] || { truncated=true; return; }
        fi
        TREE_BYTES=$((TREE_BYTES + size)); FILE_COUNT=$((FILE_COUNT + 1))
        # tar receives only validated regular files, never recursively walks directories.
        printf '%s\n' "${1#/}" >> "$TEMP/files" ;;
      LIST_PATH) printf '%s\t%s\tfile\n' "$1" "$size" >> "$TEMP/raw" ;;
    esac
  elif [ -d "$1" ]; then
    [ "$mode" != LIST_PATH ] || printf '%s\t0\tdirectory\n' "$1" >> "$TEMP/raw"
    if [ "$2" -ge "$MAX_DEPTH" ]; then truncated=true; return; fi
    for child in "$1"/* "$1"/.[!.]* "$1"/..?*; do
      [ -e "$child" ] || [ -L "$child" ] || continue
      walk "$child" "$(( $2 + 1 ))"
      [ "$ENTRIES" -lt "$MAX_ENTRIES" ] || { truncated=true; break; }
      [ $(( $(date +%s) - START )) -lt "$MAX_SECONDS" ] || { truncated=true; break; }
    done
  else truncated=true; fi
}

TAB=$(printf '\t')
REQUEST_COUNT=0
ENTRIES=0
while IFS="$TAB" read -r action category source reason extra || [ -n "${action:-}" ]; do
  case "${action:-}" in ''|'#'*) continue ;; esac
  target= status=skipped truncated=false
  if [ "$REQUEST_COUNT" -ge "$MAX_REQUESTS" ] || [ $(( $(date +%s) - START )) -ge "$MAX_SECONDS" ]; then
    truncated=true; reason='supplement request/time budget exhausted'; record; break
  fi
  REQUEST_COUNT=$((REQUEST_COUNT + 1))
  case "$action" in READ_TEXT|READ_MANIFEST|LIST_PATH|QUERY_PACKAGE|INDEX_PATH|COPY_FILE|PACKAGE_PATH|COLLECT_LOGS) ;; *) reason='action not allowed'; record; continue ;; esac
  case "$category" in application|component|service|config|frontend|source|business_data|log|database|middleware|runtime|unknown) ;; *) reason='category not allowed'; record; continue ;; esac
  if [ -n "${extra:-}" ] || [ -z "$reason" ]; then reason='invalid plan columns or missing reason'; record; continue; fi
  if [ "$(printf '%s' "$source" | LC_ALL=C tr -d '[:cntrl:]')" != "$source" ]; then source='[invalid source]'; reason='control characters forbidden'; record; continue; fi
  if [ "$category" = log ] && [ "$action" != COLLECT_LOGS ]; then reason='logs require restricted COLLECT_LOGS'; record; continue; fi
  if [ "$action" = COLLECT_LOGS ] && [ "$category" != log ]; then reason='COLLECT_LOGS requires log category'; record; continue; fi
  if [ "$category" = business_data ] && ! is_true "$(config_get INCLUDE_BUSINESS_DATA "$CONFIG" true)"; then reason='business data disabled'; record; continue; fi
  if [ "$action" = QUERY_PACKAGE ]; then
    if ! printf '%s\n' "$source" | LC_ALL=C grep -Eq '^[A-Za-z0-9][A-Za-z0-9+_.:@-]{0,127}$'; then source='[invalid package]'; reason='invalid package name'; record; continue; fi
  elif historical_path "$source"; then reason='historical migration directory excluded'; record; continue
  elif ! safe_path "$source"; then reason='unsafe, missing, symlink, credential or out-of-bound path'; record; continue; fi
  tree_id=$(printf '%s' "$action:$source" | cksum | awk '{print $1}')
  target="$RUN_DIR/details/internal/supplement/$(date +%s)-$$-$REQUEST_COUNT-$tree_id.txt"
  : > "$TEMP/raw"; : > "$TEMP/files"
  rm -f "$TEMP/artifact"
  TREE_BYTES=0 FILE_COUNT=0
  mode=$action
  metadata_target=$target
  case "$action" in COPY_FILE|PACKAGE_PATH|COLLECT_LOGS)
    if ! artifact_directory; then target=; reason='unsafe or unavailable artifact directory'; record; continue; fi
    artifact_name=${metadata_target##*/}; artifact_name=${artifact_name%.txt}
    if [ "$action" = COPY_FILE ]; then target="$artifact_dir/$artifact_name-${source##*/}"
    else target="$artifact_dir/$artifact_name.tar.gz"; fi
    [ ! -e "$target" ] && [ ! -L "$target" ] || { target=; reason='artifact output already exists'; record; continue; } ;;
  esac
  case "$action" in
    READ_TEXT|READ_MANIFEST)
      [ -f "$source" ] || { target=; reason='regular file required'; record; continue; }
      size=$(file_size "$source") || { target=; reason='stat failed'; record; continue; }
      case "$size" in ''|*[!0-9]*) target=; reason='invalid size'; record; continue ;; esac
      if [ "$action" = READ_MANIFEST ]; then
        case "$source" in
          *.jar|*.war)
            if ! has_cmd unzip; then target=; reason='unzip unavailable'; record; continue; fi
            # Only a fixed metadata member; no extraction and no arbitrary archive member.
            if ! bounded unzip -l "$source" META-INF/MANIFEST.MF > "$TEMP/manifest-list" 2>/dev/null; then target=; reason='manifest absent or archive unreadable'; record; continue; fi
            manifest_size=$(awk '$NF == "META-INF/MANIFEST.MF" && $1 ~ /^[0-9]+$/ {sum += $1} END {printf "%.0f", sum}' "$TEMP/manifest-list")
            if [ "$manifest_size" -gt "$MAX_TEXT" ]; then target=; reason='manifest expanded-size budget exceeded'; truncated=true; record; continue; fi
            bounded unzip -p "$source" META-INF/MANIFEST.MF 2>/dev/null | bounded head -c "$((MAX_TEXT + 1))" > "$TEMP/raw"
            [ -s "$TEMP/raw" ] && status=success || { status=partial; truncated=true; } ;;
          */MANIFEST.MF|*/manifest.mf|*/pom.xml|*/package.json)
            bounded head -c "$MAX_TEXT" "$source" > "$TEMP/raw" && status=success || status=failed ;;
          *) target=; reason='manifest metadata only'; record; continue ;;
        esac
      else
        # Reject binary/non-text inputs before exposing content.
        if ! has_cmd file || ! bounded file -b --mime-type "$source" | grep -Eq '^(text/|application/(json|xml|x-empty))'; then target=; reason='text MIME required'; record; continue; fi
        bounded head -c "$MAX_TEXT" "$source" > "$TEMP/raw" && status=success || status=failed
      fi
      [ "$size" -le "$MAX_TEXT" ] || truncated=true ;;
    QUERY_PACKAGE)
      if has_cmd rpm; then bounded rpm -q --qf '%{NAME}\t%{VERSION}-%{RELEASE}\t%{ARCH}\n' -- "$source" > "$TEMP/raw" 2>/dev/null && status=success || status=failed
      elif has_cmd dpkg-query; then bounded dpkg-query -W '-f=${Package}\t${Version}\t${Architecture}\t${Status}\n' -- "$source" > "$TEMP/raw" 2>/dev/null && status=success || status=failed
      else status=skipped; reason='package provider unavailable'; fi ;;
    LIST_PATH|INDEX_PATH)
      walk "$source" 0
      status=success
      [ "$truncated" = false ] || status=partial
      [ "$action" != INDEX_PATH ] || printf 'indexed_count=%s\n' "$INDEX_COUNT" > "$TEMP/raw" ;;
    COPY_FILE)
      [ -f "$source" ] || { target=; reason='regular file required'; record; continue; }
      size=$(file_size "$source") || { target=; reason='stat failed'; record; continue; }
      if [ "$size" -gt "$MAX_SINGLE" ] || [ $((USED_BYTES + size)) -gt "$MAX_BYTES" ] || [ $((used + USED_BYTES + size)) -ge "$MAX_TOTAL" ]; then target=; reason='file or supplement byte budget reached'; record; continue; fi
      bounded cp "$source" "$TEMP/artifact" && status=success || status=failed ;;
    PACKAGE_PATH|COLLECT_LOGS)
      walk "$source" 0
      if [ "$FILE_COUNT" -eq 0 ]; then target=; status=partial; reason='no eligible files within archive budget'; record; continue; fi
      if bounded tar -czf "$TEMP/artifact" -C / --no-recursion --verbatim-files-from -T "$TEMP/files"; then status=success
      else status=failed; fi
      [ "$truncated" = false ] || { [ "$status" != success ] || status=partial; } ;;
  esac
  case "$action" in COPY_FILE|PACKAGE_PATH|COLLECT_LOGS)
    if [ -f "$TEMP/artifact" ] && [ "$status" != failed ]; then
      result_size=$(file_size "$TEMP/artifact") || { target=; status=failed; reason='artifact stat failed'; record; continue; }
      case "$result_size" in ''|*[!0-9]*) target=; status=failed; reason='invalid artifact size'; record; continue ;; esac
      result_hash=$(hash_file "$TEMP/artifact") || { target=; status=failed; reason='artifact hash failed'; record; continue; }
      if ! printf '%s\n' "$result_hash" | LC_ALL=C grep -Eq '^[0-9a-f]{64}$'; then target=; status=failed; reason='invalid artifact hash'; record; continue; fi
      if [ "$result_size" -gt "$MAX_SINGLE" ] || [ $((USED_BYTES + result_size)) -gt "$MAX_BYTES" ] || [ $((used + USED_BYTES + result_size)) -ge "$MAX_TOTAL" ]; then
        status=failed; target=; reason='archive output byte budget reached'
      elif mv "$TEMP/artifact" "$target"; then
        USED_BYTES=$((USED_BYTES + result_size))
        printf '%s\tsupplemental\tunresolved\t%s\t%s\t%s\t%s\tmedium\trestricted supplement\tcollected\n' "$category" "$source" "${target#"$RUN_DIR/"}" "$result_size" "$result_hash" >> "$COLLECTED"
        # Binary artifact is NEVER an LLM evidence body.
        artifact_target=$target
        target=$metadata_target
        printf 'artifact=%s\nsize=%s\nsha256=%s\n' "${artifact_target#"$RUN_DIR/"}" "$result_size" "$result_hash" > "$TEMP/raw"
      else status=failed; target=; fi
    else status=failed; target=; fi ;;
  esac
  if [ -n "$target" ]; then
    raw_size=$(file_size "$TEMP/raw")
    [ "$raw_size" -le "$MAX_TEXT" ] || { truncated=true; status=partial; }
    # Check command completion separately; a pipeline must not mask timeout failure.
    if ! bounded head -c "$MAX_TEXT" "$TEMP/raw" > "$TEMP/limited"; then
      target=; status=failed; truncated=true; reason='text command time budget exceeded'; record; break
    fi
    if ! redact_text < "$TEMP/limited" > "$TEMP/redacted"; then target=; status=failed; reason='evidence redaction failed'; record; break; fi
    result_size=$(file_size "$TEMP/redacted") || { target=; status=failed; reason='evidence stat failed'; record; break; }
    if [ $((USED_BYTES + result_size)) -gt "$MAX_BYTES" ] || [ $((used + USED_BYTES + result_size)) -ge "$MAX_TOTAL" ]; then status=failed; target=; reason='evidence byte budget reached'
    else mv "$TEMP/redacted" "$target" || die 'Evidence publish failed'; USED_BYTES=$((USED_BYTES + result_size)); fi
  fi
  [ "$truncated" = false ] || { [ "$status" != success ] || status=partial; }
  record
done < "$PLAN"
