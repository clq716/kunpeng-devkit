#!/bin/sh
set -u
umask 077

usage() {
  echo "Usage: sh scripts/collect.sh --config <migration-source-collector.env>"
}

die() {
  printf 'ERROR: %s\n' "$1" >&2
  exit "${2:-1}"
}

has_cmd() {
  command -v "$1" >/dev/null 2>&1
}

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname "$0")" 2>/dev/null && pwd)
[ -r "$SCRIPT_DIR/component-rules.sh" ] || die 'Trusted component rules are missing' 2
. "$SCRIPT_DIR/component-rules.sh"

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
    case "$cfg_line" in
      ''|'#'*) continue ;;
    esac
    [ "${cfg_line%%=*}" = "$cfg_key" ] || continue
    cfg_value=${cfg_line#*=}
    break
  done < "$cfg_file"
  [ -n "$cfg_value" ] && printf '%s' "$cfg_value" || printf '%s' "$cfg_default"
}

# Model-facing fields are single-line and fail closed on credential-like content.
redact_tsv() {
  printf '%s' "$1" | awk '
    BEGIN { RS="\034" }
    { gsub(/[\t\r\n]/, " "); lower=tolower($0)
      if (lower ~ /password|passwd|pwd|secret|token|credential|authorization|api[_-]?key|access[_-]?key|private[_-]?key/ ||
          $0 ~ /[[:alnum:]+.-]+:\/\/[^ \/]+@/) print "[REDACTED]"
      else printf "%s", $0
    }'
}

safe_name() {
  printf '%s' "$1" | tr '/ :	' '____' | tr -cd '[:alnum:]_.-'
}

detect_primary_ip() {
  detected_ip=
  if has_cmd ip; then
    detected_ip=$(ip -4 route get 1.1.1.1 2>/dev/null |
      awk '{
        for (i=1; i<=NF; i++) {
          if ($i == "src" && (i+1) <= NF) {
            print $(i+1)
            exit
          }
        }
      }')
    [ -n "$detected_ip" ] || detected_ip=$(ip -o -4 addr show scope global 2>/dev/null |
      awk '{sub(/\/.*/, "", $4); if ($4 !~ /^127\./) {print $4; exit}}')
  fi
  if [ -z "$detected_ip" ] && has_cmd hostname; then
    detected_ip=$(hostname -I 2>/dev/null |
      awk '{
        for (i=1; i<=NF; i++) {
          if ($i !~ /^127\./ && $i !~ /:/) {
            print $i
            exit
          }
        }
      }')
  fi
  if [ -z "$detected_ip" ] && has_cmd ip; then
    detected_ip=$(ip -o -6 addr show scope global 2>/dev/null |
      awk '{sub(/\/.*/, "", $4); print $4; exit}')
  fi
  printf '%s' "$detected_ip"
}

remove_managed_dir() {
  managed_dir=$1
  case "$managed_dir" in
    "$OUTPUT_DIR"/.migration-source-collector-*.collecting.*|\
    "$OUTPUT_DIR"/.migration-source-collector-*.previous.*)
      rm -rf "$managed_dir"
      ;;
    *)
      die "Refusing to remove unmanaged directory: $managed_dir" 8
      ;;
  esac
}

cleanup_stale_managed_dirs() {
  for stale_dir in \
    "$OUTPUT_DIR"/.migration-source-collector-*.collecting.* \
    "$OUTPUT_DIR"/.migration-source-collector-*.previous.*; do
    [ -e "$stale_dir" ] || continue
    stale_pid=${stale_dir##*.}
    case "$stale_pid" in
      ''|*[!0-9]*) ;;
      *) kill -0 "$stale_pid" 2>/dev/null && continue ;;
    esac
    remove_managed_dir "$stale_dir"
  done
}

free_bytes() {
  free_path=$1
  if has_cmd df; then
    df -Pk "$free_path" 2>/dev/null | awk 'NR==2 {print $4*1024}'
  else
    echo 0
  fi
}

file_size() {
  size_file=$1
  if has_cmd stat; then
    stat -c '%s' "$size_file" 2>/dev/null || stat -f '%z' "$size_file" 2>/dev/null || echo 0
  else
    wc -c < "$size_file" 2>/dev/null || echo 0
  fi
}

file_mtime() {
  mtime_file=$1
  if has_cmd stat; then
    stat -c '%Y' "$mtime_file" 2>/dev/null || stat -f '%m' "$mtime_file" 2>/dev/null || echo 0
  else
    echo 0
  fi
}

CONFIG=
while [ $# -gt 0 ]; do
  case "$1" in
    --config) CONFIG=${2-}; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "Unknown argument: $1" 2 ;;
  esac
done

[ -n "$CONFIG" ] && [ -r "$CONFIG" ] || die "Config file is required and must be readable" 2
[ "$(uname -s 2>/dev/null)" = Linux ] || die "Only Linux source hosts are supported" 3
[ "$(id -u 2>/dev/null)" = 0 ] || die "Root permission is required" 4
[ -r /proc/1/stat ] || die "/proc is not readable" 5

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
MIN_FREE=$(config_get MIN_FREE_SPACE_BYTES "$CONFIG" 10737418240)
MAX_INDEX=$(config_get MAX_INDEX_FILES "$CONFIG" 2000000)
mkdir -p "$WORK_DIR/logs" "$OUTPUT_DIR" || die "Cannot create work directories" 6
[ -w "$OUTPUT_DIR" ] || die "Output directory is not writable: $OUTPUT_DIR" 6
cleanup_stale_managed_dirs
AVAILABLE=$(free_bytes "$OUTPUT_DIR")
case "$AVAILABLE" in ''|*[!0-9]*) AVAILABLE=0 ;; esac
case "$MIN_FREE" in ''|*[!0-9]*) die "MIN_FREE_SPACE_BYTES must be an integer" 2 ;; esac
if [ "$AVAILABLE" -gt 0 ] && [ "$AVAILABLE" -lt "$MIN_FREE" ]; then
  die "Free space is below the configured threshold" 7
fi

HOSTNAME_VALUE=$(hostname 2>/dev/null || echo unknown-host)
PRIMARY_IP=$(config_get SOURCE_HOST_IP "$CONFIG" '')
[ -n "$PRIMARY_IP" ] || PRIMARY_IP=$(detect_primary_ip)
[ -n "$PRIMARY_IP" ] ||
  die "Cannot determine a non-loopback source IP; set SOURCE_HOST_IP in the config" 6
