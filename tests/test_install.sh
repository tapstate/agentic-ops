#!/usr/bin/env bash
set -euo pipefail

# 独立测试进程共享一个明确的测试会话；并发用例自行更换或清除。
export AGENTICOPS_EXECUTION_ID=0123456789abcdef0123456789abcdef

repo_root="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)"
. "$repo_root/internal/python-environment.sh"
test_root="$(mktemp -d)"
test_root="$(cd "$test_root" && pwd -P)"
trap 'chmod -R u+w "$test_root" 2>/dev/null || true; rm -rf "$test_root"' EXIT
test_home="$test_root/home"
mkdir -p "$test_home"
export HOME="$test_home"

# 代码验证绑定调用此脚本时的检出；安装 fixture 则允许使用任意受控分支，
# 避免把发布主线当作唯一验证对象。
tested_ref="$(git -C "$repo_root" rev-parse HEAD)"
tested_branch="$(git -C "$repo_root" branch --show-current || true)"
source_branch="develop"
install_branch="${AGENTICOPS_TEST_INSTALL_BRANCH:-acceptance-under-test}"
git check-ref-format --branch "$install_branch" >/dev/null
test "$install_branch" != "$source_branch" || {
  printf '安装 fixture 分支不能与源码维护分支相同：%s\n' "$install_branch" >&2
  exit 2
}

file_digest() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  else
    sha256sum "$1" | awk '{print $1}'
  fi
}

source_repo="$test_root/source"
install_root="$test_root/install"
custom_source_pool="$test_root/source-pool"
maintainer_root="$test_root/maintainer"
station="$test_root/project-station"

mkdir -p "$source_repo"
git -C "$source_repo" init -q -b "$install_branch"
git -C "$source_repo" config user.email agentic-ops-test@example.test
git -C "$source_repo" config user.name "AgenticOps Test"
for product_dir in adapters bootstrap contracts docs gate policies projects skills workflow; do
  cp -R "$repo_root/$product_dir" "$source_repo/$product_dir"
done
cp -R "$repo_root/internal" "$source_repo/internal"
rm -rf "$source_repo/internal/.local" "$source_repo/internal/.venv" \
  "$source_repo/internal/__pycache__" "$source_repo/internal/story_gate/__pycache__"
cp -R "$repo_root/.githooks" "$source_repo/.githooks"
cp "$repo_root/.agentic-ops-source" "$source_repo/.agentic-ops-source"
cp "$repo_root/.gitignore" "$source_repo/.gitignore"
mkdir -p "$source_repo/adapters/agents/test-agent/templates"
cat > "$source_repo/adapters/agents/test-agent/manifest.json" <<'JSON'
{
  "schema_version": 3,
  "name": "test-agent",
  "adapter_version": 1,
  "artifacts": [{"template": "adapters/agents/test-agent/templates/settings.json", "target": ".test-agent/settings.json"}],
  "launch": {"mode": "command", "command": "test-agent-cli", "message": "测试 Agent 已接线。"},
  "skill_target": null
}
JSON
printf '%s\n' '{"instruction_root":"__AGENTIC_OPS_HOME__","project":"__AGENTIC_OPS_PROJECT__"}' \
  > "$source_repo/adapters/agents/test-agent/templates/settings.json"
cp "$repo_root/agenticops" "$source_repo/agenticops"
chmod +x "$source_repo/agenticops"
git -C "$source_repo" add .agentic-ops-source .gitignore .githooks agenticops adapters bootstrap \
  contracts docs gate policies projects skills workflow internal
git -C "$source_repo" commit -qm "initial"
git -C "$source_repo" branch "$source_branch"

git clone -q "$source_repo" "$maintainer_root"
setup_bin="$test_root/setup-bin"
mkdir -p "$setup_bin"
printf '%s\n' \
  '#!/usr/bin/env bash' \
  'set -eu' \
  'test "$1" = sync' \
  'mkdir -p "$UV_PROJECT_ENVIRONMENT"' \
  > "$setup_bin/uv"
chmod +x "$setup_bin/uv"
printf '%s' 'fixture-local-only' > "$maintainer_root/.git/info/exclude"
PATH="$setup_bin:$PATH" "$maintainer_root/agenticops" setup >/dev/null
git -C "$maintainer_root" check-ignore --no-index fixture-local-only >/dev/null
"$maintainer_root/agenticops" --help | grep -F '安装目录：默认 ~/.agentic-ops' >/dev/null
"$maintainer_root/agenticops" --help | grep -F '项目目录：project open 确认位置，每个问题开独立会话' >/dev/null
"$maintainer_root/agenticops" --help | grep -F '工位：按票自动选择和准备独立工作目录' >/dev/null
test "$(git -C "$maintainer_root" branch --show-current)" = develop
clean_version="$(python3 "$maintainer_root/bootstrap/product_version.py" --product-root "$maintainer_root")"
test "$(cd "$test_root" && "$maintainer_root/agenticops" version)" = "$clean_version"
touch "$maintainer_root/version-dirty-fixture"
test "$("$maintainer_root/agenticops" version)" = "$clean_version-dirty"
if python3 "$maintainer_root/bootstrap/product_version.py" --product-root "$maintainer_root" >/dev/null 2>&1; then
  printf '脏产品版本不应通过严格版本校验\n' >&2
  exit 1
fi
rm "$maintainer_root/version-dirty-fixture"
if "$maintainer_root/agenticops" version unexpected >/dev/null 2>&1; then
  exit 1
fi
if "$maintainer_root/agenticops" station version >/dev/null 2>&1; then
  exit 1
fi
test -d "$maintainer_root/.local/venv/internal"
test -f "$maintainer_root/.local/stations.json"
grep -F '"stations": []' "$maintainer_root/.local/stations.json" >/dev/null
test "$(python3 "$maintainer_root/bootstrap/product_state.py" --product-root "$maintainer_root" read --field mode)" = source
test "$(python3 "$maintainer_root/bootstrap/product_state.py" --product-root "$maintainer_root" read --field tracking_branch)" = develop
test "$(python3 "$maintainer_root/bootstrap/product_state.py" --product-root "$maintainer_root" read --field source_pool)" = "$HOME/.agentic-ops-repos"
maintainer_source_pool="$test_root/maintainer-source-pool"
PATH="$setup_bin:$PATH" "$maintainer_root/agenticops" setup --source-pool "$maintainer_source_pool" >/dev/null
test "$(python3 "$maintainer_root/bootstrap/product_state.py" --product-root "$maintainer_root" read --field source_pool)" = "$maintainer_source_pool"
test "$(python3 "$maintainer_root/bootstrap/product_version.py" --product-root "$maintainer_root")" = \
  "develop-untagged-1-$(git -C "$maintainer_root" rev-parse --short=8 HEAD)"
test -x "$(git -C "$maintainer_root" config --get core.hooksPath)/pre-commit"
test -f "$maintainer_root/.local/maintenance-skill-wiring.json"
for agent_skill_root in .agents/skills .claude/skills; do
  for maintenance_skill in ao-test-takeover ao-ws-init ao-review-change; do
    skill_link="$maintainer_root/$agent_skill_root/$maintenance_skill"
    test -L "$skill_link"
    git -C "$maintainer_root" check-ignore --no-index "$agent_skill_root/$maintenance_skill" >/dev/null
    test "$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve())' "$skill_link")" = \
      "$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve())' \
        "$maintainer_root/skills/$maintenance_skill")"
  done
