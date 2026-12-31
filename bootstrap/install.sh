#!/usr/bin/env bash
set -euo pipefail

install_root="${AGENTIC_OPS_HOME:-$HOME/.agentic-ops}"
confirm_python=0
repository="git@github.com:tapstate/agentic-ops.git"
branch="main"
source_pool="$HOME/.agentic-ops-repos"

usage() {
  printf '用法：install.sh [--install-home <目录>] [--repository <Git URL>] [--branch <分支>] [--source-pool <目录>] [--confirm-python-download]\n'
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --install-home)
      test "$#" -ge 2 || { usage >&2; exit 2; }
      install_root="$2"
      shift 2
      ;;
    --repository)
      test "$#" -ge 2 || { usage >&2; exit 2; }
      repository="$2"
      shift 2
      ;;
    --branch)
      test "$#" -ge 2 || { usage >&2; exit 2; }
      branch="$2"
      shift 2
      ;;
    --source-pool)
      test "$#" -ge 2 || { usage >&2; exit 2; }
      source_pool="$2"
      shift 2
      ;;
    --confirm-python-download)
      confirm_python=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      printf '[AgenticOps][安装][失败] 未知参数：%s（退出码=2）\n' "$1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

ao_stage="检查安装条件"
trap 'ao_status=$?; printf "[AgenticOps][安装][失败] %s（退出码=%s）\n" "$ao_stage" "$ao_status" >&2; exit "$ao_status"' ERR
printf '[AgenticOps][安装][进行] %s\n' "$ao_stage" >&2

command -v git >/dev/null || { echo '安装需要 Git。' >&2; exit 2; }
[[ -n $install_root ]] || { echo '安装目录不能为空。' >&2; exit 2; }
install_root="${install_root%/}"
if [[ -z $install_root || -e $install_root || -L $install_root ]]; then
  printf '[AgenticOps][安装][失败] 安装目录已存在：%s。已安装时请用 agenticops update，环境损坏时请核实后使用 repair-python。其它目录请保留并更换安装位置。\n' "$install_root" >&2
  exit 2
fi
# 同一父目录内准备受信版本。取消或校验失败时只移除本次临时副本。
parent="$(dirname -- "$install_root")"
mkdir -p -- "$parent"
parent="$(CDPATH= cd -- "$parent" && pwd -P)"
destination="$parent/$(basename -- "$install_root")"
scratch="$(mktemp -d "$parent/.agenticops-install.XXXXXXXX")"
trap 'rm -rf -- "$scratch"' EXIT
install_root="$scratch/product"

ao_stage="下载产品（分支=${branch}）"
printf '[AgenticOps][安装][进行] %s\n' "$ao_stage" >&2
# 部分克隆依赖显式材料准备：安装检出会下载当前文件，后续 update 先补对象再本地核验。
# 不得在通用 Git 核验中取消 GIT_NO_LAZY_FETCH 来补偿安装生命周期的准备缺项。
# 环境禁止隐式补对象时，下载该产品分支的完整对象，保留历史用于更新与回退。
filter=--filter=blob:none
case "${GIT_NO_LAZY_FETCH:-0}" in
  0|false|no|off) ;;
  *) filter="" ;;
esac
git clone --quiet ${filter:+"$filter"} --no-checkout --branch "$branch" --single-branch \
  "$repository" "$install_root"
ao_stage="检出产品文件"
printf '[AgenticOps][安装][进行] %s\n' "$ao_stage" >&2
git -C "$install_root" -c promisor.quiet=true sparse-checkout init --cone
# 此脚本支持通过 stdin 单独执行，不能依赖调用者目录中的辅助文件。
install_paths=(adapters bootstrap contracts docs gate policies projects workflow)
shared_entry="$(git -C "$install_root" ls-tree HEAD -- skills/shared)"
if [ -n "$shared_entry" ]; then
  case "$shared_entry" in
    '040000 tree '*) install_paths+=(skills/shared) ;;
    *) printf '[AgenticOps][安装][失败] 目标共享 Skill 根不是目录，拒绝安装（退出码=2）\n' >&2; exit 2 ;;
  esac
fi
git -C "$install_root" -c promisor.quiet=true sparse-checkout set "${install_paths[@]}"
git -C "$install_root" -c promisor.quiet=true checkout --quiet "$branch"

ao_stage="准备 Python 3.12"
# 只用检出提交中的辅助脚本，不载入调用方工作目录的脚本或环境。
if [[ ! -f "$install_root/bootstrap/python-bootstrap.sh" ]]; then
  echo '目标提交尚未支持独立 Python 引导，请使用该版本自己的安装脚本。' >&2
  exit 2
fi
. "$install_root/bootstrap/python-bootstrap.sh"
if install_python="$(ao_find_python "$install_root")"; then
  printf '[AgenticOps][Python] 复用 %s\n' "$install_python" >&2
else
  rc=$?
  [[ $rc == 1 ]] || exit "$rc"
  if [[ $confirm_python == 1 ]]; then set -- --confirm-python-download; fi
  bash "$install_root/bootstrap/python-download.sh" install "$destination" "$@"
  install_python="$install_root/.local/python/bin/python3.12"
fi

python3() { "$install_python" -I "$@"; }

ao_stage="保存安装配置"
printf '[AgenticOps][安装][进行] %s\n' "$ao_stage" >&2
current_ref="$(git -C "$install_root" rev-parse HEAD)"
source_pool="$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).expanduser().resolve())' "$source_pool")"
python3 "$install_root/bootstrap/product_state.py" \
  --product-root "$install_root" write \
  --mode installed --repository "$repository" --branch "$branch" \
  --current-ref "$current_ref" --source-pool "$source_pool"
python3 "$install_root/bootstrap/station_registry.py" \
  --product-root "$install_root" initialize

# 保留其它进程先创建的目录；虚拟环境在最终位置生成，不能移动已写入绝对路径的环境。
"$install_python" -IB -c 'import os,sys
src,dst=sys.argv[1:]
os.mkdir(dst, 0o700)
os.rename(src,dst)' "$install_root" "$destination"
if [[ $install_python == "$install_root/.local/python/bin/python3.12" ]]; then
  install_python="$destination/.local/python/bin/python3.12"
fi
install_root="$destination"
ao_stage="创建产品环境（中断后可用安装目录的 ./agenticops repair-python --writers-stopped 恢复）"
python3 "$install_root/bootstrap/python_runtime.py" prepare --root "$install_root" >/dev/null

printf '[AgenticOps][安装][完成] 产品已安装\n'
printf '  安装目录：%s\n' "$install_root"
printf '  安装通道：%s\n' "$branch"
printf '  产品提交：%s\n' "$current_ref"
printf '  源码池：%s\n' "$source_pool"
printf '  下一步：用 Agent 打开上面的安装目录，说“帮我初始化并打开项目”。\n'
printf '  确认位置后，在项目目录按问题新建会话，无需先选工位。\n'
for profile in "$install_root"/projects/*/profile.json; do
  [ -f "$profile" ] || continue
  project_dir="${profile%/*}"
  project="${project_dir##*/}"
  [[ "$project" =~ ^[a-z][a-z0-9-]*$ ]] || continue
  printf '  也可在终端打开 %s：%q project open --project %s\n' "$project" "$install_root/agenticops" "$project"
done
