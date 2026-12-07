#!/usr/bin/env bash
set -uo pipefail
shopt -s nullglob dotglob
check_npm_vulnerabilities=true
declare -A ignored=()
declare -A included=()
while (( $# )); do
    case "$1" in
        --no-npm-vulnerabilities) check_npm_vulnerabilities=false; shift ;;
        --include|--exclude)
            if (( $# < 2 )) || [[ -z "$2" || "$2" = --* ]]; then
                printf '❌ %s requires a folder name.\n' "$1" >&2
                exit 2
            fi
            case "$1" in
                --include) included["$2"]=1 ;;
                --exclude) ignored["$2"]=1 ;;
            esac
            shift 2
            ;;
        *) printf '❌ Unknown audit option: %s\n' "$1" >&2; exit 2 ;;
    esac
done
if [[ -t 1 && "${TERM:-dumb}" != dumb ]]; then clear; fi
cd /var/www || exit 1
audit_settings=$(python3 /opt/lamp/control.py audit-settings) || exit 1
declare -A ignore_missing=()
declare -A skip_npm_versions=()
while IFS= read -r repository; do
    [[ -n "$repository" ]] && ignore_missing["$repository"]=1
done <<< "$(jq -r '.ignore_missing // [] | .[] | ascii_downcase' <<< "$audit_settings")"
while IFS= read -r repository; do
    [[ -n "$repository" ]] && skip_npm_versions["$repository"]=1
done <<< "$(jq -r '.skip_npm_versions // [] | .[] | ascii_downcase' <<< "$audit_settings")"