HOST_KEY=$(safe_name "$PRIMARY_IP")
[ -n "$HOST_KEY" ] || die "SOURCE_HOST_IP cannot be converted to a safe directory name" 6
RUN_NAME="migration-source-collector-$HOST_KEY"
FINAL_RUN_DIR="$OUTPUT_DIR/$RUN_NAME"
RUN_DIR="$OUTPUT_DIR/.${RUN_NAME}.collecting.$$"
BACKUP_RUN_DIR="$OUTPUT_DIR/.${RUN_NAME}.previous.$$"
[ ! -e "$RUN_DIR" ] || remove_managed_dir "$RUN_DIR"
trap 'if [ -n "${RUN_DIR:-}" ] && [ -d "$RUN_DIR" ]; then remove_managed_dir "$RUN_DIR"; fi' 0 1 2 15
SCAN_RESULTS="$RUN_DIR/details/internal/scan-results"
ARTIFACTS="$RUN_DIR/details/artifacts"
AUDIT="$RUN_DIR/details/internal/audit"

for output_path in \
  "$SCAN_RESULTS" \
  "$ARTIFACTS/applications/primary" \
  "$ARTIFACTS/applications/primary_exploded" \
  "$ARTIFACTS/applications/candidate" \
  "$ARTIFACTS/configs" \
  "$ARTIFACTS/frontend" \
  "$ARTIFACTS/sources" \
  "$ARTIFACTS/components" \
  "$ARTIFACTS/services" \
  "$ARTIFACTS/business-data" \
  "$AUDIT"; do
  mkdir -p "$output_path" || die "Cannot create run directory: $output_path" 8
done

cp "$CONFIG" "$AUDIT/collector-config.env" 2>/dev/null || true
printf 'time\taction\tsource\ttarget\tstatus\tnote\n' > "$AUDIT/audit.tsv"

append_audit() {
  audit_action=$1
  audit_source=$2
  audit_target=$3
  audit_status=$4
  audit_note=$5
  printf '%s\t%s\t%s\t%s\t%s\t%s\n' \
    "$(date '+%Y-%m-%dT%H:%M:%S%z' 2>/dev/null || echo unknown)" \
    "$audit_action" "$audit_source" "$audit_target" "$audit_status" "$audit_note" \
    >> "$AUDIT/audit.tsv"
}

COVERAGE="$SCAN_RESULTS/scan-coverage.tsv"
printf 'probe\tscope\tstatus\tcount\tlimit\treason\terror_ref\n' > "$COVERAGE"
coverage() {
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$1" "$(redact_tsv "$2")" "$3" "$4" "$5" "$(redact_tsv "$6")" "$7" >> "$COVERAGE"
}
# Keep stderr restricted alongside the existing raw facts; reference it, never inline it.
collect_probe() {
  cp_name=$1; cp_scope=$2; cp_output=$3; shift 3
  cp_error="$AUDIT/$cp_name.stderr"
  case "$cp_name" in
    docker-*|podman-*|service-*) component_bounded "$@" > "$cp_output" 2> "$cp_error" ;;
    *) "$@" > "$cp_output" 2> "$cp_error" ;;
  esac
  cp_rc=$?
  cp_count=$(wc -l < "$cp_output")
  cp_status=success
  [ "$cp_rc" -eq 0 ] || cp_status=failed
  case "$cp_rc" in 124|137) cp_status=truncated ;; 125) cp_status=missing ;; esac
  [ ! -s "$cp_error" ] || { [ "$cp_status" != success ] || cp_status=partial; }
  cp_limit=none
  case "$cp_name" in docker-*|podman-*|service-*) cp_limit=5s+1s-kill ;; esac
  coverage "$cp_name" "$cp_scope" "$cp_status" "$cp_count" "$cp_limit" "exit=$cp_rc" "details/internal/audit/$cp_name.stderr"
  return "$cp_rc"
}

CAPABILITIES="$SCAN_RESULTS/capabilities.tsv"
printf 'capability\tstatus\tprovider\tlimitation\n' > "$CAPABILITIES"
probe() {
  probe_name=$1
  shift
  probe_provider=
  for probe_candidate in "$@"; do
    if has_cmd "$probe_candidate"; then
      probe_provider=$probe_candidate
      break
    fi
  done
  if [ -n "$probe_provider" ]; then
    printf '%s\tavailable\t%s\t\n' "$probe_name" "$probe_provider" >> "$CAPABILITIES"
  else
    printf '%s\tunavailable\t\tprovider not found\n' "$probe_name" >> "$CAPABILITIES"
  fi
}
probe process ps
probe port ss netstat lsof
probe service systemctl
probe file_scan find busybox
probe archive tar busybox
probe checksum sha256sum openssl shasum
probe jar_manifest unzip
probe version_timeout timeout
printf 'procfs\tavailable\t/proc\t\n' >> "$CAPABILITIES"

{
  echo "hostname=$HOSTNAME_VALUE"
  echo "kernel=$(uname -r 2>/dev/null || echo unknown)"
  echo "arch=$(uname -m 2>/dev/null || echo unknown)"
  echo "collection_mode=$(config_get COLLECTION_MODE "$CONFIG" local)"
  echo "control_host_architecture=$(config_get CONTROL_HOST_ARCHITECTURE "$CONFIG" "$(uname -m 2>/dev/null || echo unknown)")"
  echo "remote_host_id=$(config_get REMOTE_HOST_ID "$CONFIG" '')"
  echo "role_hint=$(config_get ROLE_HINT "$CONFIG" '')"
  if [ -r /etc/os-release ]; then
    OS_NAME=$(awk -F= '$1=="PRETTY_NAME" {sub(/^PRETTY_NAME=/,""); gsub(/^"|"$/,""); print; exit}' /etc/os-release)
    echo "os=${OS_NAME:-unknown}"
  else
    echo "os=unknown"
  fi
  echo "primary_ip=$PRIMARY_IP"
} > "$SCAN_RESULTS/host.env"
append_audit collect_host /proc "$SCAN_RESULTS" success "host collection completed"

if has_cmd ps; then
  collect_probe processes /proc "$SCAN_RESULTS/processes.txt" ps -eo pid=,ppid=,user=,comm=,args= || true
