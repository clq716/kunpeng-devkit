#!/bin/sh
set -u
umask 077

usage() {
  echo "Usage: sh migration-precheck/scripts/prepare-packages.sh --plan <migration-plan.json> --work-dir <migration-work-dir> --manifest <package-manifest.tsv> [--allow-download true|false] [--download-dependencies true|false]"
}

die() {
  printf 'ERROR: %s\n' "$1" >&2
  exit "${2:-1}"
}

has_cmd() { command -v "$1" >/dev/null 2>&1; }

is_true() {
  case "$1" in true|TRUE|yes|YES|1) return 0 ;; *) return 1 ;; esac
}

safe_id() {
  case "$1" in ''|*[!A-Za-z0-9_.-]*) return 1 ;; *) return 0 ;; esac
}

safe_file_name() {
  case "$1" in ''|*[!A-Za-z0-9._+-]*) return 1 ;; *) return 0 ;; esac
}

safe_package_name() {
  case "$1" in ''|*[!A-Za-z0-9._+:-]*) return 1 ;; *) return 0 ;; esac
}

clean_tsv() { printf '%s' "$1" | tr '\t\r\n' '   '; }

file_size() {
  size_target=$1
  if has_cmd stat; then
    stat -c '%s' "$size_target" 2>/dev/null || stat -f '%z' "$size_target" 2>/dev/null || echo 0
  else
    wc -c < "$size_target" 2>/dev/null || echo 0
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

# 全局 TOOLS 归档结构自检：只探测"能否作为压缩包打开"（tar -t 列目录不解压），
# 与四场景 TOOLS 有效性标准对齐。探测失败（坏包/传输半包）返回非 0，
# 调用方按 WARN 降级（视为未命中，继续工作副本/下载），不中断流程。
# 未知后缀不做结构探测，保持原有放行行为。
tools_archive_valid() {
  valid_target=$1
  case "$valid_target" in
    *.tar.gz|*.tgz) tar -tzf "$valid_target" >/dev/null 2>&1 ;;
    *.tar.bz2)      tar -tjf "$valid_target" >/dev/null 2>&1 ;;
    *.tar.xz)       tar -tJf "$valid_target" >/dev/null 2>&1 ;;
    *.tar)          tar -tf "$valid_target" >/dev/null 2>&1 ;;
    *.zip)
      if has_cmd unzip; then
        unzip -qq -t "$valid_target" >/dev/null 2>&1
      else
        python3 -m zipfile -t "$valid_target" >/dev/null 2>&1
      fi
      ;;
    *) return 0 ;;
  esac
}

emit_result() {
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
    "$(clean_tsv "$1")" "$(clean_tsv "$2")" "$(clean_tsv "$3")" \
    "$(clean_tsv "$4")" "$(clean_tsv "$5")" "$(clean_tsv "$6")" \
    "$(clean_tsv "$7")" "$(clean_tsv "$8")" "$(clean_tsv "$9")" \
    "$(clean_tsv "${10}")" "$(clean_tsv "${11}")" "$(clean_tsv "${12}")" \
    "$(clean_tsv "${13}")" "$(clean_tsv "${14}")" "$(clean_tsv "${15}")"
}

# Download timeout parameters (seconds)
DL_CONNECT_TIMEOUT=10      # TCP connection timeout
DL_SPEED_LIMIT=102400      # min bytes/sec before stall detection (100 KB/s)
DL_SPEED_TIME=20           # stall duration before abort
DL_MAX_TIME=600            # absolute download deadline per attempt
DL_RETRY=1                 # retry attempts on transient errors
DL_PARALLEL_CONNECTIONS=6  # parallel connections for slow mirrors