done
for agent_skill_root in .agents/skills .claude/skills; do
  for shared_skill in ao-requirement ao-task-resume ao-feedback ao-dbforge; do
    test -L "$maintainer_root/$agent_skill_root/$shared_skill"
    test "$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve())' "$maintainer_root/$agent_skill_root/$shared_skill")" = "$maintainer_root/skills/shared/$shared_skill"
  done
done
exclude_before="$(file_digest "$maintainer_root/.git/info/exclude")"
python3 "$maintainer_root/bootstrap/skill_wiring.py" --product-root "$maintainer_root" --refresh >/dev/null
test "$(file_digest "$maintainer_root/.git/info/exclude")" = "$exclude_before"
foreign_repository="$test_root/business-repository"
git init -q "$foreign_repository"
printf '%s\n' 'business-owned' > "$foreign_repository/.git/info/exclude"
foreign_exclude_before="$(file_digest "$foreign_repository/.git/info/exclude")"
GIT_DIR="$foreign_repository/.git" GIT_WORK_TREE="$foreign_repository" \
  python3 "$maintainer_root/bootstrap/skill_wiring.py" --product-root "$maintainer_root" --refresh >/dev/null
test "$(file_digest "$foreign_repository/.git/info/exclude")" = "$foreign_exclude_before"
test "$(file_digest "$maintainer_root/.git/info/exclude")" = "$exclude_before"
GIT_CONFIG_COUNT=invalid \
  python3 "$maintainer_root/bootstrap/skill_wiring.py" --product-root "$maintainer_root" --refresh >/dev/null
test "$(file_digest "$maintainer_root/.git/info/exclude")" = "$exclude_before"
"$maintainer_root/agenticops" station doctor --station "$maintainer_root" >/dev/null
rm "$maintainer_root/.agents/skills/ao-ws-init"
if "$maintainer_root/agenticops" station doctor --station "$maintainer_root" >/dev/null 2>&1; then
  printf '维护 Skill 链接漂移未被 doctor 发现\n' >&2
  exit 1
fi
PATH="$setup_bin:$PATH" "$maintainer_root/agenticops" update >/dev/null
test -L "$maintainer_root/.agents/skills/ao-ws-init"
rm "$maintainer_root/.agents/skills/ao-ws-init"
printf 'project owned\n' > "$maintainer_root/.agents/skills/ao-ws-init"
if python3 "$maintainer_root/bootstrap/skill_wiring.py" \
    --product-root "$maintainer_root" --refresh >/dev/null 2>&1; then
  printf '维护 Skill 接线覆盖了已有普通文件\n' >&2
  exit 1
fi
grep -Fx 'project owned' "$maintainer_root/.agents/skills/ao-ws-init" >/dev/null
rm "$maintainer_root/.agents/skills/ao-ws-init"
python3 "$maintainer_root/bootstrap/skill_wiring.py" \
  --product-root "$maintainer_root" --refresh >/dev/null
source_station="$test_root/source-station"
if "$maintainer_root/agenticops" station init --station "$source_station" \
  --project tapdata --agent test-agent > "$test_root/source-station-init-output" 2>&1; then
  printf '产品源码目录被错误绑定为业务工位 Product Root\n' >&2
  exit 1
fi
grep -F '不能作为业务工位 Product Root' "$test_root/source-station-init-output" >/dev/null
test ! -e "$source_station/.agenticops"

git -C "$source_repo" switch -q "$source_branch"
printf 'source update\n' > "$source_repo/SOURCE-NEXT"
mkdir -p "$source_repo/skills/fixture-maintenance"
printf '%s\n' \
  '---' \
  'name: fixture-maintenance' \
  'description: 测试维护 Skill 生命周期接线。' \
  '---' \
  '' \
  '# Fixture maintenance' \
  > "$source_repo/skills/fixture-maintenance/SKILL.md"
git -C "$source_repo" add SOURCE-NEXT skills/fixture-maintenance/SKILL.md
git -C "$source_repo" commit -qm "source next"
source_update_output="$test_root/source-update-output"
source_update_error="$test_root/source-update-error"
PATH="$setup_bin:$PATH" "$maintainer_root/agenticops" update > "$source_update_output" 2> "$source_update_error"
test -f "$maintainer_root/SOURCE-NEXT"
grep -F '产品源码已更新' "$source_update_output" >/dev/null
test "$(python3 "$maintainer_root/bootstrap/product_state.py" --product-root "$maintainer_root" read --field current_ref)" = \
  "$(git -C "$maintainer_root" rev-parse HEAD)"
test -L "$maintainer_root/.agents/skills/fixture-maintenance"
test -L "$maintainer_root/.claude/skills/fixture-maintenance"

git -C "$source_repo" rm -qr skills/fixture-maintenance
git -C "$source_repo" commit -qm "remove maintenance skill"
PATH="$setup_bin:$PATH" "$maintainer_root/agenticops" update > "$source_update_output" 2> "$source_update_error"
test ! -e "$maintainer_root/.agents/skills/fixture-maintenance"
test ! -e "$maintainer_root/.claude/skills/fixture-maintenance"

git -C "$maintainer_root" config user.email agentic-ops-test@example.test
git -C "$maintainer_root" config user.name "AgenticOps Test"
printf 'local ahead\n' > "$maintainer_root/LOCAL-AHEAD"
git -C "$maintainer_root" add LOCAL-AHEAD
local_parent="$(git -C "$maintainer_root" rev-parse HEAD)"
local_tree="$(git -C "$maintainer_root" write-tree)"
local_commit="$(printf 'local ahead\n' | git -C "$maintainer_root" commit-tree "$local_tree" -p "$local_parent")"
git -C "$maintainer_root" update-ref refs/heads/develop "$local_commit" "$local_parent"
PATH="$setup_bin:$PATH" "$maintainer_root/agenticops" update > "$source_update_output" 2> "$source_update_error"
grep -F '[AgenticOps][更新][警告] 维护分支本地领先 1 个提交；update 不会自动推送' "$source_update_error" >/dev/null
mkdir "$maintainer_root/.local/lifecycle.lock"
printf '%s\n' "$$" > "$maintainer_root/.local/lifecycle.lock/owner"
printf 'test\n' > "$maintainer_root/.local/lifecycle.lock/operation"
if PATH="$setup_bin:$PATH" "$maintainer_root/agenticops" update >/dev/null 2>&1; then
  printf '产品源码目录并发生命周期更新未被拒绝\n' >&2
  exit 1
fi
rm -f "$maintainer_root/.local/lifecycle.lock/owner" \
  "$maintainer_root/.local/lifecycle.lock/operation"
rmdir "$maintainer_root/.local/lifecycle.lock"
git -C "$maintainer_root" switch -qc feature/update-boundary
if PATH="$setup_bin:$PATH" "$maintainer_root/agenticops" update >/dev/null 2>&1; then
  printf '产品源码目录在非跟踪分支执行了 update\n' >&2
  exit 1