audit_included_folder() {
    (( ${#included[@]} == 0 )) || [[ -v included["$1"] && ! -v ignored["$1"] ]]
}

audit_git_repository() {
    [[ -e "$1/.git" ]] && git -C "$1" rev-parse --git-dir >/dev/null 2>&1
}

audit_repository_identity() {
    local remote="${1,,}"
    remote=${remote%/}
    remote=${remote#git@github.com:}
    remote=${remote#https://github.com/}
    remote=${remote#http://github.com/}
    remote=${remote#ssh://git@github.com/}
    printf '%s\n' "${remote%.git}"
}

audit_own_repository() {
    audit_git_repository "$1" || return 1
    local remote
    remote=$(git -C "$1" remote get-url origin 2>/dev/null) || return 0
    if [[ "${remote,,}" =~ ^(git@github\.com:|https?://github\.com/|ssh://git@github\.com/)([^/]+)/ ]]; then
        [[ -z "$account" || "${BASH_REMATCH[2]}" = "${account,,}" ]] || grep -Fxiq -- "${BASH_REMATCH[2]}" <<< "$organizations"
        return
    fi
    return 0
}

audit_npm_vulnerability_count() {
    jq -ser 'select(length == 1) | .[0].metadata.vulnerabilities.total | select(type == "number" and . >= 0 and floor == .)'
}

audit_composer_major_count() {
    jq -ser --arg field "${1:-installed}" 'select(length == 1) | .[0] | if . == [] then 0 else .[$field] | arrays | length end'
}

audit_update_preview() (
    local manager="$1" directory="$2" temporary file output result=0 count
    shift 2
    directory=$(realpath -e -- "$directory") || return 1
    temporary=$(mktemp -d) || return 1
    trap 'if (( $? != 0 )); then printf "%s %s update preview %s unavailable\n" "$(date +%T)" "$manager" "$directory" >> "$audit_log"; fi; rm -rf -- "$temporary"' EXIT
    case "$manager" in
        npm)
            local -a files=(package.json package-lock.json npm-shrinkwrap.json .npmrc)
            local local_dependencies dependency source destination
            local_dependencies=$(jq -r '
                if .workspaces then error("Workspace preview unsupported") else
                    ((.dependencies // {}) + (.devDependencies // {}) + (.optionalDependencies // {}) + (.peerDependencies // {}))
                    | .[] | select(type == "string" and startswith("file:")) | ltrimstr("file:")
                end' "$directory/package.json") || return 1
            while IFS= read -r dependency; do
                [[ -n "$dependency" ]] || continue
                [[ "$dependency" != /* ]] || return 1
                source=$(realpath -e -- "$directory/$dependency") || return 1
                [[ "$source" = "$directory/"* ]] || return 1
                destination="$temporary/${source#"$directory/"}"
                mkdir -p -- "$(dirname -- "$destination")" || return 1
                cp -a -- "$source" "$destination" || return 1
            done <<< "$local_dependencies"
            ;;
        composer)
            local -a files=(composer.json composer.lock auth.json)
            ;;
    esac
    for file in "${files[@]}"; do
        [[ ! -f "$directory/$file" ]] || cp -- "$directory/$file" "$temporary/" || return 1
    done
    cd "$temporary" || return 1
    if [[ "$manager" = npm ]]; then
        timeout 120s npm update --package-lock-only --ignore-scripts --no-audit --no-fund "${npm_network_options[@]}" -- "$@" >/dev/null 2>&1 || return 1
        cmp -s "$directory/package.json" package.json || return 1
        [[ -f package-lock.json || -f npm-shrinkwrap.json ]] || return 1
        output=$(npm audit --json "${npm_network_options[@]}" 2>/dev/null) || result=$?
        [[ "$result" -le 1 ]] && count=$(audit_npm_vulnerability_count <<< "$output") || return 1
        [[ "$result" -eq 0 || "$count" -gt 0 ]] || return 1
    else
        timeout 120s php8.5 "$(command -v composer)" update --no-install --no-scripts --no-plugins --no-interaction --no-progress >/dev/null 2>&1 || return 1
        cmp -s "$directory/composer.json" composer.json && [[ -f composer.lock ]] || return 1
        output=$(timeout 60s php8.5 "$(command -v composer)" outdated -D --major-only --locked --format=json --no-interaction --no-plugins 2>/dev/null) || return 1
        count=$(audit_composer_major_count locked <<< "$output") || return 1
    fi
    printf '%s %s update preview %s remaining=%s\n' "$(date +%T)" "$manager" "$directory" "$count" >> "$audit_log"
    printf '%s\n' "$count"
)

if ignored_folders=$(yq -r '.ignore_from_audit // [] | .[]' /etc/lamp-config/setup.yaml); then
    while IFS= read -r folder; do
        [[ -n "$folder" ]] && ignored["$folder"]=1
    done <<< "$ignored_folders"
else
    printf '⚠️ ignore_from_audit in setup.yaml could not be read.\n'
fi

account=''
organizations=''
if account=$(gh api user --jq .login) && [[ -n "$account" ]] && organizations=$(gh org list --limit 10000) && repositories=$(while IFS= read -r owner; do
    [[ -n "$owner" ]] || continue
    gh repo list "$owner" --no-archived --limit 10000 --json name,sshUrl --jq '.[] | "\(.name) \(.sshUrl)"' || exit 1
done <<< "$(printf '%s\n' "$account" "$organizations" | sort -fu)" | sort -u); then
    declare -A local_repositories=()
    for directory in */; do
        audit_included_folder "${directory%/}" || continue
        audit_git_repository "$directory" || continue
        remote=$(git -C "$directory" remote get-url origin 2>/dev/null) || continue
        [[ -n "$remote" ]] || continue
        local_repositories["$(audit_repository_identity "$remote")"]=1
    done
    missing=0
    while read -r name url; do
        [[ -z "$name" ]] && continue
        [[ -v ignore_missing["github.com/$(audit_repository_identity "$url")"] ]] && continue
        audit_included_folder "$name" || continue
        if [[ ! -v local_repositories["$(audit_repository_identity "$url")"] ]]; then
            [[ "$missing" -eq 0 ]] && printf '\n🔎 GitHub repositories missing locally\n\n'
            printf '⛔ %s [not cloned]\n' "$name"
            missing=$((missing+1))
        fi
    done <<< "$repositories"
    [[ "$missing" -gt 0 ]] && printf '%d repositories missing locally.\n\n' "$missing"
else
    printf '⚠️ GitHub repository check failed.\n'
fi

missing=0
for d in */; do
    [[ "$d" = .git/ || "$d" = _environments/ || -v ignored["${d%/}"] ]] && continue
    audit_included_folder "${d%/}" || continue
    if ! audit_git_repository "$d"; then
        [[ "$missing" -eq 0 ]] && printf '\n🔎 Folders without a Git repository\n\n'
        printf '⛔ %s [no git]\n' "${d%/}"
        missing=$((missing+1))
    fi
done
[[ "$missing" -gt 0 ]] && printf '%d folders without a Git repository.\n\n' "$missing"

if lamp_directories=$(yq -r 'if type != "array" then error("Expected an environment list") else .[] | select(.subdomain != null) | .directory // (.subdomain | if type == "array" then .[0] else . end) end' /etc/lamp-config/env.yaml |
    while IFS= read -r directory; do
        case "$directory" in /*) ;; *) directory="/var/www/$directory" ;; esac
        realpath -m -- "$directory"
    done); then
    lamp_read=1
else
    lamp_read=0
    printf '⚠️ LAMP environment configuration could not be read.\n'
fi

max=0
projects=0
up_to_date=0
for d in ./*/; do
    n=$(basename "$d")
    [[ "$n" = _archive || -v ignored["$n"] ]] && continue
    audit_included_folder "$n" || continue
    audit_own_repository "$d" || continue
    projects=$((projects+1))
    [[ ${#n} -gt $max ]] && max=${#n}
done
printf 'Analyzing %d projects...\n\n' "$projects"
audit_log=/tmp/lamp-audit.log
: > "$audit_log"
npm_network_options=(--fetch-timeout=10000 --fetch-retries=2 --fetch-retry-mintimeout=1000 --fetch-retry-maxtimeout=2000)

for d in ./*/; do
    n=$(basename "$d")
    [[ "$n" = _archive || -v ignored["$n"] ]] && continue
    audit_included_folder "$n" || continue
    audit_own_repository "$d" || continue
    remote=$(git -C "$d" remote get-url origin 2>/dev/null) || remote=''
    repository="github.com/$(audit_repository_identity "$remote")"
    lamp_ok=0
    if [[ "$lamp_read" -eq 0 ]]; then
        lamp_ok=2
    elif ! grep -Fxq -- "$(realpath -- "$d")" <<< "$lamp_directories"; then
        lamp_ok=1
    fi
    npm_ok=0
    npm_vulnerabilities=0
    npm_audit_failed=0
    npm_audit_error=''
    composer_major_updates=0
    composer_check_failed=0
    phprc_ok=0
    nvmrc_ok=0
    mod_ok=0
    sync_ok=0
    fetch_timeout=0
    fetch_failed=0
    pull_failed=0
    if s=$(git -C "$d" status --porcelain); then
        [[ -n "$s" ]] && mod_ok=1
    else
        mod_ok=1
    fi
    a=0
    b=0
    if git -C "$d" rev-parse --abbrev-ref --symbolic-full-name '@{u}' >/dev/null 2>&1; then
        for attempt in 1 2 3 4 5; do
            fetch_result=0
            fetch_start=$SECONDS
            timeout 60s git -C "$d" fetch --all --prune >"$audit_log.stderr" 2>&1 || fetch_result=$?
            printf '%s git-fetch %s attempt=%s exit=%s duration=%ss\n' "$(date +%T)" "${d%/}" "$attempt" "$fetch_result" "$((SECONDS - fetch_start))" >> "$audit_log"
            [[ "$fetch_result" -eq 0 ]] && break
            cat "$audit_log.stderr" >> "$audit_log"
            [[ "$attempt" -lt 5 ]] && sleep 5
        done
        [[ "$fetch_result" -eq 124 ]] && fetch_timeout=1
        [[ "$fetch_result" -ne 0 && "$fetch_result" -ne 124 ]] && fetch_failed=1
        a=$(git -C "$d" rev-list --count --left-only HEAD...@{u})
        b=$(git -C "$d" rev-list --count --right-only HEAD...@{u})
        if [[ "$mod_ok" -eq 0 && "$fetch_result" -eq 0 && "$b" -gt 0 ]]; then
            if git -C "$d" pull --ff-only --no-rebase --no-autostash >/dev/null 2>&1; then
                a=$(git -C "$d" rev-list --count --left-only HEAD...@{u})
                b=$(git -C "$d" rev-list --count --right-only HEAD...@{u})
            else
                pull_failed=1
            fi
        fi
    fi
    [[ "$a" -gt 0 || "$b" -gt 0 ]] && sync_ok=1

    dependency_details=()
    while IFS= read -r -d '' manifest; do
        directory=${manifest%/*}
        case "$manifest" in
            */package.json)
                if "$check_npm_vulnerabilities"; then
                    npm_audit_result=0
                    npm_audit_options=()
                    [[ -f "$directory/package-lock.json" || -f "$directory/npm-shrinkwrap.json" ]] || npm_audit_options+=(--no-package-lock)
                    security=$(cd "$directory" && npm audit --json "${npm_audit_options[@]}" "${npm_network_options[@]}" 2>"$audit_log.stderr") || npm_audit_result=$?
                    if [[ "$npm_audit_result" -le 1 ]] && vulnerabilities=$(audit_npm_vulnerability_count <<< "$security" 2>/dev/null); then
                        if [[ "$npm_audit_result" -ne 0 && "$vulnerabilities" -eq 0 ]]; then
                            npm_audit_failed=1
                            dependency_details+=("${manifest#"$d"}: npm audit failed")
                        fi
                        if (( vulnerabilities > 0 )); then
                            # Try the affected packages first to avoid unrelated updates.
                            mapfile -t affected_packages < <(jq -r '.vulnerabilities // {} | to_entries[] | select(any(.value.via[]?; type == "object")) | .key' <<< "$security")
                            if (( ${#affected_packages[@]} > 0 )) && updated=$(audit_update_preview npm "$directory" "${affected_packages[@]}"); then
                                (( updated < vulnerabilities )) && vulnerabilities=$updated
                            fi
                            if (( vulnerabilities > 0 )) && updated=$(audit_update_preview npm "$directory"); then
                                (( updated < vulnerabilities )) && vulnerabilities=$updated
                            fi
                        fi
                        npm_vulnerabilities=$((npm_vulnerabilities + vulnerabilities))
                        [[ "$vulnerabilities" -gt 0 ]] && dependency_details+=("${manifest#"$d"}: npm vulnerabilities ($vulnerabilities)")
                    else
                        npm_audit_failed=1
                        npm_audit_error=$(jq -r '.error.code // "invalid response"' <<< "$security" 2>/dev/null) || npm_audit_error='invalid response'
                        dependency_details+=("${manifest#"$d"}: npm audit failed ($npm_audit_error)")
                    fi
                fi
                [[ -v skip_npm_versions["$repository"] ]] && continue
                # registry connections sporadically stall until the timeout, a fresh run usually succeeds
                for attempt in 1 2 3 4 5; do
                    ncu_result=0
                    ncu_start=$SECONDS
                    nout=$(cd "$directory" && NODE_OPTIONS=--trace-exit ncu --jsonUpgraded --no-upgrade --install never --minimal --dep prod,dev,optional,peer --timeout 10000 --retry 0 2>"$audit_log.stderr") || ncu_result=$?
                    printf '%s %s attempt=%s exit=%s duration=%ss\n' "$(date +%T)" "$directory" "$attempt" "$ncu_result" "$((SECONDS - ncu_start))" >> "$audit_log"
                    [[ "$ncu_result" -eq 0 ]] && break
                    cat "$audit_log.stderr" >> "$audit_log"
                    ss -tnio '( dport = :443 )' >> "$audit_log" 2>&1
                done
                if [[ "$ncu_result" -eq 0 ]] &&
                    major_updates=$(jq -e --slurpfile package "$manifest" '
                        def major: capture("^[~^<>=v[:space:]]*(?<major>[0-9]+)").major | tonumber;
                        ($package[0] | (.dependencies // {}) + (.devDependencies // {}) + (.optionalDependencies // {}) + (.peerDependencies // {})) as $dependencies |
                        [to_entries[] | select((.value | major) > ($dependencies[.key] | major))] | length
                    ' <<< "$nout" 2>/dev/null); then
                    if [[ "$major_updates" -gt 0 ]]; then
                        [[ "$npm_ok" -eq 0 ]] && npm_ok=1
                        dependency_details+=("${manifest#"$d"}: npm major updates")
                    fi
                else
                    npm_ok=2
                    dependency_details+=("${manifest#"$d"}: npm check failed")
                fi
                ;;
            */composer.json)
                if composer_output=$(cd "$directory" && php8.5 "$(command -v composer)" outdated -D --major-only --format=json --no-interaction 2>/dev/null) &&
                    major_updates=$(audit_composer_major_count <<< "$composer_output" 2>/dev/null); then
                    if (( major_updates > 0 )) && updated=$(audit_update_preview composer "$directory"); then
                        major_updates=$updated
                    fi
                    if ((major_updates > 0)); then
                        composer_major_updates=1
                        dependency_details+=("${manifest#"$d"}: composer major updates")
                    fi
                else
                    composer_check_failed=1
                    dependency_details+=("${manifest#"$d"}: composer check failed")
                fi
                ;;
        esac
    done < <(find "$d" -type d \( -name node_modules -o -name vendor -o -name venv -o -name .venv -o -name _tests -o -name tests -o -name test -o -path '*/gists/gists' -o -name .git -o -name _archive -o -name wp-admin -o -name wp-includes -o -path '*/wp-content/plugins' -o -path '*/wp-content/mu-plugins' -o -path '*/wp-content/uploads' -o -path '*/wp-content/languages' -o \( -path '*/wp-content/themes/*' ! -path "*/wp-content/themes/$n" ! -path "*/wp-content/themes/$n/*" \) \) -prune -o -type f \( -name package.json -o -name composer.json \) -print0)

    if [[ -f "$d/.phprc" ]]; then
        [[ "$(cat "$d/.phprc")" = 8.5 ]] || phprc_ok=1
    elif [[ -f "$d/wp-content/themes/$n/.phprc" ]]; then
        [[ "$(cat "$d/wp-content/themes/$n/.phprc")" = 8.5 ]] || phprc_ok=1
    fi
    if [[ -f "$d/.nvmrc" ]]; then
        [[ "$(cat "$d/.nvmrc")" = 'lts/*' ]] || nvmrc_ok=1
    elif [[ -f "$d/wp-content/themes/$n/.nvmrc" ]]; then
        [[ "$(cat "$d/wp-content/themes/$n/.nvmrc")" = 'lts/*' ]] || nvmrc_ok=1
    fi

    if [[ "$lamp_ok" -eq 0 && "$npm_ok" -eq 0 && "$npm_vulnerabilities" -eq 0 && "$npm_audit_failed" -eq 0 && "$composer_major_updates" -eq 0 && "$composer_check_failed" -eq 0 && "$phprc_ok" -eq 0 && "$nvmrc_ok" -eq 0 && "$mod_ok" -eq 0 && "$sync_ok" -eq 0 && "$fetch_timeout" -eq 0 && "$fetch_failed" -eq 0 && "$pull_failed" -eq 0 ]]; then
        up_to_date=$((up_to_date+1))
    else
        m=''
        [[ "$lamp_ok" -eq 1 ]] && m="${m}lamp missing, "
        [[ "$lamp_ok" -eq 2 ]] && m="${m}lamp check failed, "
        [[ "$npm_ok" -eq 1 ]] && m="${m}npm, "
        [[ "$npm_ok" -eq 2 ]] && m="${m}npm check failed, "
        [[ "$npm_vulnerabilities" -gt 0 ]] && m="${m}npm vulnerabilities ($npm_vulnerabilities), "
        [[ "$npm_audit_failed" -eq 1 ]] && m="${m}npm audit failed${npm_audit_error:+ ($npm_audit_error)}, "
        [[ "$composer_major_updates" -eq 1 ]] && m="${m}composer major updates, "
        [[ "$composer_check_failed" -eq 1 ]] && m="${m}composer check failed, "
        [[ "$phprc_ok" -eq 1 ]] && m="${m}php, "
        [[ "$nvmrc_ok" -eq 1 ]] && m="${m}nvm, "
        [[ "$mod_ok" -eq 1 ]] && m="${m}modified, "
        [[ "$sync_ok" -eq 1 ]] && m="${m}behind/ahead, "
        [[ "$fetch_timeout" -eq 1 ]] && m="${m}fetch timeout, "
        [[ "$fetch_failed" -eq 1 ]] && m="${m}fetch failed, "
        [[ "$pull_failed" -eq 1 ]] && m="${m}pull failed, "
        printf "⛔ %-${max}s  [%s]\n" "$n" "${m%, }"
        if (( ${#dependency_details[@]} )); then
            printf '    ↳ %s\n' "${dependency_details[@]}"
        fi
    fi
done
printf '\n✅ %d projects are up to date.\n\n' "$up_to_date"