download_file() {
  download_url=$1
  download_target=$2
  download_tmp="$download_target.part"
  mkdir -p "$(dirname "$download_target")" || return 1
  download_start=$(date +%s 2>/dev/null || echo 0)
  download_status=0

  # Phase 1: try curl single-stream resume with retry
  attempt=0
  while [ "$attempt" -le "$DL_RETRY" ]; do
    attempt=$((attempt + 1))
    if [ -s "$download_tmp" ]; then
      printf '[prepare] download RESUME (attempt %d/%d): %s\n' \
        "$attempt" "$((DL_RETRY + 1))" "$download_url" >&2
    else
      printf '[prepare] download START (attempt %d/%d): %s\n' \
        "$attempt" "$((DL_RETRY + 1))" "$download_url" >&2
    fi
    if has_cmd curl; then
      curl -fL --proto '=https' --proto-redir '=https' \
        --connect-timeout "$DL_CONNECT_TIMEOUT" \
        --speed-limit "$DL_SPEED_LIMIT" --speed-time "$DL_SPEED_TIME" \
        --max-time "$DL_MAX_TIME" \
        -C - \
        -o "$download_tmp" "$download_url" </dev/null >/dev/null 2>&1 && {
          download_status=0
          break
        }
      download_status=$?
    elif has_cmd wget; then
      wget -q --https-only --timeout="$DL_SPEED_TIME" \
        -c \
        -O "$download_tmp" "$download_url" </dev/null && {
          download_status=0
          break
        }
      download_status=$?
    else
      printf '[prepare] download FAILED: no curl or wget available\n' >&2
      return 127
    fi
    # curl exit 416 = file already complete
    [ "$download_status" -eq 416 ] && {
      download_status=0
      break
    }
    if [ "$attempt" -le "$DL_RETRY" ]; then
      backoff=$((1 << attempt))  # 2, 4, 8... exponential backoff
      printf '[prepare] download RETRY (attempt %d failed with %d, backoff %ds): %s\n' \
        "$attempt" "$download_status" "$backoff" "$download_url" >&2
      sleep "$backoff"
    fi
  done

  # Phase 2: if single-stream failed after all retries, try parallel download.
  # parallel_download.py always re-splits [0, total) into deterministic
  # .chunkN files for resume; any partial .part from curl is discarded.
  # If parallel download fails, .chunkN files are preserved for the next run.
  if [ "$download_status" -ne 0 ] && has_cmd python3 \
    && [ -f "$(dirname "$0")/parallel_download.py" ]; then
    if ls "${download_tmp}".chunk* >/dev/null 2>&1; then
      printf '[prepare] download PARALLEL RESUME: %s (using existing .chunkN files)\n' \
        "$download_url" >&2
    else
      printf '[prepare] download PARALLEL: %s (single-stream failed, falling back to %d connections)\n' \
        "$download_url" "$DL_PARALLEL_CONNECTIONS" >&2
    fi
    DL_CONNECT_TIMEOUT="$DL_CONNECT_TIMEOUT" DL_MAX_TIME="$DL_MAX_TIME" \
    python3 "$(dirname "$0")/parallel_download.py" \
      "$download_url" "$download_tmp" "$DL_PARALLEL_CONNECTIONS" </dev/null >/dev/null 2>&1
    download_status=$?
    [ "$download_status" -eq 0 ] && [ -s "$download_tmp" ] && {
      printf '[prepare] download OK (parallel): %s\n' "$download_url" >&2
      mv "$download_tmp" "$download_target"
      return 0
    }
  fi

  download_end=$(date +%s 2>/dev/null || echo 0)
  if [ -s "$download_tmp" ]; then
    if [ "$download_status" -eq 0 ] || [ "$download_status" -eq 416 ]; then
      printf '[prepare] download OK: %s (%ds)\n' \
        "$download_url" "$((download_end - download_start))" >&2
      mv "$download_tmp" "$download_target"
      return 0
    fi
    partial_size=$(stat -c '%s' "$download_tmp" 2>/dev/null || echo 0)
    printf '[prepare] download PARTIAL: %s (%ds, %d bytes, exit %d)\n' \
      "$download_url" "$((download_end - download_start))" "$partial_size" "$download_status" >&2
    # If .chunkN files exist, the .part is from an incomplete parallel
    # download and may be misaligned. Remove .part to prevent curl -C -
    # resume from a corrupted offset; .chunkN files are kept for the next
    # parallel_download run.
    if ls "${download_tmp}".chunk* >/dev/null 2>&1; then
      printf '[prepare] removing partial .part (parallel chunks preserved for resume)\n' >&2
      rm -f "$download_tmp"
    fi
    return "$download_status"
  fi
  printf '[prepare] download EMPTY: %s (%ds)\n' \
    "$download_url" "$((download_end - download_start))" >&2
  rm -f "$download_tmp"
  return 1
}