fi
git -C "$maintainer_root" switch -q develop
printf '\n# dirty\n' >> "$maintainer_root/agenticops"
if PATH="$setup_bin:$PATH" "$maintainer_root/agenticops" update >/dev/null 2>&1; then
  printf '产品源码目录有未提交修改时执行了 update\n' >&2
  exit 1
fi
git -C "$maintainer_root" checkout -q -- agenticops
git -C "$source_repo" switch -q "$install_branch"

# 下载失败保留底层诊断与退出码，不能输出安装完成。
install_fail_bin="$test_root/install-fail-bin"
mkdir -p "$install_fail_bin"
cat > "$install_fail_bin/git" <<'SH'
#!/usr/bin/env bash
printf 'fatal: fixture download denied\n' >&2
exit 37
SH
chmod +x "$install_fail_bin/git"
install_fail_status=0
PATH="$install_fail_bin:$PATH" bash "$repo_root/bootstrap/install.sh" \
  --install-home "$test_root/failed-install" \
  > "$test_root/install-failure.out" 2> "$test_root/install-failure.err" || install_fail_status=$?
test "$install_fail_status" -eq 37
grep -F 'fatal: fixture download denied' "$test_root/install-failure.err" >/dev/null
grep -F '[AgenticOps][安装][失败] 下载产品（分支=main）（退出码=37）' "$test_root/install-failure.err" >/dev/null
test ! -s "$test_root/install-failure.out"

# 与 gh 一键安装一致：仅向 Bash 传脚本文本，从源码目录之外运行。
# 同名本地辅助脚本不能被执行。
installer_cwd="$test_root/installer-cwd"
mkdir -p "$installer_cwd"
printf '%s\n' 'exit 99' > "$installer_cwd/lifecycle-common.sh"
(
  cd "$installer_cwd"
  cat "$repo_root/bootstrap/install.sh" | bash -s -- \
    --install-home "$install_root" --repository "$source_repo" --branch "$install_branch" \
    --source-pool "$custom_source_pool"
) > "$test_root/install.out" 2> "$test_root/install.err"

test "$(grep -Fc '[AgenticOps][安装][完成]' "$test_root/install.out")" -eq 1
grep -F 'project open --project tapdata' "$test_root/install.out" >/dev/null
grep -F '用 Agent 打开上面的安装目录' "$test_root/install.out" >/dev/null
grep -F '无需先选工位' "$test_root/install.out" >/dev/null
grep -F '[AgenticOps][安装][进行] 下载产品' "$test_root/install.err" >/dev/null
if grep -E 'Cloning into|Already on|up to date|\[进行\]' "$test_root/install.out"; then
  printf '安装摘要混入底层进度\n' >&2
  exit 1
fi

test -f "$install_root/contracts/gate-request.schema.json"
test -f "$install_root/gate/runner.py"
test -f "$install_root/policies/defect-repair-strategies.json"
test -f "$install_root/workflow/repair_strategy.py"
test -f "$install_root/workflow/pr_body.py"
test -f "$install_root/docs/usage/quality-checkpoints.md"
test -f "$install_root/docs/usage/task-authorization.md"
test -f "$install_root/docs/architecture/single-task-station.md"
python3 "$install_root/workflow/pr_body.py" --help >/dev/null
test -x "$install_root/agenticops"
test -f "$maintainer_root/skills/ao-test-takeover/SKILL.md"
test -f "$maintainer_root/skills/ao-ws-init/SKILL.md"
test -f "$maintainer_root/skills/ao-review-change/SKILL.md"
test -f "$install_root/skills/shared/ao-requirement/SKILL.md"
test -f "$install_root/skills/shared/ao-task-resume/SKILL.md"
test -f "$install_root/skills/shared/ao-feedback/SKILL.md"
test -f "$install_root/skills/shared/ao-dbforge/SKILL.md"
test -f "$install_root/skills/shared/ao-dbforge/scripts/dbforge.py"
test -f "$install_root/docs/usage/problem-feedback.md"
test ! -e "$install_root/skills/ao-review-change"
test ! -e "$install_root/skills/ao-test-takeover"
test ! -e "$install_root/skills/ao-ws-init"
test ! -e "$install_root/.local/maintenance-skill-wiring.json"
test ! -e "$install_root/.agents/skills/ao-test-takeover"
test ! -e "$install_root/.claude/skills/ao-test-takeover"
test ! -e "$install_root/internal"
test -f "$install_root/.local/product.json"
test -f "$install_root/.local/stations.json"
grep -F '"stations": []' "$install_root/.local/stations.json" >/dev/null
test ! -e "$install_root/.local/repository-pool.json"
test "$(python3 "$install_root/bootstrap/product_state.py" --product-root "$install_root" read --field tracking_branch)" = "$install_branch"
test "$(python3 "$install_root/bootstrap/product_state.py" --product-root "$install_root" read --field source_pool)" = "$custom_source_pool"
test "$(python3 "$install_root/bootstrap/product_version.py" --product-root "$install_root")" = \
  "$install_branch-untagged-1-$(git -C "$install_root" rev-parse --short=8 HEAD)"
if PATH="$setup_bin:$PATH" "$install_root/agenticops" setup >/dev/null 2>&1; then
  printf '安装产品根目录被错误切换为源码维护模式\n' >&2
  exit 1
fi
if "$install_root/agenticops" station init --project tapdata --station "$install_root" >/dev/null 2>&1; then
  printf '产品根目录被错误初始化为项目工位\n' >&2
  exit 1
fi

collision_station="$test_root/collision-station"
mkdir -p "$collision_station"
printf 'project owned\n' > "$collision_station/AGENTS.md"
if "$install_root/agenticops" station init --project tapdata --station "$collision_station" >/dev/null 2>&1; then
  printf '工作目录初始化覆盖了项目自有 AGENTS.md\n' >&2
  exit 1
fi
grep -Fx 'project owned' "$collision_station/AGENTS.md" >/dev/null
test ! -e "$collision_station/.agenticops"

# init 必须在任何写入前拒绝中间目录 symlink；只允许最终 Skill 节点按声明接线。
symlink_outside="$test_root/symlink-outside"
init_symlink_station="$test_root/init-symlink-station"
mkdir -p "$symlink_outside/init" "$init_symlink_station/.agents"
ln -s "$symlink_outside/init" "$init_symlink_station/.agents/skills"
if "$install_root/agenticops" station init --project tapdata --station "$init_symlink_station" \
    --agent codex >/dev/null 2>&1; then
  printf 'init 经由 Skill 父目录 symlink 写出了工位\n' >&2
  exit 1
fi
test ! -e "$symlink_outside/init/tapdata-task"
test ! -e "$init_symlink_station/AGENTS.md"
test ! -e "$init_symlink_station/.agenticops"

# repair 必须拒绝已有 Skill 父目录被替换成 symlink，不能在外部重建最终接线。
repair_symlink_station="$test_root/repair-symlink-station"
mkdir -p "$symlink_outside/repair"
"$install_root/agenticops" station init --project tapdata --station "$repair_symlink_station" \
  --agent codex >/dev/null
repair_skill_target="$(readlink "$repair_symlink_station/.agents/skills/tapdata-task")"
for generated_skill in "$repair_symlink_station/.agents/skills/"*; do
  rm "$generated_skill"