else
  : > "$SCAN_RESULTS/processes.txt"
  for proc_dir in /proc/[0-9]*; do
    [ -r "$proc_dir/cmdline" ] || continue
    proc_pid=${proc_dir##*/}
    proc_command=$( (tr '\000' ' ' < "$proc_dir/cmdline") 2>/dev/null || true )
    proc_exe=$(readlink "$proc_dir/exe" 2>/dev/null || true)
    printf '%s\t%s\t%s\n' "$proc_pid" "$proc_exe" "$proc_command" >> "$SCAN_RESULTS/processes.txt"
  done
fi

PROC_ERRORS="$AUDIT/procfs.stderr"
: > "$PROC_ERRORS"
printf 'pid\texe\tcwd\tjava_home\tselected_env\n' > "$SCAN_RESULTS/process-details.tsv"
printf 'pid\targ_index\targument\n' > "$SCAN_RESULTS/process-args.tsv"
for proc_dir in /proc/[0-9]*; do
  [ -r "$proc_dir/cmdline" ] || continue
  proc_pid=${proc_dir##*/}
  proc_exe=$(readlink "$proc_dir/exe" 2>> "$PROC_ERRORS" || true)
  proc_cwd=$(readlink "$proc_dir/cwd" 2>> "$PROC_ERRORS" || true)
  java_home=
  selected_env=
  if [ -r "$proc_dir/environ" ]; then
    proc_environment=$( (tr '\000' '\n' < "$proc_dir/environ") 2>> "$PROC_ERRORS" || true )
    java_home=$(printf '%s\n' "$proc_environment" | awk -F= '$1=="JAVA_HOME" {sub(/^[^=]*=/,""); print; exit}')
    selected_env=$(printf '%s\n' "$proc_environment" | awk -F= '$1 ~ /^(JAVA_HOME|NACOS_HOME|ROCKETMQ_HOME|CLASSPATH|CATALINA_HOME|CATALINA_BASE|RESIN_HOME|TONGWEB_HOME|TONGWEB_BASE|JBOSS_HOME|DOMAIN_HOME|ES_PATH_CONF|RABBITMQ_CONFIG_FILE|TNS_ADMIN|ORACLE_HOME|DM_HOME|NGINX_CONF|SPRING_PROFILES_ACTIVE)$/ {print}' | tr '\n' ';')
  fi
  printf '%s\t%s\t%s\t%s\t%s\n' "$proc_pid" "$proc_exe" "$proc_cwd" "$java_home" "$selected_env" >> "$SCAN_RESULTS/process-details.tsv"
  (tr '\000' '\n' < "$proc_dir/cmdline") 2>> "$PROC_ERRORS" | awk -v pid="$proc_pid" '
    {
      gsub(/\t/, " ")
      printf "%s\t%d\t%s\n", pid, NR-1, $0
    }
  ' >> "$SCAN_RESULTS/process-args.tsv"
done
coverage procfs /proc partial "$(awk 'END {print NR-1}' "$SCAN_RESULTS/process-details.tsv")" none 'live snapshot; exiting/inaccessible processes may be incomplete' details/internal/audit/procfs.stderr

if has_cmd ss; then
  collect_probe ports listeners "$SCAN_RESULTS/ports.txt" ss -lntup || true
elif has_cmd netstat; then
  collect_probe ports listeners "$SCAN_RESULTS/ports.txt" netstat -lntup || true
elif has_cmd lsof; then
  collect_probe ports listeners "$SCAN_RESULTS/ports.txt" lsof -nP -i || true
else
  {
    echo '# provider=/proc/net; pid mapping may be unavailable'
    cat /proc/net/tcp /proc/net/tcp6 /proc/net/udp /proc/net/udp6 2> "$AUDIT/ports-procfs.stderr"
  } > "$SCAN_RESULTS/ports.txt"
  coverage ports /proc/net partial "$(wc -l < "$SCAN_RESULTS/ports.txt")" none 'raw socket tables; pid mapping unavailable' details/internal/audit/ports-procfs.stderr
fi

: > "$SCAN_RESULTS/services.txt"
: > "$SCAN_RESULTS/service-files.txt"
printf 'unit\tstate\tenabled\tfragment_path\texec_start\tworking_directory\tenvironment_files\n' > "$SCAN_RESULTS/service-details.tsv"
if has_cmd systemctl; then
  collect_probe service-units systemd "$SCAN_RESULTS/services.txt" systemctl list-units --type=service --all --no-pager --no-legend || true
  collect_probe service-unit-files systemd "$SCAN_RESULTS/service-unit-files.txt" systemctl list-unit-files --type=service --no-pager --no-legend || true
  awk '$1 ~ /\.service$/ && !seen[$1]++ {print $1}' "$SCAN_RESULTS/service-unit-files.txt" "$SCAN_RESULTS/services.txt" > "$SCAN_RESULTS/.service-names"
  while IFS= read -r service_unit; do
    service_tag="service-show-$(safe_name "$service_unit")"
    service_raw="$AUDIT/$service_tag.txt"
    service_ok=1
    collect_probe "$service_tag" "$service_unit" "$service_raw" systemctl show --no-pager \
      --property=Id,LoadState,ActiveState,UnitFileState,FragmentPath,ExecStart,WorkingDirectory,EnvironmentFiles "$service_unit" || service_ok=0
    # One raw-file parse; numbered lines preserve empty values without eval or
    # whitespace field splitting. Existing redactors still handle model fields.
    awk '
      {key=$0; sub(/=.*/, "",key); value=$0; sub(/^[^=]*=/, "",value); fields[key]=value}
      END {
        print "1:" fields["ActiveState"]; print "2:" fields["LoadState"]
        print "3:" fields["UnitFileState"]; print "4:" fields["FragmentPath"]
        print "5:" fields["ExecStart"]; print "6:" fields["WorkingDirectory"]
        print "7:" fields["EnvironmentFiles"]
      }
    ' "$service_raw" > "$SCAN_RESULTS/.service-fields"
    service_state=; service_load=; service_enabled=; service_fragment=
    service_exec=; service_workdir=; service_envfiles=
    while IFS= read -r service_field; do
      case "$service_field" in
        1:*) service_state=${service_field#*:} ;;
        2:*) service_load=${service_field#*:} ;;
        3:*) service_enabled=${service_field#*:} ;;
        4:*) service_fragment=${service_field#*:} ;;
        5:*) service_exec=${service_field#*:} ;;
        6:*) service_workdir=${service_field#*:} ;;
        7:*) service_envfiles=${service_field#*:} ;;
      esac
    done < "$SCAN_RESULTS/.service-fields"
    [ "$service_ok" = 1 ] || service_state=unknown
    [ -n "$service_state" ] || service_state=unknown
    [ -n "$service_enabled" ] || service_enabled=$(awk -v unit="$service_unit" '$1==unit {print $2; exit}' "$SCAN_RESULTS/service-unit-files.txt")
    [ -z "$service_fragment" ] || printf '%s\n' "$service_fragment" >> "$SCAN_RESULTS/service-files.txt"
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
      "$(redact_tsv "$service_unit")" "$service_state/${service_load:-unknown}" "${service_enabled:-unknown}" \
      "$(redact_tsv "$service_fragment")" "$(component_redact "$service_exec")" \
      "$(redact_tsv "$service_workdir")" "$(redact_tsv "$service_envfiles")" >> "$SCAN_RESULTS/service-details.tsv"
  done < "$SCAN_RESULTS/.service-names"
  rm -f "$SCAN_RESULTS/.service-names" "$SCAN_RESULTS/.service-fields"
else
  coverage service-details systemd missing 0 none 'systemctl unavailable' ''
fi
for service_root in /etc/systemd/system /usr/lib/systemd/system /lib/systemd/system /etc/init.d; do
  [ -d "$service_root" ] || continue
  if has_cmd find; then
    service_tag="service-files-$(safe_name "$service_root")"
    collect_probe "$service_tag" "$service_root" "$AUDIT/$service_tag.txt" find "$service_root" -maxdepth 3 \( -type f -o -type l \) -print || true
    cat "$AUDIT/$service_tag.txt" >> "$SCAN_RESULTS/service-files.txt"
  else
    coverage service-files "$service_root" missing 0 3 'find unavailable' ''
  fi
done

printf 'provider\tname\tversion\tarch\tstatus\n' > "$SCAN_RESULTS/installed-packages.tsv"
package_provider_found=false
for package_provider in rpm dpkg-query apk; do
  has_cmd "$package_provider" || continue
  package_provider_found=true
  package_raw="$AUDIT/packages-$package_provider.txt"
  case "$package_provider" in
    rpm) collect_probe packages-rpm installed "$package_raw" rpm -qa --qf '%{NAME}\t%{VERSION}-%{RELEASE}\t%{ARCH}\tinstalled\n' || true ;;
    dpkg-query) collect_probe packages-dpkg-query installed "$package_raw" dpkg-query -W '-f=${binary:Package}\t${Version}\t${Architecture}\t${Status}\n' || true ;;
    apk) collect_probe packages-apk installed "$package_raw" apk info -v || true ;;
  esac
  if [ "$package_provider" = apk ]; then
    awk '{name=$0; sub(/-[0-9][^-]*(-r[0-9]+)?$/, "", name); version=substr($0,length(name)+2); printf "apk\t%s\t%s\tunknown\tinstalled\n",name,version}' "$package_raw" >> "$SCAN_RESULTS/installed-packages.tsv"
  else
    awk -v provider="$package_provider" '{print provider "\t" $0}' "$package_raw" >> "$SCAN_RESULTS/installed-packages.tsv"
  fi
