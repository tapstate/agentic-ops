#!/usr/bin/env python3
"""在切换产品版本前检查不兼容标记与已绑定工位。"""
from __future__ import annotations

# 产品入口：先取得租约，再重新加载本版脚本；导入库模块不启动 CLI。
if __name__ == "__main__" and not globals().get("_AO_PRODUCT_ENTRY"):
    from pathlib import Path as _AoPath
    _ao_loader = _AoPath(__file__).resolve().parents[1] / "bootstrap/product_access.py"
    _ao_namespace = {"__file__": str(_ao_loader), "_AO_LOADER_SOURCE": _ao_loader.read_bytes()}
    exec(compile(_ao_namespace["_AO_LOADER_SOURCE"], str(_ao_loader), "exec"), _ao_namespace)
    raise SystemExit(_ao_namespace["python_entry"](__file__))


import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from workflow.git_environment import git_environment
from workflow import station_context
from bootstrap.station_paths import StationDirectory

MANIFEST_PATH = "contracts/station-state-compatibility.json"
WITHDRAWAL_STATE_EPOCH = 40
RETAINED_WITHDRAWAL_STATE_EPOCH = 41


def validate_manifest(document, label):
    try:
        return station_context.validate_manifest(document)
    except ValueError as error:
        raise ValueError("%s结构无效：%s" % (label, error)) from error


def load_manifest(product_root):
    path = Path(product_root).resolve() / MANIFEST_PATH
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("工位兼容性清单无法读取：%s" % error) from error
    return validate_manifest(document, "工位兼容性清单")