done
rmdir "$repair_symlink_station/.agents/skills"
ln -s "$symlink_outside/repair" "$repair_symlink_station/.agents/skills"
ln -s "$repair_skill_target" "$symlink_outside/repair/tapdata-task"
if "$install_root/agenticops" station repair --station "$repair_symlink_station" \
    >/dev/null 2>&1; then
  printf 'repair 接受了 Skill 父目录 symlink\n' >&2
  exit 1
fi
test -L "$symlink_outside/repair/tapdata-task"
test -f "$repair_symlink_station/.agenticops/station.json"

# detach 预检同样必须逐级检查，不能删除 symlink 父目录外的同名最终接线。
detach_symlink_station="$test_root/detach-symlink-station"
mkdir -p "$symlink_outside/detach"
"$install_root/agenticops" station init --project tapdata --station "$detach_symlink_station" \
  --agent codex >/dev/null
detach_skill_target="$(readlink "$detach_symlink_station/.agents/skills/tapdata-task")"
for generated_skill in "$detach_symlink_station/.agents/skills/"*; do
  rm "$generated_skill"
done
rmdir "$detach_symlink_station/.agents/skills"
ln -s "$symlink_outside/detach" "$detach_symlink_station/.agents/skills"
ln -s "$detach_skill_target" "$symlink_outside/detach/tapdata-task"
if "$install_root/agenticops" station purge \
    --station "$detach_symlink_station" --yes >/dev/null 2>&1; then
  printf 'detach 接受了 Skill 父目录 symlink\n' >&2
  exit 1
fi
test -L "$symlink_outside/detach/tapdata-task"
test -f "$detach_symlink_station/.agenticops/station.json"

# 校验完成后父目录才被替换的确定性 TOCTOU 回归：init/repair/detach 的最终副作用
# 必须仍锚定已打开的 station 目录 FD，且不得写删外部目录。
race_outside="$test_root/race-outside"
race_init_station="$test_root/race-init-station"
race_repair_station="$test_root/race-repair-station"
race_detach_station="$test_root/race-detach-station"
mkdir -p "$race_outside/init" "$race_outside/repair" "$race_outside/detach" \
  "$race_init_station/.agents/skills"
"$install_root/agenticops" station init --project tapdata --station "$race_repair_station" --agent codex >/dev/null
"$install_root/agenticops" station init --project tapdata --station "$race_detach_station" --agent codex >/dev/null
printf 'outside sentinel\n' > "$race_outside/detach/tapdata-task"
python3 - "$install_root" "$race_init_station" "$race_repair_station" \
  "$race_detach_station" "$race_outside" <<'PY'
import os
import sys
from pathlib import Path

install_root = Path(sys.argv[1])
init_station = Path(sys.argv[2])
repair_station = Path(sys.argv[3])
detach_station = Path(sys.argv[4])
outside = Path(sys.argv[5])
sys.path.insert(0, str(install_root))
sys.path.insert(0, str(install_root / "bootstrap"))

import render
from bootstrap import station_registry


def render_race(station, destination, refresh):
    original = render.remove_stale_artifacts
    swapped = []

    def swap_after_preflight(current, owned, targets, tree):
        original(current, owned, targets, tree)
        skills = station / ".agents" / "skills"
        held = station / ".agents" / "skills-held"
        skills.rename(held)
        skills.symlink_to(destination, target_is_directory=True)
        swapped.append(True)

    render.remove_stale_artifacts = swap_after_preflight
    argv = [
        "render.py", "--install-home", str(install_root), "--station", str(station),
        "--agent", "codex", "--project", "tapdata",
    ]
    if refresh:
        argv = [
            "render.py", "--install-home", str(install_root), "--station", str(station),
            "--refresh",
        ]
    previous = sys.argv
    sys.argv = argv
    try:
        try:
            render.main()
        except SystemExit as error:
            assert error.code == 2
            assert swapped, "必须实际到达父目录替换边界，不能因缺参数提前失败"
        else:
            raise AssertionError("父目录替换后 render 未失败关闭")
    finally:
        sys.argv = previous
        render.remove_stale_artifacts = original


render_race(init_station, outside / "init", False)
render_race(repair_station, outside / "repair", True)
assert not (outside / "init" / "tapdata-task").exists()
assert not (outside / "repair" / "tapdata-task").exists()

original_preflight = station_registry.detach_preflight

def swap_after_detach_preflight(product_root, station, purge=False, tree=None):
    result = original_preflight(product_root, station, purge=purge, tree=tree)
    skills = detach_station / ".agents" / "skills"
    held = detach_station / ".agents" / "skills-held"
    skills.rename(held)
    skills.symlink_to(outside / "detach", target_is_directory=True)
    return result

station_registry.detach_preflight = swap_after_detach_preflight
try:
    try:
        station_registry.detach(install_root, detach_station)
    except ValueError as error:
        assert "已被替换" in str(error)
    else:
        raise AssertionError("父目录替换后 detach 未失败关闭")
finally:
    station_registry.detach_preflight = original_preflight

assert (outside / "detach" / "tapdata-task").read_text(encoding="utf-8") == "outside sentinel\n"
PY

"$install_root/agenticops" station init --project tapdata --station "$station" \
  > "$test_root/station-init.out" 2> "$test_root/station-init.err"
test "$(grep -Fc '[AgenticOps][初始化][完成]' "$test_root/station-init.out")" -eq 1
grep -F '  项目：tapdata' "$test_root/station-init.out" >/dev/null
grep -F '  Agent：' "$test_root/station-init.out" >/dev/null
grep -F '[AgenticOps][初始化][进行] 生成项目与 Agent 接线' "$test_root/station-init.err" >/dev/null
if grep -E '接线已刷新|Workflow|工具 Hook|\[进行\]' "$test_root/station-init.out"; then
  printf '初始化摘要混入接线明细\n' >&2
  exit 1
fi

test -f "$station/.agenticops/station.json"
test -f "$station/.agenticops/init.json"
test -x "$station/agenticops"
test "$("$station/agenticops" version)" = "$(python3 "$install_root/bootstrap/product_version.py" --product-root "$install_root")"
test -f "$station/AGENTS.md"
test -f "$station/CLAUDE.md"
test -f "$station/.mcp.json"
test ! -e "$station/.claude/settings.json"
test ! -e "$station/.codex/hooks.json"
test -f "$station/.test-agent/settings.json"
for agent_skill_root in .agents/skills .claude/skills; do
  for shared_skill in ao-requirement ao-task-resume ao-feedback ao-dbforge; do
    test -L "$station/$agent_skill_root/$shared_skill"
    test "$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve())' "$station/$agent_skill_root/$shared_skill")" = "$install_root/skills/shared/$shared_skill"
  done