done
[ "$package_provider_found" = true ] || coverage installed-packages installed missing 0 none 'rpm/dpkg-query/apk unavailable' ''

printf 'runtime\tid\tname\timage\tstate\tcommand\tmounts\tports\n' > "$SCAN_RESULTS/containers.tsv"
for container_runtime in docker podman; do
  if ! has_cmd "$container_runtime"; then
    coverage containers "$container_runtime" missing 0 none 'runtime CLI unavailable' ''
    continue
  fi
  # ps -a includes stopped containers. Never collect Config.Env or full inspect JSON.
  container_ids="$AUDIT/$container_runtime-ids.txt"
  collect_probe "$container_runtime-list" all-containers "$container_ids" "$container_runtime" ps -aq --no-trunc || true
  while IFS= read -r container_id; do
    case "$container_id" in ''|*[!a-fA-F0-9]*) continue ;; esac
    container_tag="$container_runtime-inspect-$container_id"
    container_raw="$AUDIT/$container_tag.txt"
    # JSON string encoding prevents names/images from introducing TSV delimiters.
    container_format='{{json .Id}}{{printf "\t"}}{{json .Name}}{{printf "\t"}}{{json .Config.Image}}{{printf "\t"}}{{json .State.Status}}{{printf "\t"}}{{json .Config.Entrypoint}} {{json .Config.Cmd}}{{printf "\t"}}{{json .Mounts}}{{printf "\t"}}{{json .NetworkSettings.Ports}}'
    case "$container_runtime" in
      podman) container_format='{{json .Id}}{{printf "\t"}}{{json .Name}}{{printf "\t"}}{{json .ImageName}}{{printf "\t"}}{{json .State.Status}}{{printf "\t"}}{{json .Config.Entrypoint}} {{json .Config.Cmd}}{{printf "\t"}}{{json .Mounts}}{{printf "\t"}}{{json .NetworkSettings.Ports}}' ;;
    esac
    if collect_probe "$container_tag" "$container_runtime/$container_id" "$container_raw" "$container_runtime" inspect --format "$container_format" "$container_id"; then
      # Scalars and composite fields use JSON encoding; require exactly one fixed-width row.
      awk -F '\t' -v runtime="$container_runtime" '
        function safe(s, lower) {
          gsub(/[\r\n]/," ",s); lower=tolower(s)
          if (lower ~ /password|passwd|pwd|secret|token|credential|authorization|api[_-]?key|access[_-]?key|private[_-]?key/ || s ~ /[[:alnum:]+.-]+:\/\/[^ \/]+@/) return "[REDACTED]"
          return s
        }
        NF==7 {printf "%s",runtime; for(i=1;i<=7;i++) printf "\t%s",(i==5 ? "[REDACTED: restricted command evidence]" : safe($i)); print ""; next}
        {exit 2}
      ' "$container_raw" > "$SCAN_RESULTS/.container-row"
      container_parse_rc=$?
      if [ "$container_parse_rc" -eq 0 ] && [ "$(wc -l < "$SCAN_RESULTS/.container-row")" -eq 1 ]; then
        cat "$SCAN_RESULTS/.container-row" >> "$SCAN_RESULTS/containers.tsv"
      else
        coverage container-format "$container_runtime/$container_id" failed 0 7 'selected inspect fields malformed or multiple rows' "details/internal/audit/$container_tag.txt"
        printf '%s\t%s\tunknown\tunknown\tunknown\tunknown\tunknown\tunknown\n' "$container_runtime" "$container_id" >> "$SCAN_RESULTS/containers.tsv"
      fi
      rm -f "$SCAN_RESULTS/.container-row"
    else
      printf '%s\t%s\tunknown\tunknown\tunknown\tunknown\tunknown\tunknown\n' "$container_runtime" "$container_id" >> "$SCAN_RESULTS/containers.tsv"
    fi
  done < "$container_ids"
  coverage containers "$container_runtime" partial "$(wc -l < "$container_ids")" none 'CLI context only; rootless users and remote contexts not enumerated' ''
