#!/usr/bin/env bash
# Fresh checkout only. Keep a configured instance and its credentials intact.
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")/.."
root="$(pwd -P)"
[[ "$(uname -sm)" == 'Linux x86_64' ]] || { echo 'Linux x86-64 required' >&2; exit 2; }
for directory in runtime wanyi/.venv scarpy_web/run scarpy_web/data; do
  if [[ -e "$directory" || -L "$directory" ]]; then
    echo "Existing $directory. Install into a clean checkout instead." >&2
    exit 2
  fi
done
conda_bin="${CONDA_EXE:-conda}"
command -v "$conda_bin" >/dev/null || { echo 'Install Miniforge / conda first.' >&2; exit 2; }
command -v uv >/dev/null || { echo 'Install uv first.' >&2; exit 2; }
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1 UV_LINK_MODE=copy UV_NO_CONFIG=1 UV_PYTHON_DOWNLOADS=never
unset PYTHONPATH PYTHONHOME VIRTUAL_ENV
mkdir -p runtime/{home,tmp}
for name in main bili-media; do
  "$conda_bin" create -y --copy -p "$root/runtime/$name" --file "$root/requirements/$name-linux-64.lock"
done
py="$root/runtime/main/bin/python"
uv pip install --python "$py" --no-deps -r requirements/requirements.txt
uv pip check --python "$py"
uv pip install --python "$py" --target runtime/youtube/packages --no-deps -r requirements/youtube.txt
uv pip install --python "$py" --target runtime/browser/python --no-deps -r requirements/bilibili.txt
UV_PROJECT_ENVIRONMENT="$root/wanyi/.venv" uv sync --project wanyi/wanyi-watermark-master \
  --locked --no-dev --no-editable --python "$py"
uv pip check --python "$root/wanyi/.venv/bin/python"
"$py" -I -B scripts/fetch_tools.py
./scarpy_web/bin/workbench init
"$py" -I -B scripts/check_runtime.py
echo "Installed. Start with ./scarpy_web/bin/workbench start"