done
test -L "$station/.agents/skills/tapdata-task"
test -L "$station/.claude/skills/tapdata-task"
test ! -e "$station/.agents/skills/ao-test-takeover"
test ! -e "$station/.claude/skills/ao-test-takeover"
test ! -e "$station/.agents/skills/ao-review-change"
test ! -e "$station/.claude/skills/ao-review-change"
test ! -e "$station/.agents/skills/ao-ws-init"
test ! -e "$station/.claude/skills/ao-ws-init"
"$install_root/agenticops" station list | grep -F -- "$station" >/dev/null
install_root_physical="$(cd "$install_root" && pwd -P)"
grep -F '@AGENTS.md' "$station/CLAUDE.md" >/dev/null
grep -F 'Product Project：`tapdata`' "$station/AGENTS.md" >/dev/null
grep -F "$install_root_physical"'/.local/venv/product/bin/python '"$install_root_physical"'/workflow/task.py status --issue-key <JIRA-KEY>' "$station/AGENTS.md" >/dev/null
grep -F "$install_root_physical"'/.local/venv/product/bin/python '"$install_root_physical"'/workflow/task.py repository context --issue-key <JIRA-KEY>' "$station/AGENTS.md" >/dev/null
grep -F '必须先读取当前项目 `.agents/skills/`' "$station/AGENTS.md" >/dev/null
grep -F 'memory 只能作为历史线索' "$station/AGENTS.md" >/dev/null
grep -F '接管或继续成功只是流程恢复点' "$station/AGENTS.md" >/dev/null
grep -F '远程候选参考' "$station/AGENTS.md" >/dev/null
grep -F 'Workflow 在本地状态变更处执行流程门禁' "$station/AGENTS.md" >/dev/null
grep -F '通过 checklist --json 或 next 读取当前任务适用的准入、质量与方案指导' "$station/AGENTS.md" >/dev/null
grep -F '完整工程基线' "$station/AGENTS.md" >/dev/null
grep -F 'current-task.json' "$station/AGENTS.md" >/dev/null
if "$station/agenticops" --help | grep -F 'agenticops task' >/dev/null; then
  printf '统一入口错误暴露了任务 Runtime\n' >&2
  exit 1
fi
python3 - "$station/.mcp.json" <<'PY'
import json
import sys
from pathlib import Path

servers = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))["mcpServers"]
assert servers == {
    "atlassian": {"type": "http", "url": "https://mcp.atlassian.com/v1/mcp/authv2"},
}
PY
python3 - "$station" "$install_root" <<'PY'
import os
import sys
from pathlib import Path

station = Path(sys.argv[1])
import json
product = Path(sys.argv[2])
assert json.loads((product / "projects/tapdata/profile.json").read_text())["wiki_repository"] == "tapstate/wiki"
assert json.loads((product / "bootstrap/shared-repositories.json").read_text())["repositories"]["tapstate/wiki"] == {"origin": "git@github.com:tapstate/wiki.git", "branch": "main"}
assert (product / "bootstrap/shared_repositories.py").is_file()
assert not (product / ".local/shared-repositories").exists()
for name in ("tapdata-task", "tapdata-wiki", "tapdata-ci-test"):
    skill = Path(sys.argv[2]) / "projects/tapdata/skills" / name
    for discovery in (".agents/skills", ".claude/skills"):
        link = station / discovery / name
        assert link.is_symlink()
        assert not Path(os.readlink(link)).is_absolute()
        assert link.resolve() == skill.resolve()
        assert (link / "SKILL.md").is_file()
PY
python3 - "$install_root" <<'PY'
import json
import sys
from pathlib import Path

root = Path(sys.argv[1])
manifest = json.loads((root / "adapters/agents/codex/manifest.json").read_text(encoding="utf-8"))
assert manifest["schema_version"] == 3
assert not {"hook", "entrypoint", "capabilities"} & set(manifest)
assert not list((root / "adapters").rglob("*.py"))

profile = json.loads((root / "projects/tapdata/profile.json").read_text(encoding="utf-8"))
assert "statuses" not in profile and "transitions" not in profile
transition = profile["jira"]["status_sync"]["attempts"]["takeover"]
assert transition["transition_id"] == "421"
assert transition["from"] == ["Analyzed"] and transition["to"] == "In Progress"
task_workflow = profile["workflows_by_issue_type"]
assert task_workflow == [{
    "issue_type": {"id": "10008", "name": "任务"},
    "statuses": [
        {"id": "10029", "name": "待办", "stage": "waiting_takeover"},
        {"id": "3", "name": "正在进行", "stage": "implementation"},
    ],
    "transitions": {
        "start_progress": {
            "name": "Work started", "id": "61",
            "from": {"id": "10029", "name": "待办"},
            "to": {"id": "3", "name": "正在进行"},
        }
    },
}]
PY
python3 - "$station/.agenticops/station.json" "$station/.agenticops/init.json" "$install_root" <<'PY'
import json
import sys
from pathlib import Path

binding = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
initialization = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
assert binding["schema_version"] == 4
assert binding["product_root"] == str(Path(sys.argv[3]).resolve())
assert binding["source_pool"] == str(Path(sys.argv[3]).parent / "source-pool")
assert len(binding["station_id"]) == 32
assert binding["project"] == "tapdata"
assert binding["agents"] == ["claude", "codex", "test-agent"]
assert "repository_pool" not in binding
assert not (Path(sys.argv[1]).parent / "tasks").exists()
assert (Path(sys.argv[1]).parent / "current-task.json").is_file()
assert initialization["schema_version"] == 2
artifacts = {item["path"]: item for item in initialization["artifacts"]}
assert {"AGENTS.md", "agenticops", ".mcp.json", "CLAUDE.md", ".test-agent/settings.json", ".agents/skills/tapdata-task", ".claude/skills/tapdata-task"} <= set(artifacts)
assert not {".claude/settings.json", ".codex/hooks.json"} & set(artifacts)
assert artifacts[".agents/skills/tapdata-task"]["kind"] == "symlink"
assert artifacts[".claude/skills/tapdata-task"]["kind"] == "symlink"
for name in ("tapdata-wiki", "tapdata-ci-test", "ao-feedback"):
    for discovery in (".agents/skills", ".claude/skills"):
        assert artifacts[discovery + "/" + name]["kind"] == "symlink"
assert ".agents/skills/ao-test-takeover" not in artifacts
assert ".claude/skills/ao-test-takeover" not in artifacts
assert ".agents/skills/ao-ws-init" not in artifacts
assert ".claude/skills/ao-ws-init" not in artifacts
PY
override_station="$test_root/override-source-pool-station"
override_source_pool="$test_root/override-source-pool"
"$install_root/agenticops" station init --project tapdata --station "$override_station" \
  --source-pool "$override_source_pool" >/dev/null
python3 - "$override_station/.agenticops/station.json" "$override_source_pool" "$install_root" "$custom_source_pool" <<'PY'
import json
import sys
from pathlib import Path

binding = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
assert binding["source_pool"] == str(Path(sys.argv[2]).resolve())
product = json.loads((Path(sys.argv[3]) / ".local/product.json").read_text(encoding="utf-8"))
assert product["source_pool"] == str(Path(sys.argv[4]).resolve())
PY
python3 - "$station/.claude/settings.json" "$station/.codex/hooks.json" "$install_root" <<'PY'
import json
import sys
from pathlib import Path

install_root = Path(sys.argv[3])
for config_path, agent in ((Path(sys.argv[1]), "claude"), (Path(sys.argv[2]), "codex")):
    assert not config_path.exists()
    manifest = json.loads(
        (install_root / "adapters" / "agents" / agent / "manifest.json").read_text(encoding="utf-8")
    )
    assert not any(artifact["target"] == str(config_path.relative_to(config_path.parent.parent))
                   for artifact in manifest["artifacts"])
