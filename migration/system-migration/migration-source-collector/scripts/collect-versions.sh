#!/bin/sh
set -u
umask 077

usage() {
  echo 'Usage: sh scripts/collect-versions.sh --run-dir <dir>'
}
die() {
  printf 'ERROR: %s\n' "$1" >&2
  exit 2
}
has_cmd() {
  command -v "$1" >/dev/null 2>&1
}
clean_tsv() {
  printf '%s' "$1" | awk 'BEGIN {RS="\034"} {
    gsub(/[\t\r\n]/," ")
    if(tolower($0) ~ /password|passwd|pwd|secret|token|credential|authorization|api[_-]?key|access[_-]?key|private[_-]?key/ || $0 ~ /[[:alnum:]+.-]+:\/\/[^ \/]+@/) printf "[REDACTED]"
    else printf "%s",$0
  }'
}
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
[ -r "$SCRIPT_DIR/component-rules.sh" ] || die 'Trusted component rules are missing'
. "$SCRIPT_DIR/component-rules.sh"
component_for_line() {
  component_match process "$1"
}
env_value() {
  printf '%s' "$1" | tr ';' '\n' | awk -F= -v key="$2" '$1==key {sub(/^[^=]*=/,""); print; exit}'
}
home_for_component() {
  case "$1" in
    tomcat) home_key=CATALINA_HOME ;;
    tongweb) home_key=TONGWEB_HOME ;;
    jboss-wildfly) home_key=JBOSS_HOME ;;
    weblogic) home_key=DOMAIN_HOME ;;
    resin) home_key=RESIN_HOME ;;
    oracle) home_key=ORACLE_HOME ;;
    dm) home_key=DM_HOME ;;
    java-runtime) home_key=JAVA_HOME ;;
    nacos) home_key=NACOS_HOME ;;
    rocketmq) home_key=ROCKETMQ_HOME ;;
    *) home_key= ;;
  esac
  home_value=
  [ -z "$home_key" ] || home_value=$(env_value "$3" "$home_key")
  if [ -z "$home_value" ]; then
    case "$1" in
      tomcat) home_value=$arg_tomcat_home ;;
      jboss-wildfly) home_value=$arg_jboss_home ;;
      elasticsearch) home_value=$arg_elastic_home ;;
      weblogic) home_value=$arg_domain_home ;;
      nacos) home_value=$arg_nacos_home ;;
      rocketmq) home_value=$arg_rocketmq_home ;;
    esac
  fi
  printf '%s' "$home_value"
}
component_directory_aliases() {
  case "$1" in
    nginx) printf 'nginx' ;;
    redis) printf 'redis' ;;
    rabbitmq) printf 'rabbitmq|rabbit' ;;
    elasticsearch) printf 'elasticsearch' ;;
    tomcat) printf 'tomcat|catalina|apache-tomcat' ;;
    jboss-wildfly) printf 'jboss|wildfly' ;;
    weblogic) printf 'weblogic' ;;
    resin) printf 'resin' ;;
    tongweb) printf 'tongweb' ;;
    nacos) printf 'nacos' ;;
    rocketmq) printf 'rocketmq|mqbroker|mqnamesrv' ;;
    mysql) printf 'mysql' ;;
    mariadb) printf 'mariadb' ;;
    oracle) printf 'oracle' ;;
    dm) printf 'dm|dameng' ;;
    java-runtime) printf 'jdk|jre|openjdk|java' ;;
    docker) printf 'docker' ;;
    podman) printf 'podman' ;;
    containerd) printf 'containerd' ;;
    *) printf '' ;;
  esac
}
version_from_basename() {
  vb_name=$1
  vb_aliases=$2
  case "$vb_name" in *[A-Za-z]*) ;; *) return 1 ;; esac
  vb_version=$(printf '%s\n' "$vb_name" | grep -Eo '[0-9]+(\.[0-9]+)+(_[0-9A-Za-z]+)*' | awk 'NR == 1 {print; exit}')
  if [ -z "$vb_version" ] && [ -n "$vb_aliases" ]; then
    vb_lower=$(printf '%s' "$vb_name" | tr 'A-Z' 'a-z')
    vb_match=$(printf '%s\n' "$vb_lower" | grep -Eo "(^|[^a-z0-9])($vb_aliases)([._-][a-z][a-z-]*)*[._-]?v?[0-9][0-9]?[0-9]?([^0-9]|$)" | awk 'NR == 1 {print; exit}')
    if [ -n "$vb_match" ]; then
      vb_version=$(printf '%s\n' "$vb_match" | grep -Eo '[0-9]+' | awk 'NR == 1 {print; exit}')
    fi
  fi
  [ -n "$vb_version" ] || return 1
  printf '%s\n' "$vb_version"
}
version_from_directory() {
  vd_path=$1
  vd_aliases=${2:-}
  [ -n "$vd_path" ] || return 1
  case "$vd_path" in /*) ;; *) return 1 ;; esac
  if [ -d "$vd_path" ]; then
    vd_directory=$vd_path
  else
    vd_directory=$(dirname "$vd_path")
  fi
  case "$(basename "$vd_directory")" in
    bin|sbin|libexec) vd_directory=$(dirname "$vd_directory") ;;
  esac
  vd_depth=0
  while [ -n "$vd_directory" ] && [ "$vd_directory" != "/" ] && [ "$vd_depth" -lt 2 ]; do
    vd_parent=$(dirname "$vd_directory")
    # A bare user home directory is not a product installation directory.
    case "$vd_parent" in
      /home|/root) return 1 ;;
    esac
    if vd_version=$(version_from_basename "$(basename "$vd_directory")" "$vd_aliases"); then
      printf '%s\n%s\n' "$vd_version" "$vd_directory"
      return 0
    fi
    case "$vd_parent" in
      /|/opt|/usr|/usr/local|/home|/root|/srv|/app|/apps|/data|/var|/var/opt|/etc) return 1 ;;
    esac
    vd_directory=$vd_parent
    vd_depth=$((vd_depth + 1))
  done
  return 1
}
emit_result() {
  result_status=UNKNOWN
  [ -z "$VERSION" ] || result_status=DETECTED
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
    "$(clean_tsv "$1")" "$(clean_tsv "$2")" "$(component_product "$2")" \
    "$(clean_tsv "$VERSION")" "$result_status" "$(clean_tsv "$SOURCE")" \
    "$(clean_tsv "$METHOD")" "$(clean_tsv "$RAW")" >> "$VERSION_RESULTS"
}
probe_metadata() {
  metadata_home=$1
  [ -d "$metadata_home" ] || return 1
  for metadata_file in "$metadata_home/release" "$metadata_home/VERSION" \
    "$metadata_home/version.txt" "$metadata_home/conf/version.properties" \
    "$metadata_home/lib/product-info.properties" "$metadata_home/RELEASE-NOTES"; do
    [ -r "$metadata_file" ] || continue
    RAW=$(awk 'NR<=100 && /JAVA_VERSION|[Vv]ersion|[Rr]elease|server.info/ {print; count++; if(count==8) exit} NR==100 {exit}' "$metadata_file" 2>> "$ERRORS")
    VERSION=$(printf '%s\n' "$RAW" | grep -Eo '[0-9]+([.][0-9]+)+([._+-][0-9A-Za-z]+)*' | awk 'NR==1 {print; exit}')
    [ -n "$VERSION" ] || continue
    SOURCE=$metadata_file; METHOD=product-metadata:version-file
    return 0
  done
  if has_cmd unzip && [ -f "$metadata_home/lib/catalina.jar" ]; then
    if has_cmd timeout; then
      timeout -k 1 5 unzip -p "$metadata_home/lib/catalina.jar" org/apache/catalina/util/ServerInfo.properties > "$METADATA" 2>> "$ERRORS"
      metadata_rc=$?
    else
      # No unbounded archive inflation when timeout is missing.
      return 1
    fi
    RAW=$(awk 'NR<=20 {print}' "$METADATA")
    VERSION=$(printf '%s\n' "$RAW" | grep -Eo '[0-9]+([.][0-9]+)+' | awk 'NR==1 {print; exit}')
    if [ "$metadata_rc" -eq 0 ] && [ -n "$VERSION" ]; then
      SOURCE="$metadata_home/lib/catalina.jar"; METHOD=product-metadata:server-info
      return 0
    fi
    VERSION=
  fi
  return 1
}
probe_instance() {
  VERSION=; SOURCE=$1; METHOD=unresolved; RAW='version unresolved; shebang scripts not executed'
  if component_probe_path "${3:-unknown}" "$1"; then
    case "$3" in nginx) version_option=-v ;; docker-compose) version_option=version ;; *) version_option=--version ;; esac
    component_bounded "$1" "$version_option" > "$METADATA" 2> "$PROBE_STDERR"
    version_rc=$?
    cat "$PROBE_STDERR" >> "$ERRORS"
    RAW=$(awk 'NR<=8 {print}' "$METADATA" "$PROBE_STDERR")
    VERSION=$(printf '%s\n' "$RAW" | awk -v c="$3" '
      (c=="nginx" && /nginx\//) || (c=="redis" && /Redis server.*v=/) ||
      (c=="docker" && /Docker version/) || (c=="podman" && /podman version/) ||
      (c=="docker-compose" && /docker-compose version/) ||
      (c=="containerd" && /containerd(\.[a-z]+)? [0-9]/) {print}' |
      grep -Eo '[0-9]+([.][0-9]+)+([._+-][0-9A-Za-z]+)*' | awk 'NR==1 {print; exit}')
    [ "$version_rc" -eq 0 ] || VERSION=
    if [ -f "$SCAN_RESULTS/scan-coverage.tsv" ]; then
      version_probe_status=failed
      [ "$version_rc" -ne 0 ] || version_probe_status=success
      case "$version_rc" in 124|137) version_probe_status=truncated ;; 125) version_probe_status=missing ;; esac
      printf         'product-version\t%s\t%s\t%s\t5s+1s-kill\texit=%s; native ELF executable only\tdetails/internal/scan-results/version-probes.stderr\n' \
        "$3" "$version_probe_status" "$([ -z "$VERSION" ] && printf 0 || printf 1)" "$version_rc" >> "$SCAN_RESULTS/scan-coverage.tsv"
    fi
    [ -z "$VERSION" ] || { METHOD=product-executable-version; return; }
  fi
  probe_home=$2
  # Tie versions to the executable owner, never to a similarly named installed product.
  case "${3:-unknown}" in
    application-candidate|tomcat|tongweb|jboss-wildfly|weblogic|resin|elasticsearch|rabbitmq|nacos|rocketmq) owner_allowed=false ;;
    *) owner_allowed=true ;;
  esac
  if [ "$owner_allowed" = true ] && [ -n "$1" ] && [ -e "$1" ]; then
    if has_cmd rpm; then
      component_bounded rpm -qf --qf '%{NAME}\t%{VERSION}-%{RELEASE}\n' "$1" > "$METADATA" 2>> "$ERRORS"
      owner_rc=$?
      if [ "$owner_rc" -eq 0 ]; then
        SOURCE=$(awk -F '\t' 'NR==1 {print $1}' "$METADATA")
        VERSION=$(awk -F '\t' 'NR==1 {print $2}' "$METADATA")
        METHOD=package-version:rpm-owner; RAW='installed package version, not independently measured product version'
      fi
    elif has_cmd dpkg-query; then
      component_bounded dpkg-query -S "$1" > "$METADATA" 2>> "$ERRORS"
      owner_rc=$?
      if [ "$owner_rc" -eq 0 ]; then
        owner_name=$(awk 'NR==1 {sub(/: \/.*/, ""); print}' "$METADATA")
        component_bounded dpkg-query -W '-f=${Version}' "$owner_name" > "$METADATA" 2>> "$ERRORS"
        owner_rc=$?
        if [ "$owner_rc" -eq 0 ]; then
          VERSION=$(cat "$METADATA"); SOURCE=$owner_name; METHOD=package-version:deb-owner; RAW='installed package version, not independently measured product version'
        fi
      fi
    fi
  fi
  [ "${3:-unknown}" != application-candidate ] || return 0
  [ -n "$VERSION" ] || probe_metadata "$probe_home" || true
  if [ -z "$VERSION" ]; then
    directory_aliases=$(component_directory_aliases "${3:-unknown}")
    for directory_hint in "$probe_home" "$1"; do
      [ -n "$directory_hint" ] || continue
      directory_result=$(version_from_directory "$directory_hint" "$directory_aliases") || continue
      VERSION=$(printf '%s\n' "$directory_result" | awk 'NR == 1 {print; exit}')
      SOURCE=$(printf '%s\n' "$directory_result" | awk 'NR == 2 {print; exit}')
      METHOD=directory-name-fallback
      RAW="version inferred from deployment directory name $SOURCE; not reported by product"
      break
    done
  fi
}