done
append_audit collect_runtime /proc "$SCAN_RESULTS" partial "see scan-coverage.tsv for individual probe outcomes"

FILE_INDEX="$SCAN_RESULTS/file-index.tsv"
printf 'path\tsize\tmtime\thint\n' > "$FILE_INDEX"

# Cache providers once. GNU find supplies both metadata fields in the traversal;
# other finds use one stat per candidate (GNU/BSD), not two capability probes/stats.
if has_cmd find; then
  SCAN_FIND=find
elif has_cmd busybox; then
  SCAN_FIND='busybox find'
else
  SCAN_FIND=
fi
SCAN_METADATA=legacy
if [ -n "$SCAN_FIND" ] &&
   $SCAN_FIND "$FILE_INDEX" -maxdepth 0 -printf '%s\t%Ts\t%p\n' 2>/dev/null |
     awk -F '\t' 'NF==3 && $1 ~ /^[0-9]+$/ && $2 ~ /^-?[0-9]+$/ {ok=1} END {exit !ok}'; then
  SCAN_METADATA=printf
elif has_cmd stat; then
  if stat -c '%s %Y' "$FILE_INDEX" >/dev/null 2>&1; then
    SCAN_METADATA=gnu-stat
  elif stat -f '%z %m' "$FILE_INDEX" >/dev/null 2>&1; then
    SCAN_METADATA=bsd-stat
  fi
fi
SCAN_TIMEOUT=false
has_cmd timeout && SCAN_TIMEOUT=true
# Executed only for a selected root, never as a new helper file. timeout wraps
# find AND fallback metadata processing; the controller drains its bounded pipe.
SCAN_PRODUCER='
  result=$1; error=$2; mode=$3; root=$4; depth=$5; work=$6; shift 6
  if [ "$mode" = printf ]; then
    set -- "$@" "$root" -maxdepth "$depth"
    action="%s\t%Ts\t%p\n"
  else
    set -- "$@" "$root" -maxdepth "$depth"
    action=
  fi
  set -- "$@" \
      \( -path /proc -o -path /sys -o -path /dev -o -path /run -o -path "$work" \
         -o -path /var/lib/docker -o -path /var/lib/containerd -o -path /var/lib/containers -o -path /var/run/docker \
         -o -name .git -o -name node_modules -o \
         -name "kunpeng-migration" -o -name "devkit-component-package" -o \
         -path "*/.m2/repository" -o -path "*/.gradle/caches" \) -prune -o \
      -type f \( -iname "*.jar" -o -iname "*.war" -o -iname "*.ear" -o \
        -iname "*.properties" -o -iname "*.yml" -o -iname "*.yaml" -o -iname "*.xml" -o \
        -iname "*.conf" -o -iname "*.cnf" -o -iname "*.ora" -o -iname "*.ini" -o \
        -iname "*.json" -o -iname "*.service" -o -iname "*.sh" -o -iname "*.bash" -o \
        -iname "*.sql" -o -iname "pom.xml" -o -iname "*.gradle" -o -iname "Dockerfile*" -o \
        -iname "Containerfile*" -o -iname "Procfile" -o -iname "*.env" -o \
        -iname "startup*" -o -iname "start.*" -o -iname "run.sh" -o -iname "jvm.options" -o \
        -iname "*.so" -o -iname "*.so.*" \)
  if [ -n "$action" ]; then set -- "$@" -printf "$action"; else set -- "$@" -print; fi
  (
    "$@"
    printf "%s\n" "$?" > "$result.find"
  ) 2> "$error" | {
    if [ "$mode" = printf ]; then
      cat
    else
      while IFS= read -r path; do
        case "$mode" in
          gnu-stat) metadata=$(stat -c "%s %Y" "$path" 2>> "$error") || continue ;;
          bsd-stat) metadata=$(stat -f "%z %m" "$path" 2>> "$error") || continue ;;
          *) size=$(wc -c < "$path" 2>> "$error") || continue; metadata="$size 0" ;;
        esac
        set -- $metadata
        printf "%s\t%s\t%s\n" "${1:-0}" "${2:-0}" "$path"
      done
    fi
  }
'
# The controller below holds the only seen set; no growing index is reread.
# Child roots retain their own depth/time coverage, even after a parent scan.