PY
python3 - "$station/.test-agent/settings.json" <<'PY'
import json
import sys
from pathlib import Path

document = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
assert document["project"] == "tapdata"
assert Path(document["instruction_root"]).is_dir()
assert "hooks" not in document
PY
"$install_root/agenticops" station doctor --station "$station" >/dev/null
"$station/agenticops" station doctor >/dev/null
test ! -e "$HOME/.codex/skills"
test ! -e "$HOME/.agents/skills"
test ! -e "$HOME/.claude/skills"

rm "$station/.agents/skills/tapdata-task"
if "$install_root/agenticops" station doctor --station "$station" >/dev/null 2>&1; then
  printf '工位 Skill 链接漂移未被 doctor 发现\n' >&2
  exit 1
fi
"$install_root/agenticops" station repair --station "$station" >/dev/null
test -L "$station/.agents/skills/tapdata-task"

rm "$station/.agents/skills/tapdata-ci-test"
if "$install_root/agenticops" station doctor --station "$station" >/dev/null 2>&1; then
  printf '集成测试 Skill 链接漂移未被 doctor 发现\n' >&2
  exit 1
fi
"$install_root/agenticops" station repair --station "$station" >/dev/null
test -L "$station/.agents/skills/tapdata-ci-test"
test -L "$station/.claude/skills/tapdata-ci-test"

printf 'drift\n' > "$station/AGENTS.md"
if "$install_root/agenticops" station doctor --station "$station" >/dev/null 2>&1; then
  printf '工作目录漂移未被 doctor 发现\n' >&2
  exit 1
fi
"$install_root/agenticops" station repair --station "$station" >/dev/null
"$install_root/agenticops" station doctor --station "$station" >/dev/null
"$install_root/agenticops" station repair --station "$station" >/dev/null
(cd "$station" && ./agenticops station repair >/dev/null)
"$install_root/agenticops" station doctor --station "$station" >/dev/null
test -L "$station/.agents/skills/tapdata-ci-test"
test -L "$station/.claude/skills/tapdata-ci-test"

printf 'drift\n' > "$station/agenticops"
if "$install_root/agenticops" station doctor --station "$station" >/dev/null 2>&1; then
  printf '工位入口漂移未被 doctor 发现\n' >&2
  exit 1
fi
"$install_root/agenticops" station repair --station "$station" >/dev/null
test -x "$station/agenticops"
"$station/agenticops" station doctor >/dev/null

entry_migration_station="$test_root/entry-migration-station"
"$install_root/agenticops" station init --project tapdata --station "$entry_migration_station" --agent codex >/dev/null
python3 - "$entry_migration_station" <<'PY'
import json
import sys
from pathlib import Path

station = Path(sys.argv[1])
old_entry = station / ".agenticops" / "agenticops"
new_entry = station / "agenticops"
new_entry.rename(old_entry)
init_path = station / ".agenticops" / "init.json"
document = json.loads(init_path.read_text(encoding="utf-8"))
for artifact in document["artifacts"]:
    if artifact["path"] == "agenticops":
        artifact["path"] = ".agenticops/agenticops"
        break
else:
    raise AssertionError("init.json 缺少工位入口")
init_path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
"$install_root/agenticops" station repair --station "$entry_migration_station" >/dev/null
test ! -e "$entry_migration_station/.agenticops/agenticops"
test -x "$entry_migration_station/agenticops"
"$entry_migration_station/agenticops" station doctor >/dev/null

subset_station="$test_root/subset-station"
"$install_root/agenticops" station init --project tapdata --station "$subset_station" --agent codex >/dev/null
test ! -e "$subset_station/.codex/hooks.json"
test -L "$subset_station/.agents/skills/tapdata-task"
test -L "$subset_station/.agents/skills/tapdata-ci-test"
test ! -e "$subset_station/CLAUDE.md"
test ! -e "$subset_station/.claude/settings.json"
test ! -e "$subset_station/.claude/skills"
"$install_root/agenticops" station purge --station "$subset_station" --yes >/dev/null
test ! -L "$subset_station/.agents/skills/tapdata-ci-test"
test ! -e "$subset_station/.agents/skills/tapdata-ci-test"
test -f "$install_root/projects/tapdata/skills/tapdata-ci-test/SKILL.md"
"$install_root/agenticops" station init --project tapdata --station "$subset_station" --agent codex >/dev/null
test -L "$subset_station/.agents/skills/tapdata-ci-test"
test ! -e "$subset_station/.claude/skills"
collision_station="$test_root/root-entry-collision-station"
mkdir -p "$collision_station"
printf 'user owned\n' > "$collision_station/agenticops"
if "$install_root/agenticops" station init --project tapdata --station "$collision_station" --agent codex >/dev/null 2>&1; then
  printf '工位根入口覆盖了已有用户文件\n' >&2
  exit 1
fi
grep -Fx 'user owned' "$collision_station/agenticops" >/dev/null
if "$install_root/agenticops" station init --project tapdata --station "$test_root/unknown-station" --agent missing-agent >/dev/null 2>&1; then
  printf '未知 Agent 被错误接受\n' >&2
  exit 1
fi
# 旧版托管 Codex Hook 必须显式迁移，普通 repair 不得静默撤除控制。
legacy_codex_station="$test_root/legacy-codex-station"
mkdir -p "$legacy_codex_station/.agenticops" "$legacy_codex_station/.codex"
printf 'legacy codex hook\n' > "$legacy_codex_station/.codex/agenticops-hooks.example.json"
legacy_codex_hash="$(file_digest "$legacy_codex_station/.codex/agenticops-hooks.example.json")"
python3 - "$legacy_codex_station" "$install_root" "$legacy_codex_hash" <<'PY'
import json
import sys
from pathlib import Path