MANIFEST=
PLAN=
MIGRATION_WORK_DIR=
ALLOW_DOWNLOAD=true
DOWNLOAD_DEPENDENCIES=false
# Global hand-upload directory for the AI-Migration tool package. It is
# user-managed: only searched (fixed path, exact file name), never created here.
SHARED_TOOLS_DIR="/opt/kunpeng-migration/tools"
AI_MIGRATION_TOOL_ID="devKit-ai-migration-tool"

while [ $# -gt 0 ]; do
  case "$1" in
    --manifest) MANIFEST=${2-}; shift 2 ;;
    --plan) PLAN=${2-}; shift 2 ;;
    --work-dir) MIGRATION_WORK_DIR=${2-}; shift 2 ;;
    --allow-download) ALLOW_DOWNLOAD=${2-}; shift 2 ;;
    --download-dependencies) DOWNLOAD_DEPENDENCIES=${2-}; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "Unknown argument: $1" 2 ;;
  esac
done

[ -r "$MANIFEST" ] || die "--manifest must be readable" 2
[ -r "$PLAN" ] || die "--plan must be a readable migration-plan.json" 2
[ -n "$MIGRATION_WORK_DIR" ] || die "--work-dir is required" 2
case "$MIGRATION_WORK_DIR" in /*) ;; *) die "--work-dir must be an absolute path" 2 ;; esac
PLAN_DIR=$(cd "$(dirname "$PLAN")" && pwd -P)
PACKAGE_DIR="$MIGRATION_WORK_DIR/packages"
TOOLS_DIR="$MIGRATION_WORK_DIR/tools"
mkdir -p "$PACKAGE_DIR" "$TOOLS_DIR"
PACKAGE_DIR=$(cd "$PACKAGE_DIR" && pwd -P)
TOOLS_DIR=$(cd "$TOOLS_DIR" && pwd -P)
RUNTIME_TMP="$MIGRATION_WORK_DIR/tmp"
mkdir -p "$RUNTIME_TMP"
export TMPDIR="$RUNTIME_TMP" TMP="$RUNTIME_TMP" TEMP="$RUNTIME_TMP"
case "$ALLOW_DOWNLOAD" in true|false) ;; *) die "--allow-download must be true or false" 2 ;; esac
case "$DOWNLOAD_DEPENDENCIES" in true|false) ;; *) die "--download-dependencies must be true or false" 2 ;; esac

printf 'package_id\tcomponent_id\tkind\tproduct\ttarget_version\tpackage_version\tfile_name\tsource_type\tdownload_url\tprepared_path\tsize\tsha256\tstatus\tlicense_required\tnote\n'

TAB=$(printf '\t')
while IFS="$TAB" read -r package_id component_id package_kind product target_version package_version file_name download_url source_type planned_local_path license_required || [ -n "${package_id:-}" ]; do
  [ "${package_id:-}" = package_id ] && continue
  [ -n "${package_id:-}" ] || continue

  [ "$target_version" != "-" ] || target_version=
  [ "$package_version" != "-" ] || package_version=
  [ "$download_url" != "-" ] || download_url=
  [ "$planned_local_path" != "-" ] || planned_local_path=

  safe_id "$package_id" || die "Invalid package_id: $package_id" 2
  safe_id "$component_id" || die "Invalid component_id: $component_id" 2
  case "$package_kind" in TARGET_PACKAGE|MIGRATION_TOOL|OS_DEPENDENCY) ;; *) die "Invalid package kind: $package_kind" 2 ;; esac
  case "$source_type" in SYSTEM_REPOSITORY|OFFICIAL|MANUAL) ;; *) die "Invalid source_type: $source_type (allowed: SYSTEM_REPOSITORY, OFFICIAL, MANUAL)" 2 ;; esac
  case "$license_required" in true|false) ;; *) die "license_required must be true or false" 2 ;; esac

  if [ "$package_kind" = OS_DEPENDENCY ] || [ "$source_type" = SYSTEM_REPOSITORY ]; then
    safe_package_name "$file_name" || die "Invalid package/repository name: $file_name" 2
  else
    safe_file_name "$file_name" || die "Invalid file_name: $file_name" 2
  fi
  if [ -n "$download_url" ]; then
    case "$download_url" in https://*) ;; *) die "Only HTTPS download URLs are allowed" 2 ;; esac
    case "$download_url" in *'@'*) die "Credential-bearing download URLs are forbidden" 2 ;; esac
  fi

  if [ "$package_kind" = MIGRATION_TOOL ]; then
    component_dir="$TOOLS_DIR/packages/$component_id"
  else
    component_dir="$PACKAGE_DIR/$component_id"
  fi
  default_local_path="$component_dir/$file_name"
  local_path=$default_local_path

  # AI-Migration tool package: the global TOOLS upload directory is searched
  # first (SE chain: TOOLS -> prepared work copy -> download). Every other
  # package keeps its original preparation channel unchanged.
  tools_hint=
  tools_hit=false
  if [ "$component_id" = "$AI_MIGRATION_TOOL_ID" ]; then
    tools_hint="; or place the package in $SHARED_TOOLS_DIR (create the directory if missing)"
    shared_path="$SHARED_TOOLS_DIR/$file_name"
    if [ ! -d "$SHARED_TOOLS_DIR" ]; then
      printf '[tools-lookup] global TOOLS directory not found, skipped: %s\n' "$SHARED_TOOLS_DIR" >&2
    elif [ -f "$shared_path" ] && [ ! -L "$shared_path" ] && [ -s "$shared_path" ]; then
      if tools_archive_valid "$shared_path"; then
        mkdir -p "$component_dir" || die "Cannot create component package directory" 3
        if ! cmp -s "$shared_path" "$default_local_path" 2>/dev/null; then
          cp -f "$shared_path" "$default_local_path" || die "Cannot copy package from global TOOLS: $shared_path" 3
        fi
        rm -f "$default_local_path.part" "$default_local_path".part.chunk*
        tools_hit=true
        printf '[tools-lookup] TOOLS hit, prefer the global tool package: %s\n' "$shared_path" >&2
      else
        printf '[tools-lookup] WARN: TOOLS archive is not a readable archive, treated as a miss: %s\n' "$shared_path" >&2
      fi
    else
      printf '[tools-lookup] TOOLS has no %s, continue with the prepared work copy or download\n' "$file_name" >&2
    fi
  fi
  input_local_path=
  if [ -n "$planned_local_path" ]; then
    case "$planned_local_path" in
      /*) input_local_path=$planned_local_path ;;
      *) input_local_path="$PLAN_DIR/$planned_local_path" ;;
    esac
  fi
  # TOOLS 已命中时不再接受计划 local_path 覆盖，保证"TOOLS 优先"与结果 note 一致。
  if [ -n "$input_local_path" ] && [ -s "$input_local_path" ] && [ "$tools_hit" != true ]; then
    # Copy every declared local package into its unified working directory.
    mkdir -p "$component_dir" || die "Cannot create component package directory" 3
    if [ "$input_local_path" != "$default_local_path" ]; then
      cp -p "$input_local_path" "$default_local_path" || die "Cannot copy package into MIGRATION_WORK_DIR: $input_local_path" 3
    fi
    local_path=$default_local_path
  fi

  package_size=0
  package_hash=
  note=
  [ "$license_required" = false ] || note="license is handled separately and does not block package preparation"

  if [ "$package_kind" = OS_DEPENDENCY ]; then
    dependency_dir="$component_dir/dependencies"
    mkdir -p "$dependency_dir" || die "Cannot create dependency directory" 3
    local_path="$dependency_dir"
    package_status=PENDING_CONFIRMATION
    note="dependency download requires user confirmation"

    if find "$dependency_dir" -type f -size +0c -print -quit 2>/dev/null | grep -q .; then
      package_status=PRESENT
      note="dependency files already exist; nothing installed"
    elif ! is_true "$ALLOW_DOWNLOAD"; then
      package_status=PENDING_UPLOAD
      note="target is offline; download the OS package and upload it"
    elif is_true "$DOWNLOAD_DEPENDENCIES"; then
      if has_cmd dnf && dnf download --resolve --alldeps --destdir "$dependency_dir" "$file_name" >/dev/null 2>&1; then
        package_status=DOWNLOADED
        note="downloaded with dnf; nothing installed"
      elif has_cmd yumdownloader && yumdownloader --resolve --destdir "$dependency_dir" "$file_name" >/dev/null 2>&1; then
        package_status=DOWNLOADED
        note="downloaded with yumdownloader; nothing installed"
      elif has_cmd apt-get && apt-get --download-only -o "Dir::Cache::archives=$dependency_dir" install -y "$file_name" >/dev/null 2>&1; then
        package_status=DOWNLOADED
        note="downloaded with apt-get --download-only; nothing installed"
      else
        package_status=DEPENDENCY_TOOL_UNAVAILABLE
        note="package manager could not resolve or download the dependency"
      fi
    fi
  elif [ "$source_type" = SYSTEM_REPOSITORY ]; then
    # Repository-backed middleware is installed later by the middleware Skill.
    # Precheck does not download or require a local artifact.
    package_status=NOT_REQUIRED
    local_path=
    note="package file is not required; target middleware migration will use the system repository"
  elif [ -s "$local_path" ] && [ ! -f "$local_path.part" ]; then
    package_status=PRESENT
    if [ "$tools_hit" = true ]; then
      note="package copied from the global TOOLS directory into prepared_path"
    else
      note="package already exists at prepared_path"
    fi
  elif [ "$source_type" = MANUAL ]; then
    package_status=PENDING_UPLOAD
    note="manual package source; upload the package to prepared_path$tools_hint"
  elif [ "$source_type" = OFFICIAL ]; then
    if [ -z "$download_url" ]; then
      package_status=URL_REQUIRED
      note="download_url is required for the selected package source"
    elif ! is_true "$ALLOW_DOWNLOAD"; then
      package_status=PENDING_UPLOAD
      note="automatic download is disabled; upload the package to prepared_path$tools_hint"
    elif download_file "$download_url" "$local_path"; then
      package_status=DOWNLOADED
      note="downloaded from the configured package source"
    else
      package_status=PENDING_UPLOAD
      note="automatic download failed; upload the package to prepared_path$tools_hint"
    fi
  else
    die "Unhandled source_type: $source_type" 2
  fi

  if [ "$package_kind" != OS_DEPENDENCY ] && [ -n "$local_path" ] && [ -s "$local_path" ]; then
    package_size=$(file_size "$local_path")
    package_hash=$(hash_file "$local_path")
  fi

  emit_result "$package_id" "$component_id" "$package_kind" "$product" \
    "$target_version" "$package_version" "$file_name" "$source_type" \
    "$download_url" "$local_path" "$package_size" "$package_hash" \
    "$package_status" "$license_required" "$note"
done < "$MANIFEST"
