#!/usr/bin/env bash
# 仅由首次安装和显式修复调用。发行包清单与授权一同审查，不运行远端安装脚本。
set -euo pipefail
umask 077
action="$1"
root="$2"
shift 2
confirmed=0
stopped=0
for option in "$@"; do
  case "$option" in
    --confirm-python-download) confirmed=1 ;;
    --writers-stopped) stopped=1 ;;
    *) echo "不支持的参数：$option" >&2; exit 2 ;;
  esac
done

# https://github.com/astral-sh/python-build-standalone/releases/tag/20261215
ao_download_python() {
  local dir="$1" platform arch triple digest archive checksum url reply
  platform="$(uname -s)"
  arch="$(uname -m)"
  case "$arch" in
    arm64) arch=aarch64 ;;
    amd64) arch=x86_64 ;;
  esac
  case "$platform" in
    Darwin) triple="$arch-apple-darwin" ;;
    Linux)
      if getconf GNU_LIBC_VERSION >/dev/null 2>&1; then
        triple="$arch-unknown-linux-gnu"
      elif [[ "$(ldd --version 2>&1 || true)" == *musl* ]]; then
        triple="$arch-unknown-linux-musl"
      else
        echo '无法识别 Linux libc，请显式指定 AGENTIC_OPS_PYTHON。' >&2
        return 2
      fi ;;
    *) triple="$arch-$platform" ;;
  esac
  case "$triple" in
    aarch64-apple-darwin) digest=608715a9847420a9928bdf8d2fb8138b85fdd688880a5f957c25513160597255 ;;
    x86_64-apple-darwin) digest=c6383b7e07bfda82bde259e716b1a66b57e794601bc883c4a60a14d5685fa995 ;;
    aarch64-unknown-linux-gnu) digest=377068f63325422b75679c9c1b3f9a73d5630ea545b289cfe4bc6b969dfd1c20 ;;
    x86_64-unknown-linux-gnu) digest=482ab7e324d42b0701f9ae88a8a86e9591b84a9a89d69e91d760796474609aad ;;
    aarch64-unknown-linux-musl) digest=0525034afb43d2d55d1b56c6b8067c3d9a56f66998d16112f9063ca44e220a4c ;;
    x86_64-unknown-linux-musl) digest=0bc65be3823c51ce2d078b2c78dde841df212459401ce25a693ae7a61e1256ce ;;
    *) echo "未提供 $triple 的预编译包，请显式指定 AGENTIC_OPS_PYTHON。" >&2; return 2 ;;
  esac
  url="https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.12.16%2B20261215-$triple-install_only_stripped.tar.gz"
  printf '未找到可复用的 Python 3.12。可从 GitHub 下载 Astral CPython 3.12.16（%s），校验 SHA-256 后安装到 %s/.local/python，不修改全局 Python。\n' "$triple" "$root" >&2
  if [[ $confirmed != 1 ]]; then
    if [[ ! -t 0 ]]; then
      echo '尚未下载。请向研发确认上述操作，获准后在原命令追加 --confirm-python-download 重试。' >&2
      return 2
    fi
    printf '确认下载并安装吗？[y/N] ' >&2
    read -r reply || reply=''
    case "$reply" in y|Y|yes|YES|是) ;; *) echo '已取消，未下载 Python。' >&2; return 2 ;; esac
  fi
  for name in curl tar; do
    command -v "$name" >/dev/null || { echo "缺少 $name，无法下载和安装 Python。" >&2; return 2; }
  done
  if ! command -v sha256sum >/dev/null && ! command -v shasum >/dev/null; then
    echo '缺少 sha256sum 或 shasum，无法核验 Python。' >&2
    return 2
  fi
  archive="$dir/cpython.tar.gz"
  echo '[AgenticOps][Python] 正在下载预编译包' >&2
  curl -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    --connect-timeout 20 --max-time 300 --retry 2 --output "$archive" "$url"
  if command -v sha256sum >/dev/null; then
    checksum="$(sha256sum < "$archive")"
  else
    checksum="$(shasum -a 256 < "$archive")"
  fi
  [[ ${checksum%% *} == "$digest" ]] || { echo 'Python SHA-256 校验失败，未解压。' >&2; return 2; }
  tar -xzf "$archive" -C "$dir"
  "$dir/python/bin/python3.12" -IB -c 'import sys, ssl, fcntl, venv, zlib
raise SystemExit(sys.version_info[:3] != (3, 12, 16))'
  echo '[AgenticOps][Python] 下载与校验完成' >&2
}

case "$action" in
  install)
    tree="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)"
    [[ ! -L "$tree/.local" && ! -e "$tree/.local/python" && ! -L "$tree/.local/python" ]] || exit 2
    mkdir -p "$tree/.local"
    scratch="$(mktemp -d "$tree/.local/.python-install.XXXXXXXX")"
    trap 'rm -rf -- "$scratch"' EXIT
    ao_download_python "$scratch"
    mv "$scratch/python" "$tree/.local/python"
    ;;
  repair)
    if [[ $stopped != 1 || ! -f "$root/.local/product.json" || -L "$root/.local" || -L "$root/.local/product.json" ||
          -L "$root/.local/venv" || -L "$root/.local/venv/product" || -L "$root/.local/python" ]]; then
      echo '请在原安装核实全部工位停写后执行 ./agenticops repair-python --writers-stopped。' >&2
      exit 2
    fi
    . "$root/bootstrap/python-bootstrap.sh"
    if python="$(ao_find_python "$root")"; then
      exec "$python" -IB "$root/bootstrap/python_runtime.py" repair --root "$root" --writers-stopped
    else
      rc=$?
      [[ $rc == 1 ]] || exit "$rc"
    fi
    scratch="$(mktemp -d "$root/.local/.python-repair.XXXXXXXX")"
    trap 'rm -rf -- "$scratch"' EXIT
    ao_download_python "$scratch"
    "$scratch/python/bin/python3.12" -IB "$root/bootstrap/python_runtime.py" repair --root "$root" --writers-stopped --downloaded
    ;;
  *) exit 2 ;;
esac