station = Path(sys.argv[1])
install_root = Path(sys.argv[2]).resolve()
digest = sys.argv[3]
(station / ".agenticops" / "station.json").write_text(
    json.dumps(
        {
            "schema_version": 4,
            "station_id": "a" * 32,
            "product_root": str(install_root),
            "source_pool": str(install_root.parent / "legacy-pool"),
            "project": "tapdata",
            "agents": ["codex"],
        },
        ensure_ascii=False,
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
(station / ".agenticops" / "init.json").write_text(
    json.dumps(
        {
            "schema_version": 1,
            "product_ref": "legacy",
            "station_state_epoch": json.loads((install_root / "contracts/station-state-compatibility.json").read_text())["station_state_epoch"],
            "artifacts": [
                {
                    "path": ".codex/agenticops-hooks.example.json",
                    "sha256": digest,
                }
            ],
        },
        ensure_ascii=False,
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY
if "$install_root/agenticops" station repair --station "$legacy_codex_station" >/dev/null 2>&1; then
  printf '普通 repair 不得静默撤除旧 Hook\n' >&2
  exit 1
fi
test "$(file_digest "$legacy_codex_station/.codex/agenticops-hooks.example.json")" = "$legacy_codex_hash"
# 同时覆盖现役旧 Hook、部分漂移及启动路径；迁移预检失败不得先删除另一项。
python3 - "$legacy_codex_station" <<'PY'
import hashlib
import json
import sys
from pathlib import Path
station = Path(sys.argv[1])
hook = station / ".codex/hooks.json"
hook.write_text('{"hooks": {}}\n')
manifest = station / ".agenticops/init.json"
document = json.loads(manifest.read_text())
document["artifacts"].append({"path": ".codex/hooks.json", "kind": "file",
                              "sha256": hashlib.sha256(hook.read_bytes()).hexdigest()})
manifest.write_text(json.dumps(document))
(station / ".agenticops/preserved-state.json").write_text('{"run_id":"run-preserved"}\n')
hook.write_text('user changed hook\n')
PY
if "$install_root/agenticops" station repair --station "$legacy_codex_station" --accept-checkpoint-migration >/dev/null 2>&1; then
  printf '显式迁移不得覆盖用户修改的 Hook\n' >&2
  exit 1
fi
test "$(file_digest "$legacy_codex_station/.codex/agenticops-hooks.example.json")" = "$legacy_codex_hash"
grep -Fx 'user changed hook' "$legacy_codex_station/.codex/hooks.json" >/dev/null
if "$install_root/agenticops" station start --agent codex --station "$legacy_codex_station" >/dev/null 2>&1; then
  printf 'start 不得隐式迁移旧 Hook\n' >&2
  exit 1
fi
test -f "$legacy_codex_station/.codex/hooks.json"
printf '{"hooks": {}}\n' > "$legacy_codex_station/.codex/hooks.json"
"$install_root/agenticops" station repair --station "$legacy_codex_station" --accept-checkpoint-migration >/dev/null
test ! -e "$legacy_codex_station/.codex/hooks.json"
test ! -e "$legacy_codex_station/.codex/agenticops-hooks.example.json"
"$install_root/agenticops" station doctor --station "$legacy_codex_station" >/dev/null
python3 - "$legacy_codex_station" <<'PY'
import json
import sys
from pathlib import Path
station = Path(sys.argv[1])
assert json.loads((station / ".agenticops/preserved-state.json").read_text())["run_id"] == "run-preserved"
migration = json.loads((station / ".agenticops/init.json").read_text())["checkpoint_migration"]
assert migration["from_product_ref"] == "legacy"
assert migration["accepted_at"]
assert set(migration["retired_artifacts"]) == {".codex/hooks.json", ".codex/agenticops-hooks.example.json"}
PY

if "$install_root/agenticops" station start --agent test-agent --station "$subset_station" >/dev/null 2>&1; then
  printf '工位启动了未绑定的 Agent\n' >&2
  exit 1
fi
detached_station="$test_root/detached-station"
"$install_root/agenticops" station init --project tapdata --station "$detached_station" --agent codex >/dev/null
if (cd "$detached_station" && ./agenticops station purge) >/dev/null 2>&1; then
  printf '非交互 detach 被错误接受\n' >&2
  exit 1
fi
(cd "$detached_station" && ./agenticops station purge --yes >/dev/null)
test ! -e "$detached_station/.agenticops/station.json"
test ! -e "$detached_station/.agenticops/init.json"
test ! -e "$detached_station/agenticops"
test ! -e "$detached_station/.agents"
test ! -e "$detached_station/.agenticops"
if "$install_root/agenticops" station list | grep -F -- "$detached_station" >/dev/null; then
  printf '解绑工位仍保留在提示索引\n' >&2
  exit 1
fi

# 无法唯一归属 active 任务的 Gate 判定写入工位级 events.jsonl；purge 必须
# 将这个受控审计文件与任务状态一并删除，而非把它误判为未知文件。
unbound_events_station="$test_root/unbound-events-station"
"$install_root/agenticops" station init --project tapdata --station "$unbound_events_station" --agent codex >/dev/null
python3 - "$install_root" "$unbound_events_station" <<'PY'
import sys
from pathlib import Path

install_root = Path(sys.argv[1])
station = Path(sys.argv[2])
sys.path.insert(0, str(install_root))

from gate import runner

result = runner.evaluate_request(
    {
        "protocol_version": 1,
        "event": "before_operation",
        "source": {
            "agent": "test-agent",
            "adapter": "test-adapter",
            "adapter_version": 1,
            "tool_kind": "shell",
            "tool_name": "test",
        },
        "cwd": str(station),
        "operations": ["unknown_external_write"],
        "target": {},
        "note": "测试无任务归属审计事件",
    }
)
assert result["decision"] == "ask", result
events = station / ".agenticops" / "events.jsonl"
assert events.is_file(), events
PY
"$install_root/agenticops" station purge \
  --station "$unbound_events_station" --yes >/dev/null
test ! -e "$unbound_events_station/.agenticops"
if "$install_root/agenticops" station purge \
    --worksp "$station" --yes >/dev/null 2>&1; then
  printf 'station purge 未拒绝 station 缩写\n' >&2
  exit 1
fi
test -d "$station/.agenticops"

# 注销仅删除可确认的受管状态；未知对象及非常规 events.jsonl 保留，不触及工位外目标。
unknown_state_station="$test_root/unknown-state-station"
"$install_root/agenticops" station init --project tapdata --station "$unknown_state_station" --agent codex >/dev/null
printf 'unknown\n' > "$unknown_state_station/.agenticops/unknown-state"
"$install_root/agenticops" station purge --station "$unknown_state_station" --yes >/dev/null
test ! -e "$unknown_state_station/.agenticops/station.json"
test -f "$unknown_state_station/.agenticops/unknown-state"

event_outside="$test_root/event-outside"
printf 'outside sentinel\n' > "$event_outside"
event_symlink_station="$test_root/event-symlink-station"
"$install_root/agenticops" station init --project tapdata --station "$event_symlink_station" --agent codex >/dev/null
ln -s "$event_outside" "$event_symlink_station/.agenticops/events.jsonl"
"$install_root/agenticops" station purge --station "$event_symlink_station" --yes >/dev/null
test ! -e "$event_symlink_station/.agenticops/station.json"
test -L "$event_symlink_station/.agenticops/events.jsonl"
grep -Fx 'outside sentinel' "$event_outside" >/dev/null

event_directory_station="$test_root/event-directory-station"
"$install_root/agenticops" station init --project tapdata --station "$event_directory_station" --agent codex >/dev/null
mkdir "$event_directory_station/.agenticops/events.jsonl"
"$install_root/agenticops" station purge --station "$event_directory_station" --yes >/dev/null
test ! -e "$event_directory_station/.agenticops/station.json"
test -d "$event_directory_station/.agenticops/events.jsonl"

# 初始化失败也会保留登记以便恢复。此处刻意制造的冲突在明确核实前必须阻止新票分派。
"$install_root/agenticops" project status --project tapdata --issue TAP-123 --json |
  python3 -c 'import json, sys
data = json.load(sys.stdin)
assert data["status"] == "unverified" and data["station"] is None, data
assert any(row["station"].endswith("/collision-station") for row in data["problems"]), data'

missing_station="$test_root/missing-station"
"$install_root/agenticops" station init --project tapdata --station "$missing_station" --agent codex >/dev/null
rm -rf "$missing_station"
"$install_root/agenticops" station prune --all --yes \
  | grep -E '已注销 [1-9][0-9]* 个无法跟踪的工位。' >/dev/null
if "$install_root/agenticops" station list | grep -F -- "$missing_station" >/dev/null; then
  printf '缺失工位 prune 后仍保留在登记清单\n' >&2
  exit 1
fi

# 本隔离安装里已逐一核实的无效登记经过上述显式注销，人工文件仍保留。
grep -Fx 'project owned' "$test_root/collision-station/AGENTS.md" >/dev/null
"$install_root/agenticops" project status --project tapdata --issue TAP-123 --json |
  python3 -c 'import json, sys
data = json.load(sys.stdin)
assert not data["problems"], data["problems"]
assert data["status"] == "available" and data["station"], data'

# 新版空闲工位清理与重建、材料保留、并发和路径替换回归。
python3 "$repo_root/tests/test_station_bootstrap.py" --product-root "$install_root"

fake_bin="$test_root/fake-bin"
capture="$test_root/codex-capture"
expected_station="$(CDPATH= cd -- "$station" && pwd -P)"
mkdir -p "$fake_bin"
printf '%s\n' \
  '#!/usr/bin/env bash' \
  'set -eu' \
  'test "$(pwd -P)" = "$AGENTIC_OPS_EXPECTED_STATION"' \
  'if [ "${1:-}" = mcp ] && [ "${2:-}" = get ]; then' \
  '  case "$3" in' \
  "    atlassian) printf '%s\\n' '{\"enabled\":true,\"transport\":{\"type\":\"streamable_http\",\"url\":\"https://mcp.atlassian.com/v1/mcp/authv2\"}}' ;;" \
  "    github) printf '%s\\n' '{\"enabled\":true,\"transport\":{\"type\":\"streamable_http\",\"url\":\"https://api.githubcopilot.com/mcp/\"}}' ;;" \
  '  esac' \
  '  exit 0' \
  'fi' \
  'printf "%s\n" "$*" > "$AGENTIC_OPS_CAPTURE"' \
  'printf "%s\0" "$@" > "$AGENTIC_OPS_CAPTURE.argv"' \
  'printf "%s\n" "$AGENTICOPS_EXECUTION_ID" >> "$AGENTIC_OPS_CAPTURE.sessions"' \
  > "$fake_bin/codex"
chmod +x "$fake_bin/codex"
PATH="$fake_bin:$PATH" \
AGENTIC_OPS_EXPECTED_STATION="$expected_station" \
AGENTIC_OPS_CAPTURE="$capture" \
  "$install_root/agenticops" station start --agent codex --station "$station" --non-interactive -- --model fake >/dev/null
grep -Fx -- '--approve-for-me --model fake' "$capture" >/dev/null
PATH="$fake_bin:$PATH" \
AGENTIC_OPS_EXPECTED_STATION="$expected_station" \
AGENTIC_OPS_CAPTURE="$capture" \
  "$station/agenticops" station start codex --non-interactive -- --model station-entry >/dev/null
grep -Fx -- '--approve-for-me --model station-entry' "$capture" >/dev/null
PATH="$fake_bin:$PATH" \
AGENTIC_OPS_EXPECTED_STATION="$expected_station" \
AGENTIC_OPS_CAPTURE="$capture" \
  "$station/agenticops" station start codex --non-interactive -- --model 'model with spaces' >/dev/null
python3 - "$capture.argv" "$capture.sessions" <<'PY'
import sys
from pathlib import Path
sessions = Path(sys.argv[2]).read_text().splitlines()
assert len(sessions) == 3 and len(set(sessions)) == 3
assert all(len(value) == 32 and all(c in '0123456789abcdef' for c in value) for value in sessions)
assert '0123456789abcdef0123456789abcdef' not in sessions
assert Path(sys.argv[1]).read_bytes().split(b'\0') == [b'--approve-for-me', b'--model', b'model with spaces', b'']
PY
if "$station/agenticops" station start codex --agent codex >/dev/null 2>&1; then
  printf 'start 未拒绝重复 Agent ID\n' >&2
  exit 1
fi
if "$station/agenticops" station start codex TAP-123 >/dev/null 2>&1; then
  printf 'start 未拒绝已移除的 Jira Key 位置参数\n' >&2
  exit 1
fi
test ! -e "$station/AGENTS.md.tmp"

task_index_digest="$(file_digest "$station/.agenticops/current-task.json")"

# 模拟旧 sparse 安装缺失项目 Skill 引用文档；同提交 update 应补齐且不改任务。
git -C "$install_root" sparse-checkout set adapters bootstrap contracts gate policies projects workflow skills/shared
test ! -e "$install_root/docs"
install_head_before_docs="$(git -C "$install_root" rev-parse HEAD)"
install_state_before_docs="$(file_digest "$install_root/.local/product.json")"
"$station/agenticops" update >/dev/null
test -f "$install_root/docs/usage/quality-checkpoints.md"
test "$(git -C "$install_root" rev-parse HEAD)" = "$install_head_before_docs"
test "$(file_digest "$install_root/.local/product.json")" = "$install_state_before_docs"
test "$(file_digest "$station/.agenticops/current-task.json")" = "$task_index_digest"

printf 'next\n' > "$source_repo/NEXT"
git -C "$source_repo" add NEXT
git -C "$source_repo" commit -qm "next"
installed_update_output="$test_root/installed-update-output"
"$station/agenticops" update > "$installed_update_output"
test -f "$install_root/NEXT"
grep -F '安装目录已更新' "$installed_update_output" >/dev/null
if "$install_root/agenticops" station doctor --station "$station" >/dev/null 2>&1; then
  printf '产品更新后旧工作目录绑定未被识别为待刷新\n' >&2
  exit 1
fi
"$station/agenticops" station repair >/dev/null
"$install_root/agenticops" station doctor --station "$station" >/dev/null
test "$(file_digest "$station/.agenticops/current-task.json")" = "$task_index_digest"
"$station/agenticops" rollback >/dev/null
test ! -f "$install_root/NEXT"
test -f "$install_root/docs/usage/quality-checkpoints.md"
"$station/agenticops" station repair >/dev/null
"$install_root/agenticops" station doctor --station "$station" >/dev/null
test "$(file_digest "$station/.agenticops/current-task.json")" = "$task_index_digest"

python3 - "$source_repo/contracts/station-state-compatibility.json" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
document = json.loads(path.read_text(encoding="utf-8"))
document["station_state_epoch"] += 1
document.pop("validation", None)  # 目标使用旧模式时仍须拒绝带工位跨代际切换。
path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
git -C "$source_repo" add contracts/station-state-compatibility.json
git -C "$source_repo" commit -qm "incompatible station state"
installed_head_before_blocked_update="$(git -C "$install_root" rev-parse HEAD)"
if "$station/agenticops" update > "$test_root/incompatible-update-output" 2>&1; then
  printf '存在未清理任务时跨工位状态代际升级未被拒绝\n' >&2
  exit 1
fi
grep -F '目标版本包含不兼容变更' "$test_root/incompatible-update-output" >/dev/null
grep -F '仍有绑定工位' "$test_root/incompatible-update-output" >/dev/null
test "$(git -C "$install_root" rev-parse HEAD)" = "$installed_head_before_blocked_update"

printf 'AgenticOps 安装边界验证通过：被测分支=%s，被测提交=%s，安装 fixture 分支=%s\n' \
  "${tested_branch:-detached HEAD}" "$tested_ref" "$install_branch"