RUN_DIR=
while [ $# -gt 0 ]; do
  case "$1" in
    --run-dir) [ $# -ge 2 ] || die '--run-dir needs a value'; RUN_DIR=$2; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "Unknown argument: $1" ;;
  esac
done
[ -n "$RUN_DIR" ] || die '--run-dir is required'
SCAN_RESULTS="$RUN_DIR/details/internal/scan-results"
PROCESS_DETAILS="$SCAN_RESULTS/process-details.tsv"
PROCESS_ARGS="$SCAN_RESULTS/process-args.tsv"
PROCESSES="$SCAN_RESULTS/processes.txt"
VERSION_RESULTS="$SCAN_RESULTS/component-versions.tsv"
ERRORS="$SCAN_RESULTS/version-probes.stderr"
METADATA="$SCAN_RESULTS/.version-metadata.$$"
PROBE_STDERR="$SCAN_RESULTS/.version-stderr.$$"
ROWS="$SCAN_RESULTS/.version-rows.$$"
[ -r "$PROCESS_DETAILS" ] && [ -r "$PROCESS_ARGS" ] && [ -r "$PROCESSES" ] || die 'Process facts are missing'
trap 'rm -f "$ROWS" "$METADATA" "$PROBE_STDERR"' 0 1 2 15
: > "$ERRORS"
printf 'pid\tcomponent\tproduct\tversion\tversion_status\tsource_path\tdetection_method\traw_output\n' > "$VERSION_RESULTS"
SEP=$(printf '\034')
# First matching property in argv order, matching the original fallback probes.
awk -v args="$PROCESS_ARGS" -v details="$PROCESS_DETAILS" 'BEGIN {OFS="\034"}
  FILENAME!=args && FILENAME!=details {if (!($1 in lines)) lines[$1]=$0; next}
  FILENAME==args {
    split($0,a,"\t"); component=""
    if(a[3] ~ /^-Dcatalina\.(home|base)=/) component="tomcat"
    else if(a[3] ~ /^-Djboss.home.dir=/) component="jboss"
    else if(a[3] ~ /^-Des.path.home=/) component="elastic"
    else if(a[3] ~ /^-Ddomain.home=/) component="domain"
    else if(a[3] ~ /^-Dnacos.home=/) component="nacos"
    else if(a[3] ~ /^-Drocketmq.home.dir=/) component="rocketmq"
    key=a[1] SUBSEP component
    if(component!="" && !(key in homes)) {sub(/^[^=]*=/,"",a[3]); homes[key]=a[3]}
    next
  }
  {
    split($0,d,"\t"); gsub(/\t/,"\034")
    print $0,lines[d[1]],homes[d[1] SUBSEP "tomcat"],homes[d[1] SUBSEP "jboss"], \
      homes[d[1] SUBSEP "elastic"],homes[d[1] SUBSEP "domain"], \
      homes[d[1] SUBSEP "nacos"],homes[d[1] SUBSEP "rocketmq"]
  }
' "$PROCESSES" "$PROCESS_ARGS" "$PROCESS_DETAILS" > "$ROWS" || die 'Cannot join process version facts'
while IFS="$SEP" read -r detail_pid detail_exe detail_cwd detail_java_home detail_env detail_line \
  arg_tomcat_home arg_jboss_home arg_elastic_home arg_domain_home arg_nacos_home arg_rocketmq_home; do
  [ "$detail_pid" != pid ] || continue
  detail_component=$(component_for_line "$detail_exe $detail_line")
  # Unmatched system processes are kept in raw facts, not invented as applications.
  if [ -z "$detail_component" ]; then
    component_business_clue "$detail_line" || continue
    detail_component=application-candidate
  fi
  detail_home=$(home_for_component "$detail_component" "$detail_pid" "$detail_env")
  if [ "$detail_component" = java-runtime ] && [ -z "$detail_home" ]; then
    detail_home=${detail_exe%/bin/java}
  fi
  probe_instance "$detail_exe" "$detail_home" "$detail_component"
  emit_result "$detail_pid" "$detail_component"
  case "$detail_exe:$detail_component" in
    */java:java-runtime|*/java.bin:java-runtime) ;;
    */java:*|*/java.bin:*)
      [ -n "$detail_java_home" ] || detail_java_home=${detail_exe%/bin/java}
      probe_instance "$detail_exe" "$detail_java_home" java-runtime
      emit_result "$detail_pid" java-runtime ;;
  esac
