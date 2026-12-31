#!/usr/bin/env bash
# 首个 Python 进程之前的选择。首次安装、产品 Shell 和显式修复共用，不激活环境。
ao_usable_python() {
  "$1" -IB -c 'import sys, venv, fcntl, ssl, zlib
raise SystemExit(sys.version_info[:2] != (3, 12))' </dev/null >/dev/null 2>&1
}

ao_find_python() {
  local root="$1" candidate name
  if [[ -n ${AGENTIC_OPS_PYTHON:-} ]]; then
    ao_usable_python "$AGENTIC_OPS_PYTHON" || {
      echo 'AGENTIC_OPS_PYTHON 不可用，需要 Python 3.12.x。请修正显式配置。' >&2
      return 2
    }
    printf '%s\n' "$AGENTIC_OPS_PYTHON"
    return
  fi
  for candidate in "$root/.local/venv/product/bin/python" "$root/.local/python/bin/python3.12" \
                   "$root/.local/venv/internal/bin/python"; do
    if [[ -x $candidate ]] && ao_usable_python "$candidate"; then
      printf '%s\n' "$candidate"
      return
    fi
  done
  for name in python3.12 python3; do
    candidate="$(command -v "$name" || true)"
    if [[ -n $candidate ]] && ao_usable_python "$candidate"; then
      printf '%s\n' "$candidate"
      return
    fi
  done
  if command -v uv >/dev/null 2>&1 &&
     candidate="$(UV_OFFLINE=1 UV_NO_CACHE=1 uv python find --no-python-downloads 3.12 </dev/null 2>/dev/null)" &&
     ao_usable_python "$candidate"; then
    printf '%s\n' "$candidate"
    return
  fi
  for candidate in "$HOME/.local/bin/python3.12" "${UV_PYTHON_INSTALL_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/uv/python}"/cpython-3.12*-*/bin/python3.12 \
                   "${PYENV_ROOT:-$HOME/.pyenv}"/versions/3.12.*/bin/python3.12 \
                   /opt/homebrew/opt/python@3.12/bin/python3.12 /usr/local/opt/python@3.12/bin/python3.12; do
    if [[ -x $candidate ]] && ao_usable_python "$candidate"; then
      printf '%s\n' "$candidate"
      return
    fi
  done
  return 1
}

ao_python_entry() {
  local script="$1" root="$2" python
  shift 2
  if [[ $script == "$root/agenticops" && ${1:-} == repair-python ]]; then
    shift
    exec bash "$root/bootstrap/python-download.sh" repair "$root" "$@"
  fi
  # 旧安装可能只有 product.json，允许使用本机 3.12 进入升级，由既有升级流程创建环境。
  # 已存在但损坏的环境则需要显式修复，不能在工位仍有写入时直接更换。
  if [[ -z ${AGENTIC_OPS_PYTHON:-} && -d $root/.local/venv/product && $script != "$root/bootstrap/setup.sh" && ${1:-} != setup ]]; then
    python="$root/.local/venv/product/bin/python"
    if [[ ! -x $python || ! -f $root/.local/venv/product/pyvenv.cfg ]] || ! ao_usable_python "$python"; then
      echo 'AgenticOps 产品 Python 已损坏。请核实全部工位停写后从安装目录执行 ./agenticops repair-python --writers-stopped。' >&2
      return 2
    fi
  elif ! python="$(ao_find_python "$root")"; then
    echo '缺少可用的 Python 3.12.x。安装目录请核实全部工位停写后执行 ./agenticops repair-python --writers-stopped，源码请准备 3.12。' >&2
    return 2
  fi
  exec "$python" -IB -c 'import sys
from pathlib import Path
p=Path(sys.argv[1]).resolve()
loader=Path(sys.argv[2])/"bootstrap/product_access.py"
source=loader.read_bytes()
ns={"__file__":str(loader),"_AO_LOADER_SOURCE":source}
exec(compile(source,str(loader),"exec"),ns)
raise SystemExit(ns["shell_entry"](str(p),sys.argv[3:]))' "$script" "$root" "$@"
}