def manifest_at_ref(product_root, reference):
    try:
        result = subprocess.run(
            ["git", "-C", str(Path(product_root).resolve()), "show", "%s:%s" % (reference, MANIFEST_PATH)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=git_environment(read_only=True),
        )
    except UnicodeError as error:
        raise ValueError("目标版本工位兼容性清单编码无效：%s" % reference) from error
    if result.returncode:
        # 禁止隐式下载的核验只能证明本地不可读，不能把缺失对象误判为远端版本缺少文件。
        raise ValueError("版本工位兼容性清单无法从本地读取（文件缺失或对象尚未准备）：%s" % reference)
    try:
        document = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise ValueError("目标版本工位兼容性清单不是有效 JSON：%s" % reference) from error
    return validate_manifest(document, "版本 %s 的工位兼容性清单" % reference)


def load_station_registry(product_root, required=False):
    relative = Path(".local/stations.json")
    path = Path(product_root).resolve() / relative
    try:
        with StationDirectory(product_root) as tree:
            if not tree.exists(relative):
                if required:
                    raise ValueError("工位登记清单缺失，无法确认全部工位已解绑：%s" % path)
                return []
            if not tree.is_file(relative):
                raise ValueError("工位登记清单必须是普通文件：%s" % path)
            document = json.loads(tree.read_text(relative), object_pairs_hook=station_context._unique_object)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("工位提示索引无法读取：%s" % error) from error
    stations = document.get("stations") if isinstance(document, dict) else None
    if (not isinstance(document, dict) or set(document) != {"schema_version", "stations"}
            or type(document.get("schema_version")) is not int
            or document["schema_version"] != 1 or not isinstance(stations, list)):
        raise ValueError("工位提示索引结构无效：%s" % path)
    if not all(isinstance(item, str) and "\0" not in item and Path(item).is_absolute()
               and ".." not in Path(item).parts and str(Path(item)) == item for item in stations):
        raise ValueError("工位提示索引包含无效路径：%s" % path)
    if len(stations) != len(set(stations)):
        raise ValueError("工位提示索引包含重复路径：%s" % path)
    return sorted(stations)


def check_jira_backfill(product_root, target_ref):
    # 用树中路径标识版本化功能合同。旧版全局 epoch 清单仍可读取新版安装。
    from workflow import jira_backfill
    for contract in (jira_backfill.COMPATIBILITY_CONTRACT, jira_backfill.MERGED_CONTRACT,
                     jira_backfill.ASSISTANCE_CONTRACT):
        if not (Path(product_root) / contract).is_file():
            continue
        tree = subprocess.run(['git', '-C', str(product_root), 'ls-tree', '--name-only', target_ref, '--', contract],
                              capture_output=True, text=True, env=git_environment(read_only=True))
        if tree.returncode:
            raise ValueError("无法核实目标版本的 Jira 补录合同，产品未切换：%s" % contract)
        if tree.stdout.strip() == contract:
            continue
        identities = set()
        for station in load_station_registry(product_root, required=True):
            # 仅在原工位可见时，缺少回执文件才能说明没有写入记录。读取后复核整条目录链。
            try:
                state = Path(station).relative_to("/") / ".agenticops"
                with StationDirectory("/") as fs, fs.subdirectory(state):
                    binding = station_context.read_binding(station)
                    if binding["product_root"] != str(Path(product_root).resolve()):
                        raise ValueError("登记工位已绑定其它安装")
                    if binding["station_id"] in identities:
                        raise ValueError("工位身份重复")
                    identities.add(binding["station_id"])
                    problem = jira_backfill.rollback_problem(
                        station, merged_only=contract == jira_backfill.MERGED_CONTRACT,
                        assistance_only=contract == jira_backfill.ASSISTANCE_CONTRACT)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as error:
                raise ValueError("无法核实登记工位的 Jira 补录回执，产品未切换。%s：%s" % (station, error)) from error
            if problem:
                raise ValueError('目标版本未声明 %s；产品未切换。%s：%s' % (contract, station, problem))


def check_upgrade(product_root, current_ref, target_ref, operation="update"):
    current = manifest_at_ref(product_root, current_ref)
    target = manifest_at_ref(product_root, target_ref)
    before, after = current["station_state_epoch"], target["station_state_epoch"]
    if (Path(product_root) / "contracts/jira-backfill-state-v1.json").is_file():
        check_jira_backfill(product_root, target_ref)
    if before == after:
        if operation == "rollback":
            # 回退不经 installation_update.prepare，也要在切换前区分空清单与清单丢失。
            load_station_registry(product_root, required=True)
        return []
    stations = load_station_registry(product_root, required=True)
    withdrawal_rollback = operation == "rollback" and after < WITHDRAWAL_STATE_EPOCH <= before
    retained_rollback = operation == "rollback" and after < RETAINED_WITHDRAWAL_STATE_EPOCH <= before
    if target.get("validation") == "feature":
        if withdrawal_rollback or retained_rollback:
            from workflow import station_replan
            blockers = []
            for station in stations:
                try:
                    problem = station_replan.rollback_problem(station, product_root, retained_only=not withdrawal_rollback)
                except (OSError, KeyError, TypeError, ValueError) as error:
                    problem = "无法核实工位回退兼容性：%s" % error
                if problem:
                    blockers.append("- %s：%s" % (station, problem))
            if blockers:
                raise ValueError("\n".join([
                    "目标版本无法安全读取以下工位的撤回或质量状态，产品版本尚未切换：%s -> %s。" % (current_ref, target_ref),
                    "请用当前版本恢复在途操作或保全成果，再按现有工位退出流程处理受阻工位。",
                    *blockers,
                ]))
        return []
    if not stations:
        return []
    lines = [
        "目标版本包含不兼容变更，产品版本尚未切换：%s -> %s。" % (
            current_ref, target_ref
        ),
        "请按当前安装版本支持的流程保全或明确放弃任务成果，清理并退出任务；不要求任务业务完成。随后对以下工位执行 station purge。",
        "目标版本不会读取、迁移或修复旧工位状态；全部工位解绑后重新执行 agenticops %s。" % operation,
        "仍有绑定工位：",
    ]
    lines.extend("- %s" % station for station in stations)
    raise ValueError("\n".join(lines))


def require_station_can_adopt(product_root, station, target_manifest=None):
    """按产品声明检查工位来源；功能判定模式不转换任务或改写来源代际。"""
    return station_context.require_epoch(station, product_root, target_manifest)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product-root", required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check-upgrade")
    check.add_argument("--current-ref", required=True)
    check.add_argument("--target-ref", required=True)
    check.add_argument("--operation", choices=("update", "rollback"), default="update")
    args = parser.parse_args(argv)
    try:
        check_upgrade(
            args.product_root,
            args.current_ref,
            args.target_ref,
            operation=args.operation,
        )
        return 0
    except ValueError as error:
        print("[AgenticOps][兼容检查][失败] %s（退出码=2）" % error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