case "$MAX_INDEX" in ''|*[!0-9]*) die 'MAX_INDEX_FILES must be an integer' 2 ;; esac
SCAN_DEPTH=$(config_get MAX_SCAN_DEPTH "$CONFIG" 12)
SCAN_SECONDS=$(config_get MAX_SCAN_SECONDS "$CONFIG" 120)
case "$SCAN_DEPTH" in ''|*[!0-9]*|0) die 'MAX_SCAN_DEPTH must be positive' 2 ;; esac
case "$SCAN_SECONDS" in ''|*[!0-9]*|0) die 'MAX_SCAN_SECONDS must be positive' 2 ;; esac
SCAN_ROOTS=$(config_get SCAN_ROOTS "$CONFIG" /)
SOURCE_ROOTS=$(config_get SOURCE_ROOTS "$CONFIG" '')
EXTRA_ROOTS=$(config_get EXTRA_PACK_PATHS "$CONFIG" '')
# Configuration roots are retained even when application hot zones consume the budget.
# Facts only: do not recursively stat binaries or inspect executable contents.
# Default application roots are also expanded: every existing first-level
# subdirectory (e.g. /opt/<product>, /home/<user>, /usr/local/<product>) becomes
# an independent scan root, so deployments under them are covered even if the
# parent root hits global budget, max-depth or pruning exclusions. Each child
# root keeps its own coverage record and beats the parent's truncation.
DEFAULT_APP_ROOTS='/app /apps /opt /usr/local /srv /var/opt /data /home'
ROOT_LIST="$SCAN_RESULTS/.scan-roots"
{
  printf '%s\n' /etc /etc/systemd/system /usr/lib/systemd/system
  awk -F '\t' 'NR>1 && $3 ~ /^\// && $3!="/" {print $3}' "$SCAN_RESULTS/process-details.tsv"
  awk -F '\t' 'NR>1 && $6 ~ /^\// && $6!="/" {print $6}' "$SCAN_RESULTS/service-details.tsv"
  printf '%s\n' "$SOURCE_ROOTS,$EXTRA_ROOTS" | tr ',' '\n'
  printf '%s\n' $DEFAULT_APP_ROOTS
  for app_root in $DEFAULT_APP_ROOTS; do
    [ -d "$app_root" ] || continue
    for child in "$app_root"/*/; do
      [ -d "$child" ] || continue
      child=${child%/}
      case "$child" in
        /proc/*|/sys/*|/dev/*|/run/*|*/.git|*/node_modules|*/.m2|*/.gradle) continue ;;
      esac
      printf '%s\n' "$child"
    done
  done
  printf '%s\n' "$SCAN_ROOTS" | tr ',' '\n'
} | awk 'NF && !seen[$0]++' > "$ROOT_LIST"
# Pass shell text via the environment (awk -v would interpret backslash escapes).
export SCAN_PRODUCER SCAN_FIND SCAN_METADATA SCAN_TIMEOUT SCAN_SECONDS SCAN_DEPTH WORK_DIR FILE_INDEX AUDIT SCAN_RESULTS
INDEX_OUTCOMES="$SCAN_RESULTS/.index-outcomes"
awk -v max="$MAX_INDEX" '
  BEGIN {index_file=ENVIRON["FILE_INDEX"]; audit=ENVIRON["AUDIT"]; results=ENVIRON["SCAN_RESULTS"]}
  function quote(s, t,i,c) {
    t="\047"
    for(i=1;i<=length(s);i++) {c=substr(s,i,1); t=t (c=="\047" ? "\047\\\047\047" : c)}
    return t "\047"
  }
  function clock( value, cmd) {
    cmd="date +%s"; if((cmd | getline value)<=0) value=0; close(cmd); return value+0
  }
  function outcome(status, count, limit, reason, ref) {
    printf "%d\t%s\t%d\t%d\t%s\t%s\n",NR,status,count,limit,reason,ref
  }
  # Match the producer pruning rules even when a selected root starts inside
  # an excluded ancestor: find cannot prune an ancestor it never visits.
  function excluded_root(path, work) {
    if(path ~ /(^|\/)(kunpeng-migration|devkit-component-package)(\/|$)/)
      return "collector/component package directory"
    if(path ~ /^\/(proc|sys|dev|run)(\/|$)/) return "pseudo-filesystem/runtime directory"
    if(path ~ /^\/(var\/lib\/(docker|containerd|containers)|var\/run\/docker)(\/|$)/)
      return "deployments inside container runtime storage are not collected"
    if(path ~ /(^|\/)([.]git|node_modules)(\/|$)/ ||
       path ~ /(^|\/)([.]m2\/repository|[.]gradle\/caches)(\/|$)/) return "cache directory"
    work=ENVIRON["WORK_DIR"]
    if(path==work || index(path,work "/")==1) return "collector work directory"
    return ""
  }
  {
    root=$0; limit=max-total; error=audit "/file-scan-" NR ".stderr"
    result=results "/.file-scan-" NR ".status"
    exclusion=excluded_root(root)
    if(exclusion!="") {outcome("excluded",0,limit,"intentionally excluded: " exclusion "; root or ancestor matches pruning policy; root not scanned; not a scan failure",""); next}
    if(system("test -e " quote(root))!=0) {outcome("missing",0,limit,"path not found",""); next}
    if(limit<=0) {outcome("truncated",0,max,"global index budget exhausted; root not scanned",""); next}
    if(ENVIRON["SCAN_FIND"]=="") {outcome("missing",0,limit,"find provider unavailable",""); next}
    reason="bounded candidate traversal, NOT complete scope; max-depth=" ENVIRON["SCAN_DEPTH"] " may omit deeper deployments; caches/pseudo-filesystems/workdir pruned; kunpeng-migration and devkit-component-package directories intentionally excluded (not scan failures); container runtime storage (docker/containerd/containers) intentionally excluded by policy, deployments inside containers are not collected; no broad binary scan; line/TSV paths containing tabs/newlines unsupported; metadata=" ENVIRON["SCAN_METADATA"]
    if(root=="/") reason=reason "; root fallback only, not a full-host inventory"
    command="sh -c " quote(ENVIRON["SCAN_PRODUCER"]) " index-producer " quote(result) " " quote(error) " " quote(ENVIRON["SCAN_METADATA"]) " " quote(root) " " quote(ENVIRON["SCAN_DEPTH"]) " " quote(ENVIRON["WORK_DIR"]) " " ENVIRON["SCAN_FIND"]
    if(ENVIRON["SCAN_TIMEOUT"]=="true") {
      command="timeout -k 1 " ENVIRON["SCAN_SECONDS"] " " command
      reason=reason "; producer+metadata timeout=" ENVIRON["SCAN_SECONDS"] "s; index deadline checked every 256 records; bounded pipe drain/flush may follow"
    } else reason=reason "; timeout unavailable, producer/processing duration unknown"
    # A wrapper always reports timeout status, even if the inner shell is killed.
    command="( " command "; rc=$?; printf \"%s\\n\" \"$rc\" > " quote(result) " )"
    count=0; capped=0; malformed=0; rows=0; expired=0
    deadline=0
    if(ENVIRON["SCAN_TIMEOUT"]=="true") deadline=clock()+ENVIRON["SCAN_SECONDS"]
    while((read_rc=(command | getline row))>0) {
      # Check processing as well as traversal, amortizing the portable clock
      # over 256 records. After expiry only drain the finite pipe; accept no more.
      if(ENVIRON["SCAN_TIMEOUT"]=="true" && rows++%256==0 && clock()>=deadline) expired=1
      if(expired) continue
      n=split(row,f,"\t")
      if(n!=3 || f[3] !~ /^\// || f[1] !~ /^[0-9]+$/ || f[2] !~ /^-?[0-9]+$/) {malformed++; continue}
      if(f[3] in seen) continue
      if(count>=limit) {capped=1; continue}
      seen[f[3]]=1; count++; total++
      hint=f[3]; sub(/^.*\./,"",hint)
      printf "%s\t%s\t%s\t%s\n",f[3],f[1],f[2],hint >> index_file
    }
    close(command); close(index_file)
    rc="unknown"; find_rc="unknown"
    if((getline rc < result)<=0) rc="unknown"
    close(result)
    if((getline find_rc < (result ".find"))<=0) find_rc="unknown"
    close(result ".find")
    if(malformed) {
      print "Malformed candidates omitted: unsupported line/TSV paths or metadata; count=" malformed >> error
      close(error)
    }
    status="partial"
    if(capped || expired || rc==124 || rc==137) status="truncated"
    else if(read_rc<0 || rc!=0 || find_rc!=0) status="failed"
    outcome(status,count,limit,reason "; index-time-expired=" expired "; exit=" rc "; find-exit=" find_rc,"details/internal/audit/file-scan-" NR ".stderr")
  }
' "$ROOT_LIST" > "$INDEX_OUTCOMES" || die 'Index controller failed' 8
# Keep the existing coverage/audit writers and root redaction contract.
exec 3< "$ROOT_LIST"
while IFS="$(printf '\t')" read -r scan_sequence scan_status scan_count scan_limit scan_reason scan_ref; do
  IFS= read -r scan_root <&3 || die 'Index/root outcomes out of sync' 8
  coverage file-index "$scan_root" "$scan_status" "$scan_count" "$scan_limit" "$scan_reason" "$scan_ref"
  case "$scan_ref" in
    '') ;;
    *) append_audit index "$scan_root" "$FILE_INDEX" "$scan_status" "$scan_reason; count=$scan_count" ;;
  esac
  rm -f "$SCAN_RESULTS/.file-scan-$scan_sequence.status" "$SCAN_RESULTS/.file-scan-$scan_sequence.status.find"