done < "$ROWS"
# Reviewed standalone commands can exist outside the package inventory, including stopped installs.
for standalone in 'nginx:/usr/sbin/nginx' 'nginx:/usr/bin/nginx' \
  'nginx:/usr/local/nginx/sbin/nginx' 'nginx:/opt/nginx/sbin/nginx' \
  'nginx:/usr/local/nginx*/sbin/nginx' 'nginx:/opt/nginx*/sbin/nginx' \
  'redis:/usr/bin/redis-server' 'redis:/usr/local/bin/redis-server' 'redis:/opt/redis/bin/redis-server' \
  'redis:/opt/redis*/bin/redis-server' 'redis:/usr/local/redis*/bin/redis-server' \
  'redis:/home/*/redis*/bin/redis-server' 'redis:/home/*/bin/redis-server' \
  'docker:/usr/bin/docker' 'docker:/usr/local/bin/docker' 'podman:/usr/bin/podman' \
  'docker-compose:/usr/bin/docker-compose' 'docker-compose:/usr/local/bin/docker-compose' \
  'docker-compose:/opt/docker-compose' 'containerd:/usr/bin/containerd' 'containerd:/usr/local/bin/containerd'; do
  standalone_component=${standalone%%:*}
  standalone_path=${standalone#*:}
  case "$standalone_path" in
    *\**)
      for standalone_match in $standalone_path; do
        [ -e "$standalone_match" ] || continue
        standalone_path=$standalone_match
        break
      done ;;
  esac
  component_probe_path "$standalone_component" "$standalone_path" || continue
  probe_instance "$standalone_path" '' "$standalone_component"
  emit_result "executable:$standalone_path" "$standalone_component"
