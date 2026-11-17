#!/usr/bin/env bash
# Reviewed package installation and Java/frontend builds; budgets live in Python.
set -euo pipefail
action=${1:-}
if (( $# > 0 )); then shift; fi
case "$action" in
    packages)
        # The Agent selects a package manager and concrete target package names in the plan.
        manager=$1
        shift
        if (( $# == 0 )); then
            printf '%s\n' 'At least one explicit package name is required' >&2
            exit 2
        fi
        case "$manager" in
            apt-get) exec apt-get -o Acquire::Retries=0 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 install -y "$@" ;;
            dnf) exec dnf --setopt=retries=1 --setopt=timeout=30 install -y "$@" ;;
            yum) exec yum --setopt=retries=1 --setopt=timeout=30 install -y "$@" ;;
            zypper) exec zypper --non-interactive install "$@" ;;
            *) printf '%s\n' 'Use apt-get, dnf, yum or zypper selected for the target OS' >&2; exit 2 ;;
        esac
        ;;
    java)
        tool=$1
        source_dir=$2
        shift 2
        cd -- "$source_dir"
        source_dir=$PWD
        if [[ "$tool" == maven ]]; then
            if [[ -f "$source_dir/mvnw" ]]; then
                command=(bash "$source_dir/mvnw")
            else
                command=(mvn)
            fi
            command+=("-Dmaven.repo.local=$HOME/.m2/repository" "-Dmaven.wagon.http.retryHandler.count=1")
            if (( $# == 0 )); then set -- -B package; fi
        elif [[ "$tool" == gradle ]]; then
            if [[ -f "$source_dir/gradlew" ]]; then
                command=(bash "$source_dir/gradlew")
            else
                command=(gradle)
            fi
            if (( $# == 0 )); then set -- --no-daemon build; fi
        else
            printf '%s\n' 'Unsupported Java build tool' >&2
            exit 2
        fi
        exec "${command[@]}" "$@"
        ;;
    frontend)
        source_dir=$1
        shift
        cd -- "$source_dir"
        source_dir=$PWD
        # A production deployment still needs the project's devDependencies to BUILD.
        unset NODE_ENV npm_config_production NPM_CONFIG_PRODUCTION npm_config_omit NPM_CONFIG_OMIT
        export npm_config_fetch_retries=0
        export npm_config_fetch_timeout=120000
        export COREPACK_ENABLE_NETWORK=0 COREPACK_ENABLE_DOWNLOAD_PROMPT=0
        manager=${FRESH_INSTALL_PACKAGE_MANAGER:-npm}
        phase=${FRESH_INSTALL_FRONTEND_PHASE:-all}
        if [[ "$phase" != build ]]; then
            case "$manager" in
                npm)
                    if [[ -f "$source_dir/package-lock.json" || -f "$source_dir/npm-shrinkwrap.json" ]]; then
                        npm ci --include=dev
                    else
                        npm install --include=dev
                    fi ;;
                pnpm) pnpm install --frozen-lockfile --prod=false --fetch-retries=0 ;;
                yarn)
                    if [[ ${FRESH_INSTALL_YARN_MAJOR:-1} == 1 ]]; then
                        yarn install --frozen-lockfile --production=false --non-interactive --network-timeout 120000
                    else
                        YARN_ENABLE_NETWORK=1 YARN_HTTP_RETRY=0 yarn install --immutable
                    fi ;;
                *) printf 'Unsupported package manager\n' >&2; exit 2 ;;
            esac
        fi
        if [[ "$phase" == install ]]; then exit 0; fi
        if (( $# == 0 )); then set -- run build; fi
        exec "$manager" "$@"
        ;;
    *) printf '%s\n' 'Usage: install_build.sh packages|java|frontend ...' >&2; exit 2 ;;
esac
