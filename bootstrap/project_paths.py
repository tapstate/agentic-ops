"""项目入口的目录约束，供入口和工位初始化共同核对。"""
import json
from pathlib import Path

from bootstrap.station_paths import StationDirectory
from workflow import project_rules, station_context

MARKER = ".agenticops-project.json"
ENTRIES = Path(".local/project-entries")


def _absolute(value):
    if not isinstance(value, str) or not value or not value.isprintable():
        raise ValueError("项目路径缺失或含控制字符")
    path = Path(value)
    if path.anchor != "/" or ".." in path.parts or path == Path("/"):
        raise ValueError("请指定独立项目目录的绝对路径")
    return path


def location(value):
    path = _absolute(value)
    resolved = path.resolve()
    if resolved != path:
        raise ValueError("项目路径含链接，请使用真实路径并重新确认：" + str(resolved))
    return path


def config_file(project):
    return ENTRIES / (project_rules.validate_project_id(project) + ".json")


def configured(root, project):
    """只读原选择的字面地址。原路径漂移时仍能预览新位置，不跟随旧链接。"""
    name = config_file(project)
    with StationDirectory(root) as tree:
        if not tree.exists(name):
            return None
        if not tree.is_file(name):
            raise ValueError("项目入口配置不是普通文件")
        try:
            record = json.loads(tree.read_text(name), object_pairs_hook=station_context._unique_object)
        except ValueError as error:
            raise ValueError("项目入口配置无法读取") from error
        if (not isinstance(record, dict) or type(record.get("schema_version")) is not int
                or record["schema_version"] != 1 or record.get("project") != project):
            raise ValueError("项目入口配置与项目不符")
        return _absolute(record.get("directory"))


def require_separate(root, station, source_pool):
    """初始化先核对入口标记，再按本安装的已选地址排除反向嵌套，不扫描业务目录。"""
    paths = (station, Path(source_pool).resolve())
    for path in paths:
        if any((parent / MARKER).exists() or (parent / MARKER).is_symlink() for parent in (path, *path.parents)):
            raise ValueError("工位或源码池不能位于统一项目入口内，请使用独立路径")
    with StationDirectory(root) as tree:
        if not tree.exists(ENTRIES):
            return
        with tree.subdirectory(ENTRIES) as entries:
            for name in entries.names():
                if not name.endswith(".json"):
                    continue
                entry = configured(root, name[:-5])
                if entry is None:
                    raise ValueError("项目入口配置已变化，请先核对已选位置")
                if any(path.is_relative_to(entry) or entry.is_relative_to(path) for path in paths):
                    raise ValueError("工位或源码池不能与统一项目入口重叠，请使用独立路径")