done
# Package inventory stays in its own table; only recognized server/runtime packages enrich versions.
if [ -r "$SCAN_RESULTS/installed-packages.tsv" ]; then
  awk '{gsub(/\t/,"\034"); print}' "$SCAN_RESULTS/installed-packages.tsv" > "$ROWS"
  while IFS="$SEP" read -r provider package_name package_version package_arch package_status; do
    [ "$provider" != provider ] || continue
    case "$package_status" in installed|'install ok installed') ;; *) continue ;; esac
    package_component=$(component_match package "$package_name")
    [ -n "$package_component" ] || continue
    VERSION=$package_version; SOURCE=$package_name; METHOD="package-version:$provider-inventory"; RAW="arch=$package_arch status=$package_status; installed package version, not independently measured product version"
    emit_result "installed:$provider:$package_name:$package_arch" "$package_component"
  done < "$ROWS"
fi
# Stopped products are recognized by unit/effective properties; unknown system units stay raw.
if [ -r "$SCAN_RESULTS/service-details.tsv" ]; then
  awk '{gsub(/\t/,"\034"); print}' "$SCAN_RESULTS/service-details.tsv" > "$ROWS"
  while IFS="$SEP" read -r unit state enabled fragment exec_start working_directory environment_files; do
    [ "$unit" != unit ] || continue
    service_component=$(component_match service "$unit $exec_start")
    if [ -z "$service_component" ]; then
      component_business_clue "$exec_start" || continue
      service_component=application-candidate
    fi
    service_exe=$(printf '%s\n' "$exec_start" | awk '{if(match($0,/path=[^ ;}]+/)) print substr($0,RSTART+5,RLENGTH-5)}')
    probe_instance "$service_exe" "$working_directory" "$service_component"
    [ "$METHOD" != unresolved ] || METHOD=service-effective-properties
    RAW="state=$state enabled=$enabled; $RAW"
    emit_result "service:$unit" "$service_component"
  done < "$ROWS"
fi
if [ -f "$SCAN_RESULTS/scan-coverage.tsv" ]; then
  version_count=$(awk 'END {print NR-1}' "$VERSION_RESULTS")
  printf 'versions\tprocess/package/service facts\tpartial\t%s\tnone\tread-only metadata; unresolved versions retained; see UNKNOWN rows\tdetails/internal/scan-results/version-probes.stderr\n' "$version_count" >> "$SCAN_RESULTS/scan-coverage.tsv"
fi
rm -f "$ROWS" "$METADATA" "$PROBE_STDERR"
trap - 0 1 2 15
printf '%s\n' "$VERSION_RESULTS"
