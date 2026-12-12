#!/usr/bin/env bash
set -euo pipefail
shopt -s nullglob dotglob

repository='https://github.com/emmmmmzoz/Subagent-Cockpit-Gemini-Codex-DSH.git'
target_dir="$HOME/.gemini/config/plugins/subagent-cockpit"
rebuild_ui=false

usage() {
    echo 'Usage: bash install.sh [--target DIR] [--rebuild-ui]'
}

while (( $# )); do
    case "$1" in
        --target)
            if (( $# < 2 )) || [[ -z "$2" || "$2" == --* ]]; then
                echo '--target requires a directory.' >&2
                exit 2
            fi
            target_dir=$2
            shift 2
            ;;
        --rebuild-ui) rebuild_ui=true; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done

# Copy the runtime, bundled skills, and UI build inputs from the working tree.
copy_entry() {
    local source=$1 destination=$2 child
    case "${source##*/}" in
        .git|.venv|venv|telemetry|node_modules|__pycache__|.env|.env.*|*.py[cod]|*\$py.class|*.bak|*.log|.DS_Store|Thumbs.db) return 0 ;;
    esac
    if [[ "$source" == "$target_dir" || -L "$source" ]]; then
        return 0
    fi
    if [[ -d "$source" ]]; then
        mkdir -p -- "$destination"
        for child in "$source"/*; do
            copy_entry "$child" "$destination/${child##*/}"
        done
    elif [[ -f "$source" ]]; then
        cp -p -- "$source" "$destination"
    fi
}

supported_python() {
    "$1" -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1
}

python_cmd=''
for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1 && supported_python "$candidate"; then
        python_cmd=$candidate
        break
    fi
done
if [[ -z "$python_cmd" ]]; then
    echo 'Python 3.10 or later is required.' >&2
    exit 1
fi

script_path=${BASH_SOURCE[0]:-}
source_dir=''
if [[ -f "$script_path" ]]; then
    source_dir=$(cd -P -- "$(dirname -- "$script_path")" && pwd -P)
fi

mkdir -p -- "$target_dir"
target_dir=$(cd -P -- "$target_dir" && pwd -P)
if [[ -n "$source_dir" && -f "$source_dir/plugin.json" && -f "$source_dir/server.py" ]]; then
    if [[ "$source_dir" != "$target_dir" ]]; then
        for entry in "$source_dir"/*.py "$source_dir"/{plugin.json,mcp_config.json,mcp_config.example.json,requirements.txt,install.sh,install.ps1,README.md,LICENSE,.gitignore,assets,engines,skills}; do
            copy_entry "$entry" "$target_dir/${entry##*/}"
        done
        mkdir -p -- "$target_dir/extension"
        for entry in "$source_dir/extension"/{package.json,package-lock.json,build.mjs,src,dist}; do
            copy_entry "$entry" "$target_dir/extension/${entry##*/}"
        done
    fi
else
    git clone -- "$repository" "$target_dir"
fi

if [[ ! -f "$target_dir/requirements.txt" ]]; then
    echo 'Missing requirements.txt in the plugin directory.' >&2
    exit 1
fi

venv="$target_dir/.venv"
venv_python="$venv/bin/python"
if ! "$venv_python" -c 'import sys; sys.exit(sys.version_info < (3, 10) or sys.prefix == sys.base_prefix)' >/dev/null 2>&1; then
    "$python_cmd" -m venv "$venv"
fi
"$venv_python" -m pip --require-virtualenv install --quiet --upgrade pip
"$venv_python" -m pip --require-virtualenv install --quiet -r "$target_dir/requirements.txt"

cockpit_html="$target_dir/extension/dist/cockpit.html"
ui_ok=true
if [[ "$rebuild_ui" == true || ! -s "$cockpit_html" ]]; then
    if ! command -v npm >/dev/null 2>&1; then
        echo 'The Cockpit UI build requires npm. Install Node.js or use a release with a prebuilt cockpit.html.' >&2
        ui_ok=false
    elif ! (cd -- "$target_dir/extension" && npm install && npm run build); then
        echo 'Cockpit UI build failed.' >&2
        ui_ok=false
    fi
fi

echo
echo 'Doctor / Health Check'
status=0
if "$venv_python" -c 'import mcp, sys; sys.exit(sys.prefix == sys.base_prefix)' >/dev/null 2>&1; then
    echo '[OK] .venv and import mcp'
else
    echo '[FAIL] .venv or import mcp'
    status=1
fi
for config in plugin.json mcp_config.json; do
    if "$venv_python" -m json.tool "$target_dir/$config" >/dev/null 2>&1; then
        echo "[OK] $config"
    else
        echo "[FAIL] $config is missing or contains invalid JSON"
        status=1
    fi
done
if [[ -f "$target_dir/launcher.py" ]]; then
    echo '[OK] launcher.py'
else
    echo '[FAIL] launcher.py is required by mcp_config.json'
    status=1
fi
if [[ "$ui_ok" == true && -s "$cockpit_html" ]]; then
    echo '[OK] extension/dist/cockpit.html'
else
    echo '[FAIL] Cockpit UI is missing or its rebuild failed'
    status=1
fi
if [[ ! -f "$target_dir/assets/logo.svg" ]]; then
    echo '[WARN] assets/logo.svg referenced by plugin.json is missing'
fi
if ! supported_python python; then
    echo '[WARN] Antigravity needs Python 3.10+ available as python on its PATH'
fi
for cli in codex dsh; do
    if command -v "$cli" >/dev/null 2>&1; then
        echo "[OK] $cli CLI"
    else
        echo "[WARN] $cli CLI is not on PATH"
    fi
done
echo 'Enable or refresh Subagent Cockpit in Antigravity Customizations. The MCP configuration and skill are bundled.'
exit "$status"