done < "$INDEX_OUTCOMES"
exec 3<&-
unset SCAN_PRODUCER
rm -f "$ROOT_LIST" "$INDEX_OUTCOMES"
# Deployment structures are clues, not proof that a business application is active.
printf 'path\tkind\tevidence\n' > "$SCAN_RESULTS/deployment-clues.tsv"
awk -F '\t' 'NR>1 {
  p=tolower($1); kind=""
  if(p ~ /\.(jar|war|ear)$/) kind="archive"
  else if(p ~ /\/(dockerfile[^\/]*|containerfile[^\/]*|procfile)$/ || p ~ /compose.*\.ya?ml$/) kind="deployment-definition"
  else if(p ~ /\.(sh|bash)$/ || p ~ /\/(startup[^\/]*|start\.[^\/]*)$/) kind="startup-script"
  else if(p ~ /\/(web-inf|meta-inf)\// || p ~ /\/(deployments|webapps|autodeploy)\//) kind="deployment-structure"
  if(kind!="") printf "%s\t%s\tfile-index\n",$1,kind
}' "$FILE_INDEX" >> "$SCAN_RESULTS/deployment-clues.tsv"

if [ -r "$SCRIPT_DIR/collect-versions.sh" ]; then
  if collect_probe collect-versions runtime-and-installed "$AUDIT/collect-versions.txt" sh "$SCRIPT_DIR/collect-versions.sh" --run-dir "$RUN_DIR"; then
    append_audit collect_versions /proc "$SCAN_RESULTS/component-versions.tsv" success 'read-only version enrichment completed; UNKNOWN retained'
  else
    append_audit collect_versions /proc "$SCAN_RESULTS/component-versions.tsv" failed 'partial results retained'
  fi
else
  coverage versions runtime-and-installed missing 0 none 'version helper unavailable' ''
fi
if [ ! -f "$SCAN_RESULTS/component-versions.tsv" ]; then
  printf 'pid\tcomponent\tproduct\tversion\tversion_status\tsource_path\tdetection_method\traw_output\n' > "$SCAN_RESULTS/component-versions.tsv"
fi

if [ -r "$SCRIPT_DIR/collect-artifacts.sh" ]; then
  if collect_probe collect-artifacts indexed-evidence "$AUDIT/collect-artifacts.txt" sh "$SCRIPT_DIR/collect-artifacts.sh" --config "$CONFIG" --run-dir "$RUN_DIR"; then
    append_audit auto_collect "$SCAN_RESULTS" "$ARTIFACTS" success "application packages and component configs collected"
  else
    append_audit auto_collect "$SCAN_RESULTS" "$ARTIFACTS" failed "automatic artifact collection failed"
  fi
else
  coverage artifacts indexed-evidence missing 0 none 'artifact helper unavailable' ''
  append_audit auto_collect "$SCRIPT_DIR/collect-artifacts.sh" "$ARTIFACTS" failed "helper script missing"
fi

PROCESS_LINES=$(wc -l < "$SCAN_RESULTS/processes.txt" 2>/dev/null || echo 0)
PORT_LINES=$(wc -l < "$SCAN_RESULTS/ports.txt" 2>/dev/null || echo 0)
INDEX_LINES=$(wc -l < "$FILE_INDEX" 2>/dev/null || echo 1)
FILE_CANDIDATES=$((INDEX_LINES > 0 ? INDEX_LINES - 1 : 0))
PRIMARY_PACKAGES=$(awk -F= '$1=="primary_application_packages" {print $2}' "$SCAN_RESULTS/artifact-summary.env" 2>/dev/null || true)
CANDIDATE_PACKAGES=$(awk -F= '$1=="candidate_application_packages" {print $2}' "$SCAN_RESULTS/artifact-summary.env" 2>/dev/null || true)
CONFIG_FILES=$(awk -F= '$1=="middleware_config_files" {print $2}' "$SCAN_RESULTS/artifact-summary.env" 2>/dev/null || true)
FRONTEND_DIRS=$(awk -F= '$1=="frontend_resource_dirs" {print $2}' "$SCAN_RESULTS/artifact-summary.env" 2>/dev/null || true)
{
  echo '# Source scan summary'
  echo "host: $(redact_tsv "$HOSTNAME_VALUE")"
  echo "process_lines: $PROCESS_LINES"
  echo "port_lines: $PORT_LINES"
  echo "file_candidates: $FILE_CANDIDATES"
  echo "primary_application_packages: ${PRIMARY_PACKAGES:-unknown}"
  echo "candidate_application_packages: ${CANDIDATE_PACKAGES:-unknown}"
  echo "middleware_config_files: ${CONFIG_FILES:-unknown}"
  echo "frontend_resource_dirs: ${FRONTEND_DIRS:-unknown}"
  echo
  echo '## Fact navigation (counts, not an application inventory)'
  for fact_name in service-details.tsv installed-packages.tsv containers.tsv deployment-clues.tsv component-versions.tsv collected-artifacts.tsv; do
    if [ -r "$SCAN_RESULTS/$fact_name" ]; then
      fact_count=$(awk 'END {print (NR>0 ? NR-1 : 0)}' "$SCAN_RESULTS/$fact_name")
      printf '%s: %s records\n' "$fact_name" "$fact_count"
    else
      printf '%s: missing\n' "$fact_name"
    fi
  done
  awk -F '\t' 'NR>1 {count[$5]++} END {printf "versions: detected=%d unknown=%d\n",count["DETECTED"],count["UNKNOWN"]}' "$SCAN_RESULTS/component-versions.tsv"
  awk -F '\t' 'NR>1 {count[$10]++} END {printf "artifacts: collected=%d missing=%d skipped=%d failed=%d\n",count["collected"],count["missing"],count["skipped"],count["failed"]}' "$SCAN_RESULTS/collected-artifacts.tsv" 2>/dev/null || true
  echo
  echo '## Coverage and limitations'
  awk -F '\t' 'NR>1 {count[$3]++} END {for(status in count) printf "coverage.%s=%d\n",status,count[status]}' "$COVERAGE"
  echo 'scan-coverage.tsv: per-probe scope, status, count, limit, reason and restricted stderr reference'
  echo 'unknown: unresolved versions and unavailable effective properties are not absence evidence'
  echo 'missing: providers, inaccessible paths and unresolved artifacts are explicitly recorded'
  echo 'truncated: count/time budgets; partial: depth/pruned traversal or incomplete runtime context'
  echo 'excluded: intentionally omitted file-index roots/ancestors, not scan failures; component package directories pruned at every level'
  echo 'container runtime storage (docker/containerd/containers) intentionally excluded by policy; deployments inside containers are not collected'
  echo 'File-index coverage is bounded and intentionally excludes paths; it is not complete full-host coverage. Process and installed-package facts are retained.'
  echo 'Unmatched processes remain in processes.txt/process-details.tsv/process-args.tsv; they are not classified as business applications.'
  echo 'Raw process/config/audit files are restricted delivery evidence, not a model-facing view.'
  echo 'model-*.tsv: reviewed path/classpath/property clues retained; unreviewed arguments hidden. Agent must sanitize any additional restricted raw evidence before model use.'
} > "$SCAN_RESULTS/summary.txt"
# The legacy evidence is retained with existing permissions; only these copies are for models.
for model_fact in process-details.tsv process-args.tsv file-index.tsv deployment-clues.tsv installed-packages.tsv collected-artifacts.tsv; do
  [ -r "$SCAN_RESULTS/$model_fact" ] || continue
  awk -F '\t' 'BEGIN {OFS="\t"}
    NR==1 {print; next}
    {for(i=1;i<=NF;i++) {
      original=$i
      lower=tolower($i)
      if(lower ~ /password|passwd|pwd|secret|token|credential|authorization|api[_-]?key|access[_-]?key|private[_-]?key/ || $i ~ /[[:alnum:]+.-]+:\/\/[^ \/]+@/) $i="[REDACTED]"
      if(FILENAME ~ /process-args/ && i==3) {
        argument_sensitive=($i=="[REDACTED]")
        # Only preserve syntax-reviewed path/property/entry-point clues.
        path=original; sub(/^-D[^=]+=/,"",path); sub(/^--[^=]+=/,"",path)
        if(original ~ /^(java|-jar|-cp|-classpath|--class-path)$/ ||
           path ~ /^\/[A-Za-z0-9_.\/*:-]+$/ ||
           path ~ /^[A-Za-z0-9_.\/*:-]+\.(jar|war|ear)$/ ||
           (previous_classpath && $1==previous_pid && path ~ /^[A-Za-z0-9_.\/*:-]+$/) ||
           original ~ /^-D(catalina\.(home|base)|jboss.home.dir|nacos.home|rocketmq.home.dir)=/ ||
           original ~ /^(com\.alibaba\.nacos\.|org\.apache\.(rocketmq|catalina)\.)/) {
          $i=original
        } else $i="[REDACTED: unreviewed argument]"
        if(argument_sensitive || (previous_sensitive && $1==previous_pid)) $i="[REDACTED]"
        previous_classpath=(original ~ /^(-cp|-classpath|--class-path)$/)
        previous_sensitive=(tolower(original) ~ /password|passwd|pwd|secret|token|credential|authorization|api[_-]?key/)
        previous_pid=$1
      }
    }; print}
  ' "$SCAN_RESULTS/$model_fact" > "$SCAN_RESULTS/model-$model_fact"
done
append_audit summarize "$SCAN_RESULTS" "$SCAN_RESULTS/summary.txt" success "count navigation and sanitized views generated"

[ ! -e "$BACKUP_RUN_DIR" ] || remove_managed_dir "$BACKUP_RUN_DIR"
if [ -e "$FINAL_RUN_DIR" ]; then
  mv "$FINAL_RUN_DIR" "$BACKUP_RUN_DIR" ||
    die "Cannot prepare existing host result for replacement" 8
fi
if mv "$RUN_DIR" "$FINAL_RUN_DIR"; then
  RUN_DIR=
  [ ! -e "$BACKUP_RUN_DIR" ] || remove_managed_dir "$BACKUP_RUN_DIR"
  rm -f "$OUTPUT_DIR/$RUN_NAME.tar.gz"
else
  [ ! -e "$BACKUP_RUN_DIR" ] || mv "$BACKUP_RUN_DIR" "$FINAL_RUN_DIR" 2>/dev/null || true
  die "Cannot publish the new host result" 8
fi
trap - 0 1 2 15
printf '%s\n' "$FINAL_RUN_DIR"
