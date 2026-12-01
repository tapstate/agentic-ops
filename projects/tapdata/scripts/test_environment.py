#!/usr/bin/env python3
"""TapData 工位 Docker 环境生命周期；仅使用 Python 3.12 标准库。"""

# 产品入口：先取得租约，再重新加载本版脚本；导入库模块不启动 CLI。
if __name__ == "__main__" and not globals().get("_AO_PRODUCT_ENTRY"):
    from pathlib import Path as _AoPath
    _ao_loader = _AoPath(__file__).resolve().parents[3] / "bootstrap/product_access.py"
    _ao_namespace = {"__file__": str(_ao_loader), "_AO_LOADER_SOURCE": _ao_loader.read_bytes()}
    exec(compile(_ao_namespace["_AO_LOADER_SOURCE"], str(_ao_loader), "exec"), _ao_namespace)
    raise SystemExit(_ao_namespace["python_entry"](__file__))

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
import uuid
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))
from workflow import station_context, task_store, station_operation, environment_config, station_resources
from projects.tapdata.scripts import environment_inputs

NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
LABEL = "io.agenticops.station"
PREPARATION_FIELDS = {"mongo_driver", "node_binary", "build", "assets", "heartbeat"}
RUNTIME_FIELDS = {"schema_version", "nodes", "image", "platform", "mongo_uri_file", "ports", "java"}


class EnvironmentError(ValueError):
    pass


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as stream:
        os.chmod(tmp, 0o600)
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    tmp.replace(path)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def contained(root, value):
    result = (root / value).resolve()
    if result == root.resolve() or root.resolve() not in result.parents:
        raise EnvironmentError("路径必须位于指定目录内")
    return result


def call(argv, input_text=None, timeout=120, failure_messages=None):
    result = subprocess.run(argv, input=input_text, text=True, capture_output=True, timeout=timeout)
    if result.returncode:
        if failure_messages:
            try:
                code = json.loads(result.stdout).get("probe_error")
            except (ValueError, AttributeError):
                code = None
            if isinstance(code, str) and code in failure_messages:
                raise EnvironmentError(failure_messages[code])
        # Docker/驱动错误可能含 URI，不将 stderr 或展开参数送入用户输出。
        raise EnvironmentError("外部命令失败，请核验工具、网络及授权（退出码 %s）" % result.returncode)
    return result.stdout


def external_url(value):
    if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 for c in value) or "\\" in value:
        raise EnvironmentError("外部 TM 地址必须为 HTTP(S) 服务根地址")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise EnvironmentError("外部 TM 地址无效") from None
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or
            parsed.username is not None or parsed.password is not None or
            "?" in value or "#" in value or parsed.path not in ("", "/") or
            (port is not None and not 1 <= port <= 65535)):
        raise EnvironmentError("外部 TM 地址须无凭据、查询、片段和子路径")
    return value.rstrip("/")


def validate(config, runtime_only=False):
    required = {"schema_version", "nodes", "image", "platform", "mongo_uri_file", "mongo_driver", "build", "assets", "node_binary", "ports", "java", "heartbeat"}
    if runtime_only:
        required = RUNTIME_FIELDS
    if not isinstance(config, dict) or set(config) - {"external_tm_url", "fe_heartbeat"} != required or type(config["schema_version"]) is not int or config["schema_version"] != (2 if runtime_only else 1):
        raise EnvironmentError("配置字段或 schema_version 无效")
    if not isinstance(config["nodes"], dict) or not 1 <= len(config["nodes"]) <= 3:
        raise EnvironmentError("nodes 必须提供 1～3 个节点及组件列表")
    for name, components in config["nodes"].items():
        if not isinstance(name, str) or not NAME.fullmatch(name) or not isinstance(components, list) or not components or any(not isinstance(c, str) for c in components) or len(set(components)) != len(components) or any(c not in ("TM", "FE", "APIServer") for c in components):
            raise EnvironmentError("节点必须提供唯一的 TM/FE/APIServer 组件列表")
    if runtime_only and "fe_heartbeat" in config:
        raise EnvironmentError("FE 监控属于项目准备，不是用户运行配置")
    if "external_tm_url" in config:
        external_url(config["external_tm_url"])
        if any(components != ["FE"] for components in config["nodes"].values()):
            raise EnvironmentError("外部 TM 模式只允许 FE-only 节点")
    elif not any("TM" in components for components in config["nodes"].values()):
        raise EnvironmentError("环境至少需要一个 TM，供 Launcher 与 FE 连接")
    if not isinstance(config["image"], str) or not config["image"] or any(c.isspace() for c in config["image"]):
        raise EnvironmentError("image 无效")
    if config["platform"] not in ("linux/amd64", "linux/arm64"):
        raise EnvironmentError("platform 必须为 linux/amd64 或 linux/arm64")
    for field in (("mongo_uri_file",) if runtime_only else ("mongo_uri_file", "mongo_driver", "node_binary")):
        if not isinstance(config[field], str) or not config[field]:
            raise EnvironmentError(field + " 必须为文件路径")
    if not runtime_only and (not re.fullmatch(r"[A-Za-z0-9_./-]+", config["node_binary"]) or Path(config["node_binary"]).is_absolute() or ".." in Path(config["node_binary"]).parts):
        raise EnvironmentError("node_binary 必须为安全的包内相对路径")
    if not isinstance(config["java"], dict) or set(config["java"]) != {"tm", "engine"} or not all(isinstance(v, str) and v for v in config["java"].values()):
        raise EnvironmentError("java 必须提供 tm 与 engine 参数")
    if not runtime_only:
        hb = config["heartbeat"]
        if not isinstance(hb, dict) or set(hb) != {"collection", "uuid_field", "time_field", "max_age_seconds", "startup_timeout_seconds"}:
            raise EnvironmentError("heartbeat 字段无效")
        for key in ("collection", "uuid_field", "time_field"):
            if not isinstance(hb[key], str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]*", hb[key]):
                raise EnvironmentError("监控字段名无效")
        for key in ("max_age_seconds", "startup_timeout_seconds"):
            if type(hb[key]) is not int or not 20 <= hb[key] <= 900:
                raise EnvironmentError("监控超时必须为 20～900 秒")
        if "external_tm_url" in config or "fe_heartbeat" in config:
            fe = config.get("fe_heartbeat")
            fields = {"collection", "uuid_field", "time_field", "type_field", "type_value", "deleted_field", "stopped_field"}
            if not isinstance(fe, dict) or set(fe) != fields or any(not isinstance(v, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]*", v) for v in fe.values()):
                raise EnvironmentError("外部 TM 模式需要已核验的 fe_heartbeat 字段映射")
    if not isinstance(config["ports"], dict) or set(config["ports"]) != set(config["nodes"]):
        raise EnvironmentError("ports 必须逐节点配置")
    used = []
    for node_name, item in config["ports"].items():
        if not isinstance(item, dict) or not {"tm", "api", "license"} == set(item):
            raise EnvironmentError("节点必须提供 tm/api/license")
        for key in ("tm", "api"):
            port = item[key]
            component = "TM" if key == "tm" else "APIServer"
            if component not in config["nodes"][node_name]:
                if port is not None:
                    raise EnvironmentError("未部署组件的宿主机端口必须为 null")
                continue
            if type(port) is not int or not 1024 <= port <= 65535 or port in used:
                raise EnvironmentError("宿主机端口无效或重复")
            used.append(port)
        if not isinstance(item["license"], str):
            raise EnvironmentError("license 必须为路径或空字符串")
    if runtime_only:
        return config
    if not isinstance(config["build"], list) or not isinstance(config["assets"], list):
        raise EnvironmentError("build/assets 必须为数组")
    for step in config["build"]:
        if not isinstance(step, dict) or set(step) != {"cwd", "argv"} or not isinstance(step["cwd"], str) or not step["cwd"]:
            raise EnvironmentError("构建步骤必须提供 cwd/argv")
        if not isinstance(step["argv"], list) or not step["argv"] or not all(isinstance(a, str) and a for a in step["argv"]):
            raise EnvironmentError("构建命令必须为非空 argv 数组")
        if any("mongodb://" in a or "mongodb+srv://" in a for a in step["argv"]):
            raise EnvironmentError("构建参数不得包含 MongoDB URI")
    for asset in config["assets"]:
        if not isinstance(asset, dict) or set(asset) != {"source", "target"} or not all(isinstance(v, str) and v for v in asset.values()):
            raise EnvironmentError("装配项必须提供 source/target")
        if Path(asset["target"]).is_absolute() or ".." in Path(asset["target"]).parts:
            raise EnvironmentError("装配目标不得越界")
    return config


def combine_config(runtime, preparation):
    """新配置只保存运行输入；旧 schema 1 的执行结构继续复用。"""
    if not isinstance(runtime, dict) or set(runtime) - {"external_tm_url"} != RUNTIME_FIELDS or type(runtime["schema_version"]) is not int or runtime["schema_version"] != 2:
        raise EnvironmentError("运行配置字段或 schema_version 无效")
    if not isinstance(preparation, dict) or set(preparation) - {"fe_heartbeat"} != PREPARATION_FIELDS | {"schema_version"} or type(preparation["schema_version"]) is not int or preparation["schema_version"] != 1:
        raise EnvironmentError("项目准备文件字段或 schema_version 无效")
    combined = dict(runtime)
    combined.update(preparation)
    return validate(combined)


class Environment:
    def __init__(self, station):
        self.station = Path(station).resolve()
        binding = station_context.read_binding(self.station)
        station_context.require_epoch(self.station, binding["product_root"])
        if binding.get("project") != "tapdata" or not re.fullmatch(r"[a-f0-9]{32}", binding.get("station_id", "")):
            raise EnvironmentError("需要已绑定 TapData 的工位")
        self.binding = binding
        self.identity = binding["station_id"]
        self.project = "ao-tapdata-" + self.identity
        self.store = environment_config.Store(self.station)
        self.config_dir = self.store.environments
        self.root = self.station / "runtime/tapdata-test-env"
        # 不允许目录链接将受管写入/清理引向其它材料。
        for path in (self.config_dir, self.root):
            if path.resolve() != path or any(p.is_symlink() for p in path.parents if p != self.station.parent):
                raise EnvironmentError("工位配置和运行目录不得经过符号链接")
        self.source = self.station / "source"
        self.network_ids = []

    @contextlib.contextmanager
    def lock(self, operation_name=None):
        # 与接管、源码刷新和退出共用锁；不创建任务或更改 current。
        read_only = operation_name in ("status", "list", "check-inputs")
        cleanup_only = operation_name == "uninstall"
        with task_store.task_state_lock(self.station, execution=not (read_only or cleanup_only)):
            if station_context.read_binding(self.station) != self.binding:
                raise EnvironmentError("工位绑定已变化，请重新读取现场")
            if read_only:
                yield
                return
            local_identity = None
            if cleanup_only:
                from workflow import execution
                local_identity = execution.enter(self.station, coordination=False)
            operation = station_operation.read(self.station)
            if operation and operation['status'] != 'done' and not (cleanup_only and operation['kind'] == 'clean'):
                raise EnvironmentError('工位存在未完成操作，请先恢复原操作')
            with self.configuration_lock():
                if self.config_dir.exists():
                    for item in list(self.config_dir.iterdir()):
                        match = re.fullmatch(r"\.(.+)-(previous|ready)", item.name)
                        if match:
                            self.store.recover(match[1])
                yield
            if local_identity is not None:
                execution.touch(self.station, local_identity)

    @contextlib.contextmanager
    def configuration_lock(self):
        self.store.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = environment_config.path(self.store.root, ".lock")
        with lock_path.open("a") as stream:
            os.chmod(stream.name, 0o600)
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise EnvironmentError("另一个环境操作仍在进行")
            yield

    def names(self):
        return self.store.names()

    def config(self, name):
        if not name:
            names = self.names()
            if len(names) != 1:
                raise EnvironmentError("请通过 --env 选择配置：" + ", ".join(names))
            name = names[0]
        folder = self.store.environment(name)
        config = read_json(environment_config.path(folder, 'config.json'))
        validate(config, runtime_only=True)
        self.input_secrets(config, name=name)
        preparation = environment_config.path(folder, 'preparation.json')
        if not preparation.is_file():
            raise EnvironmentError("缺少项目准备文件，请由 Agent 按项目开发指引补齐")
        return name, combine_config(config, read_json(preparation))

    @staticmethod
    def validate_runtime(config):
        return validate(config, runtime_only=True)

    def input_path(self, path):
        """输入准备只接受工位 config 内的普通路径，不跟随链接。"""
        path = Path(path)
        root = self.station / "config"
        if not path.is_absolute():
            path = root / path
        if path.resolve() != path or root not in path.parents:
            raise EnvironmentError("输入文件必须位于工位 config 内且不得经过符号链接")
        return path

    def input_secrets(self, config, name=None, draft=False):
        licenses = {port["license"] for port in config["ports"].values() if port["license"]}
        if len(licenses) > 1 or (licenses and any(not port["license"] for port in config["ports"].values())):
            raise EnvironmentError("新配置所有节点必须复用同一份许可证")
        values = [config["mongo_uri_file"], *licenses]
        try:
            return list(dict.fromkeys(self.store.reference(value, name, draft=draft, secret=True) for value in values))
        except ValueError as error:
            raise EnvironmentError(str(error)) from None

    def prepare_inputs(self, name, external_tm_url=None, backup=None):
        if external_tm_url is not None:
            external_tm_url = external_url(external_tm_url)
        try:
            return environment_inputs.prepare(self, name, external_tm_url, backup)
        except ValueError as error:
            raise EnvironmentError(str(error)) from None

    def check_inputs(self, path):
        config = read_json(self.input_path(path))
        validate(config, runtime_only=True)
        relative = self.input_path(path).relative_to(self.store.root).parts
        if len(relative) < 3 or relative[0] != "environments":
            raise EnvironmentError("输入必须属于一个环境")
        for secret in self.input_secrets(config, name=relative[1], draft="drafts" in relative):
            if not secret.is_file() or secret.stat().st_mode & 0o077 or not secret.read_bytes().strip():
                raise EnvironmentError("秘密文件必须存在、非空且仅当前用户可读；请填写文件并检查权限")
        _, uri = self.secret(config, draft=True)
        parsed = urlsplit(uri)
        if not parsed.hostname or not parsed.path.strip("/") or any(c.isspace() for c in uri) or parsed.fragment:
            raise EnvironmentError("Mongo URI 必须提供有效主机和目标数据库，不得含空白或片段")
        return {"configuration_valid": True, "connectivity_verified": False,
                "license_validity_verified": False, "applied": False}

    def configure(self, name, path, preparation_path=None):
        folder = self.store.environment(name)
        source = self.input_path(path)
        if folder not in source.parents:
            raise EnvironmentError("配置输入必须属于目标环境")
        config = read_json(source)
        self.check_inputs(source)
        prep = self.input_path(preparation_path) if preparation_path else folder / 'preparation.json'
        if folder not in prep.parents or not prep.is_file():
            raise EnvironmentError("新运行配置需要 Agent 提供已核验的 --preparation")
        if prep.name == 'preparation-candidate.json':
            raise EnvironmentError("旧配方候选须经 Agent 核验后保存为 preparation.json")
        preparation = read_json(prep)
        effective = combine_config(config, preparation)
        config = json.loads(json.dumps(config))
        def populate(candidate):
            for value in self.input_secrets(config, name=name, draft=True):
                rel = value.relative_to(folder) if folder in value.parents else None
                if rel and rel.parts[0] == 'drafts':
                    dest = environment_config.path(candidate, Path(*rel.parts[1:]))
                    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    shutil.copyfile(value, dest)
            prefix = 'environments/' + name + '/drafts/'
            def promote(value):
                return value.replace(prefix, 'environments/' + name + '/', 1) if value.startswith(prefix) else value
            config['mongo_uri_file'] = promote(config['mongo_uri_file'])
            for port in config['ports'].values():
                port['license'] = promote(port['license'])
            # components/testing 均为显式输入，不在保存时合并 shared。
            for category in ('components', 'testing', 'secrets'):
                draft_dir = environment_config.path(folder, 'drafts/' + category)
                if draft_dir.exists():
                    environment_config.inventory(draft_dir)
                    shutil.copytree(draft_dir, candidate / category, dirs_exist_ok=True)
            write_json(candidate / 'config.json', config)
            write_json(candidate / 'preparation.json', preparation)
            drafts = candidate / 'drafts'
            if drafts.exists():
                for child in list(drafts.iterdir()):
                    if child.name in ('config.json', 'preparation.json', 'components', 'testing', 'secrets'):
                        shutil.rmtree(child) if child.is_dir() else child.unlink()
                if not list(drafts.iterdir()):
                    drafts.rmdir()
        self.store.publish(name, populate)
        return {"configured": name, "applied": False, "build_configured": bool(effective['build'] and effective['assets'])}

    def state(self):
        path = self.root / "active.json"
        if not path.exists():
            return None
        state = read_json(path)
        if not isinstance(state, dict) or state.get("station_id") != self.identity or not NAME.fullmatch(state.get("environment", "")):
            raise EnvironmentError("运行记录归属不明")
        validate(state["config"])
        if not re.fullmatch(r"[a-f0-9]{32}", state.get("build", "")):
            raise EnvironmentError("构建记录无效")
        if not isinstance(state.get("nodes"), list) or any(not isinstance(n, dict) for n in state["nodes"]) or {n["name"] for n in state["nodes"]} != set(state["config"]["nodes"]):
            raise EnvironmentError("节点记录无效")
        for node in state["nodes"]:
            if not NAME.fullmatch(node["name"]) or str(uuid.UUID(node["uuid"])) != node["uuid"]:
                raise EnvironmentError("节点身份无效")
        return state

    def docker_resources(self):
        try:
            inventory = station_resources.inspect_docker_project(
                lambda args: call(['docker', *args]), self.project, self.identity, LABEL)
        except ValueError as error:
            raise EnvironmentError(str(error)) from None
        self.network_ids = [item['Id'] for item in inventory['networks']]
        return inventory['containers']

    def release_resources(self):
        try:
            return station_resources.release_docker_project(
                lambda args: call(['docker', *args]), self.project, self.identity, LABEL, stop_seconds=45)
        except ValueError as error:
            raise EnvironmentError(str(error)) from None

    def compose(self, *args, timeout=300):
        return call(["docker", "compose", "-p", self.project, "-f", str(self.root / "compose.json"), *args], timeout=timeout)

    def secret(self, config, draft=False):
        path = self.store.reference(config["mongo_uri_file"], draft=draft, secret=True)
        if not path.is_file() or path.stat().st_mode & 0o077:
            raise EnvironmentError("Mongo URI 文件必须存在且仅当前用户可读")
        value = path.read_text().strip()
        if not value.startswith(("mongodb://", "mongodb+srv://")) or "\n" in value:
            raise EnvironmentError("MongoDB URI 无效")
        # 不猜测修改 URI；localhost 在临时探测容器里也不是宿主机。
        authority = value.split("://", 1)[1].split("/", 1)[0].rsplit("@", 1)[-1]
        if re.search(r"(^|,)(localhost|127\.0\.0\.1|\[::1\])(?=:|,|$)", authority):
            raise EnvironmentError("容器内 localhost 不是宿主机；请配置 host.docker.internal 或容器可达地址")
        return path, value

    def secret_digest(self, config):
        return digest({str(p.relative_to(self.store.root)): hashlib.sha256(p.read_bytes()).hexdigest()
                       for p in self.input_secrets(config)})

    def source_path(self, value):
        path = contained(self.source, value)
        if not path.exists():
            raise EnvironmentError("工位源码或构建产物缺失")
        return path

    def snapshot(self):
        result = []
        for git in sorted(self.source.glob("*/*/.git")):
            repo = git.parent
            head = call(["git", "-C", str(repo), "rev-parse", "HEAD"]).strip()
            branch = call(["git", "-C", str(repo), "branch", "--show-current"]).strip()
            diff = call(["git", "-C", str(repo), "diff", "HEAD", "--binary"])
            untracked = call(["git", "-C", str(repo), "ls-files", "--others", "--exclude-standard", "-z"])
            hashes = []
            for name in untracked.split("\0"):
                if name:
                    file = repo / name
                    hashes.append((name, hashlib.sha256(file.read_bytes() if not file.is_symlink() else os.readlink(file).encode()).hexdigest()))
            result.append({"repository": str(repo.relative_to(self.source)), "head": head, "branch": branch, "working_tree": digest([diff, hashes])})
        if not result:
            raise EnvironmentError("工位没有可核验的 Git 源码")
        return result

    def reusable_build(self, config, source, *, explain=False):
        """只复用已完成真实验证且源码、参数、全部产物一致的完整候选。"""
        # 通用旧配方没有工具链复用合同；只让业务入口核验自己的候选。
        def miss(reason):
            if explain:
                print("[环境构建] 需要重建：" + reason, file=sys.stderr)
            return None

        if len(config["build"]) != 1:
            return miss("配方未使用支持复用的业务构建入口")
        argv = config["build"][0]["argv"]
        if len(argv) < 2 or not argv[1].endswith("/build/build.sh") or "--output-dir" not in argv:
            return miss("配方未使用支持复用的业务构建入口")
        reasons = set()
        for candidate in sorted((self.root / "builds").glob("*"), reverse=True):
            path = candidate / "build-record.json"
            if candidate.is_symlink() or not path.is_file():
                continue
            record = read_json(path)
            if not record.get("validated"):
                continue
            if record.get("build_config") != config:
                reasons.add("构建配置不同")
                continue
            if record.get("source") != source:
                reasons.add("源码指纹不同")
                continue
            reasons.add("制品清单或摘要不匹配")
            bundle = candidate / "bundle"
            files = list(bundle.rglob("*"))
            if any(p.is_symlink() for p in files):
                continue
            hashes = {str(p.relative_to(bundle)): hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in files if p.is_file()}
            if hashes and hashes == record.get("files"):
                return candidate, record
        return miss("、".join(sorted(reasons)) if reasons else "没有已验证的构建记录")

    def build(self, config):
        if not config["build"] or not config["assets"]:
            raise EnvironmentError("请先根据目标分支配置 build 步骤与完整 Launcher 装配 assets")
        self.secret(config)
        before = self.snapshot()
        owner = self.root / "owner.json"
        if self.root.exists() and not self.state() and (not owner.is_file() or read_json(owner).get("station_id") != self.identity):
            raise EnvironmentError("构建现场归属不明，不覆盖已有目录")
        write_json(owner, {"station_id": self.identity})
        previous = self.reusable_build(config, before, explain=True)
        if previous:
            candidate, record = previous
            step = config["build"][0]
            argv = [value.replace("${TAPDATA_TEST_ENV_BUILD_DIR}", str(candidate)) for value in step["argv"]]
            env = os.environ.copy()
            env["TAPDATA_TEST_ENV_BUILD_DIR"] = str(candidate)
            with (candidate / "reuse.log").open("wb") as log:
                os.chmod(log.name, 0o600)
                result = subprocess.run(argv, cwd=self.source_path(step["cwd"]), env=env, stdout=log, stderr=log)
            verified = self.reusable_build(config, before)
            if result.returncode or self.snapshot() != before or not verified or verified[0] != candidate:
                raise EnvironmentError("业务入口未确认候选复用；保留现场，不部署")
            print("[环境构建] 业务入口已确认复用，源码、配置和制品摘要已回读", file=sys.stderr)
            record["mongo_preflight"] = self.probe(config, candidate / "bundle", [])
            write_json(candidate / "build-record.json", record)
            return candidate, record
        candidate = self.root / "builds" / uuid.uuid4().hex
        if candidate.resolve() != candidate:
            raise EnvironmentError("构建目录不得经过符号链接")
        candidate.mkdir(parents=True, mode=0o700)
        env = os.environ.copy()
        env["TAPDATA_TEST_ENV_BUILD_DIR"] = str(candidate)
        commands = []
        for index, step in enumerate(config["build"]):
            cwd = self.source_path(step["cwd"])
            argv = [value.replace("${TAPDATA_TEST_ENV_BUILD_DIR}", str(candidate)) for value in step["argv"]]
            with (candidate / ("build-%s.log" % index)).open("wb") as log:
                os.chmod(log.name, 0o600)
                result = subprocess.run(argv, cwd=cwd, env=env, stdout=log, stderr=log)
            commands.append({"cwd": step["cwd"], "argv": argv, "exit_code": result.returncode})
            write_json(candidate / "build-record.json", {"source": before, "commands": commands})
            if result.returncode:
                raise EnvironmentError("宿主机构建失败，原环境未变；私有日志已保留")
        if before != self.snapshot():
            raise EnvironmentError("构建期间源码发生变化，保留候选但不部署")
        driver = self.source_path(config["mongo_driver"])
        if not (driver / "mongodb/package.json").is_file():
            raise EnvironmentError("构建后缺少目标 Launcher 的 mongodb Node 模块，请按目标分支准备已有依赖")
        bundle = candidate / "bundle"
        bundle.mkdir()
        for asset in config["assets"]:
            if asset["source"].startswith("@build/"):
                source = contained(candidate, asset["source"][7:])
                manifest = read_json(source.parent / "build-manifest.json")
                if manifest.get("kind") != "application" or not manifest.get("complete") or manifest.get("bundle") != source.name:
                    raise EnvironmentError("业务构建未提供完整应用产物")
                expected = manifest.get("files")
                if not isinstance(expected, dict) or not expected:
                    raise EnvironmentError("业务构建产物清单为空")
                actual = {str(p.relative_to(source.parent)): hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in source.rglob("*") if p.is_file() and not p.is_symlink()}
                if actual != expected or any(p.is_symlink() for p in source.rglob("*")):
                    raise EnvironmentError("业务构建产物与清单不一致")
            else:
                source = self.source_path(asset["source"])
            target = bundle if asset["target"] == "." else contained(bundle, asset["target"])
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, target, dirs_exist_ok=True, symlinks=True)
            else:
                shutil.copy2(source, target)
        for file in bundle.rglob("*"):
            if file.is_symlink() and bundle.resolve() not in file.resolve().parents:
                raise EnvironmentError("装配含越界链接，可能引用宿主机二进制")
        required = ["tapdata", "tapdata-agent", config["node_binary"], "components/tm.jar", "components/tapdata-agent.jar"]
        for name in required:
            path = contained(bundle, name)
            if not path.is_file() or not path.stat().st_size:
                raise EnvironmentError("完整 Launcher 装配缺失：" + name)
        for name in ("tapdata", "tapdata-agent", config["node_binary"], "lib/java/bin/java", "lib/jdk/bin/java"):
            binary = contained(bundle, name)
            if name in ("lib/java/bin/java", "lib/jdk/bin/java") and not binary.exists():
                continue
            if not os.access(binary, os.X_OK):
                raise EnvironmentError("Launcher/Node 产物不可执行")
            with binary.open("rb") as stream:
                header = stream.read(20)
            if header.startswith(b"\x7fELF"):
                endian = "little" if header[5] == 1 else "big"
                machine = int.from_bytes(header[18:20], endian)
                if machine != (183 if config["platform"] == "linux/arm64" else 62):
                    raise EnvironmentError("装配二进制架构与目标平台不一致")
            elif not header.startswith(b"#!"):
                raise EnvironmentError("Launcher/Node 必须为 Linux ELF 或可核验的脚本入口")
        distributions = [("connectors/dist", "connectors/dist.tar.gz")]
        if any("APIServer" in roles for roles in config["nodes"].values()):
            distributions.append(("components/apiserver", "components/apiserver.tar.gz"))
        for unpacked, packed in distributions:
            if not (bundle / unpacked).is_dir() and not (bundle / packed).is_file():
                raise EnvironmentError("装配缺失：" + unpacked)
        if not any((bundle / "components/webroot").glob("*")):
            raise EnvironmentError("装配缺失 WebUI")
        hashes = {str(p.relative_to(bundle)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(bundle.rglob("*")) if p.is_file()}
        record = {"source": before, "commands": commands, "artifact_digest": digest(hashes), "files": hashes}
        write_json(candidate / "build-record.json", record)
        # 真实执行目标 Linux Node 和 Java，Mach-O/错误架构在停止原环境前失败。
        java_entries = ["/bundle/" + name for name in ("lib/jdk/bin/java", "lib/java/bin/java") if (bundle / name).exists()] or ["java"]
        for java_entry in java_entries:
            call(["docker", "run", "--rm", "--platform", config["platform"], "--mount", "type=bind,src=%s,dst=/bundle,readonly" % bundle, "--entrypoint", java_entry, config["image"], "-version"], timeout=180)
        call(["docker", "run", "--rm", "--platform", config["platform"], "--mount", "type=bind,src=%s,dst=/bundle,readonly" % bundle, "--entrypoint", "/bundle/" + config["node_binary"], config["image"], "--version"], timeout=180)
        record["mongo_preflight"] = self.probe(config, bundle, [])
        record["validated"] = True
        record["build_config"] = config
        write_json(candidate / "build-record.json", record)
        return candidate, record

    def early_probe(self, config):
        """已有宿主机工具可独立完成的只读检查，不能替代容器网络验收。"""
        driver = contained(self.source, config["mongo_driver"]) / "mongodb"
        node = shutil.which("node")
        if not node or not (driver / "package.json").is_file():
            return None
        _, uri = self.secret(config)
        try:
            output = call([node, str(HERE / "test-environment-probe.js"), str(driver)],
                      input_text=json.dumps({"uri": uri, "heartbeat": config["heartbeat"], "nodes": [],
                                             "external_tm_url": config.get("external_tm_url"),
                                             "fe_heartbeat": config.get("fe_heartbeat")}),
                      timeout=60, failure_messages={
                          "mongo_connect": "构建前 MongoDB 连接失败",
                          "mongo_auth": "构建前 MongoDB 认证失败",
                          "mongo_topology": "构建前 MongoDB 副本成员不可达",
                          "tm_http": "构建前外部 TM HTTP 不可达",
                          "monitoring": "构建前数据库核验失败"})
        except (EnvironmentError, subprocess.TimeoutExpired, OSError) as error:
            if str(error) == "构建前 MongoDB 认证失败":
                raise
            # 容器内域名、路由可与宿主机不同；宿主机网络失败不能否定容器路径。
            return {"deferred": "宿主机探测未完成，仍需容器连接核验"}
        return json.loads(output)

    def monitoring_nodes(self, config, nodes):
        if not config.get("fe_heartbeat") or config.get("external_tm_url"):
            return nodes
        result = []
        seen = set()
        for node in nodes:
            if "FE" not in node["components"]:
                result.append(node)
                continue
            # 本地 FE 从其持久工作目录读写 agent.yml；Launcher UUID 属于另一条心跳。
            if not NAME.fullmatch(node["name"]):
                raise EnvironmentError("本地 FE 节点名称无效")
            path = self.root / "nodes" / node["name"] / "work/agent.yml"
            if path.resolve() != path or not path.is_file():
                raise EnvironmentError("本地 FE 身份尚无法核验：" + node["name"])
            try:
                with path.open("rb") as stream:
                    content = stream.read(513)
            except OSError as error:
                raise EnvironmentError("本地 FE 身份不可读：" + node["name"]) from error
            # 只接收引擎 AgentUtil 生成的单键 UUID，兼容块式和行内 YAML。
            value = content.strip()
            if value.startswith(b"{") and value.endswith(b"}"):
                value = value[1:-1].strip()
            match = re.fullmatch(rb"agentId:\s*([a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})", value)
            if len(content) > 512 or not match:
                raise EnvironmentError("本地 FE 身份格式无法核验：" + node["name"])
            engine_id = match[1].decode("ascii")
            if engine_id in seen:
                raise EnvironmentError("本地 FE 身份重复：" + node["name"])
            seen.add(engine_id)
            result.append(dict(node, engine_id=engine_id))
        return result

    def probe(self, config, bundle, nodes):
        snapshot = bundle.parent / "secrets/mongodb-uri"
        uri = snapshot.read_text().strip() if nodes and snapshot.is_file() else self.secret(config)[1]
        driver = self.source_path(config["mongo_driver"])
        script = HERE / "test-environment-probe.js"
        output = call(["docker", "run", "--rm", "-i", "--platform", config["platform"], "--env", "NODE_PATH=/driver", "--add-host", "host.docker.internal:host-gateway", "--mount", "type=bind,src=%s,dst=/bundle,readonly" % bundle, "--mount", "type=bind,src=%s,dst=/driver,readonly" % driver, "--mount", "type=bind,src=%s,dst=/probe.js,readonly" % script, "--entrypoint", "/bundle/" + config["node_binary"], config["image"], "/probe.js"], input_text=json.dumps({"uri": uri, "heartbeat": config["heartbeat"], "nodes": self.monitoring_nodes(config, nodes), "external_tm_url": config.get("external_tm_url"), "fe_heartbeat": config.get("fe_heartbeat")}), timeout=90, failure_messages={
            "mongo_connect": "MongoDB 连接失败；核验容器网络与连接配置",
            "mongo_auth": "MongoDB 认证失败；核验秘密文件与认证库",
            "mongo_topology": "MongoDB 拓扑或副本成员不可达",
            "tm_http": "外部 TM HTTP 不可达；核验地址、网络和 TLS",
            "monitoring": "监控查询失败；核验目标分支字段、权限和节点身份"})
        return json.loads(output)

    def generate(self, name, config, candidate, record, previous=None):
        nodes = []
        old_nodes = {n["name"]: n for n in previous.get("nodes", [])} if previous else {}
        for node_name, components in config["nodes"].items():
            nodes.append({"name": node_name, "uuid": old_nodes.get(node_name, {}).get("uuid", str(uuid.uuid4())), "components": components})
        tm_names = [n["name"] for n in nodes if "TM" in n["components"]]
        secret, _ = self.secret(config)
        effective_secrets = candidate / "secrets"
        effective_secrets.mkdir(mode=0o700, exist_ok=True)
        shutil.copyfile(secret, effective_secrets / "mongodb-uri")
        secret = effective_secrets / "mongodb-uri"
        secret.chmod(0o600)
        # 容器生命周期超过部署调用；挂载构建快照，避免产品更新混入运行中脚本。
        for filename in ('test-environment-entrypoint.sh', 'test-environment-node.js'):
            shutil.copyfile(HERE / filename, candidate / filename)
        services = {}
        for node in nodes:
            directory = self.root / "nodes" / node["name"]
            if directory.resolve() != directory:
                raise EnvironmentError("节点目录不得经过符号链接")
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            backend_urls = [external_url(config["external_tm_url"]) + "/api/"] if "external_tm_url" in config else ["http://%s:3030/api/" % ("127.0.0.1" if n == node["name"] else n) for n in tm_names]
            settings = {"components": node["components"], "backend_url": ",".join(backend_urls), "uuid": node["uuid"], "tm_opts": config["java"]["tm"], "engine_opts": config["java"]["engine"], "node_binary": config["node_binary"], "startup_timeout_seconds": config["heartbeat"]["startup_timeout_seconds"]}
            if "external_tm_url" in config:
                settings["fe_process_id"] = node["uuid"]
            settings_file = candidate / (node["name"] + "-settings.json")
            write_json(settings_file, settings)
            # Docker Desktop 不能在父目录绑定挂载内创建缺失的文件挂载点。
            write_json(directory / "settings.json", settings)
            volumes = [str(candidate / "bundle") + ":/bundle:ro", str(directory) + ":/tapdata", str(settings_file) + ":/tapdata/settings.json:ro", str(secret) + ":/secret/mongo-uri:ro", str(candidate / "test-environment-entrypoint.sh") + ":/bootstrap/entrypoint.sh:ro", str(candidate / "test-environment-node.js") + ":/bootstrap/node.js:ro"]
            if config["ports"][node["name"]]["license"]:
                license_source = self.store.reference(config["ports"][node["name"]]["license"], name=name, secret=True)
                license_path = effective_secrets / "license.txt"
                shutil.copyfile(license_source, license_path)
                license_path.chmod(0o600)
                if not license_path.is_file():
                    raise EnvironmentError("许可证文件缺失")
                volumes.append(str(license_path) + ":/license/license.txt:ro")
            services[node["name"]] = {"image": config["image"], "platform": config["platform"], "hostname": self.project + "-" + node["name"], "user": "%s:%s" % (os.getuid(), os.getgid()), "environment": {"TAPDATA_ARCH": config["platform"].split("/")[1], "HOME": "/tapdata/home", "JAVA_TOOL_OPTIONS": "-Duser.home=/tapdata/home"}, "init": True, "restart": "unless-stopped", "labels": {LABEL: self.identity}, "extra_hosts": ["host.docker.internal:host-gateway"], "entrypoint": ["/bin/bash", "/bootstrap/entrypoint.sh"], "volumes": volumes, "ports": ["127.0.0.1:%s:%s" % (config["ports"][node["name"]][key], internal) for key, internal in (("tm", 3030), ("api", 3080)) if config["ports"][node["name"]][key] is not None], "stop_grace_period": "45s", "healthcheck": {"test": ["CMD", "/bundle/" + config["node_binary"], "/bootstrap/node.js", "health"], "interval": "10s", "timeout": "5s", "start_period": "%ss" % config["heartbeat"]["startup_timeout_seconds"], "retries": 3}}
        for node in nodes:
            if "TM" not in node["components"] and tm_names:
                services[node["name"]]["depends_on"] = {n: {"condition": "service_healthy"} for n in tm_names}
        write_json(candidate / "compose.json", {"services": services, "networks": {"default": {"labels": {LABEL: self.identity}}}})
        state = {"station_id": self.identity, "environment": name, "config_digest": digest(config), "secret_digest": self.secret_digest(config), "config": config, "build": candidate.name, "artifact_digest": record["artifact_digest"], "nodes": nodes, "phase": "prepared"}
        return state

    def status(self):
        state = self.state()
        containers = self.docker_resources()
        if not state:
            if containers or self.network_ids:
                raise EnvironmentError("存在未登记的工位容器，停止自动操作")
            return {"active": None, "ready": False, "containers": []}
        names = [i["Config"]["Labels"].get("com.docker.compose.service") for i in containers]
        expected = [n["name"] for n in state["nodes"]]
        if len(names) != len(set(names)) or any(n not in expected for n in names):
            raise EnvironmentError("节点资源与运行记录不一致")
        reports = []
        for info in containers:
            service = info["Config"]["Labels"]["com.docker.compose.service"]
            report = {"node": service, "expected_components": state["config"]["nodes"][service], "running": info["State"]["Running"], "health": info["State"].get("Health", {}).get("Status", "unknown")}
            if report["running"]:
                try:
                    observation = json.loads(call(["docker", "exec", info["Id"], "cat", "/tapdata/health.json"]))
                    report["components"] = observation["components"]
                    observed = observation["components"]
                    selected = state["config"]["nodes"][service]
                    mapping = {"TM": "tm", "FE": "engine", "APIServer": "api"}
                    report["components_ready"] = observed.get("launcher") is True and all(observed.get(field) is (role in selected) for role, field in mapping.items()) and all(observed.get(field) is True for role, field in (("TM", "tm_port"), ("APIServer", "api_port")) if role in selected)
                    report["observation_fresh"] = 0 <= time.time() * 1000 - observation["time"] <= 30000
                except (EnvironmentError, ValueError, KeyError):
                    report["observation_fresh"] = False
            reports.append(report)
        monitoring = {"verified": False, "nodes": []}
        if len(containers) == len(expected) and all(r["running"] for r in reports):
            try:
                monitoring = self.probe(state["config"], self.root / "builds" / state["build"] / "bundle", state["nodes"])
            except (EnvironmentError, subprocess.TimeoutExpired) as error:
                monitoring = {"verified": False, "nodes": [], "reason": str(error) if isinstance(error, EnvironmentError) else "监控查询超时"}
        ready = len(reports) == len(expected) and all(r["running"] and r["health"] == "healthy" and r.get("observation_fresh", False) and r.get("components_ready", False) for r in reports) and monitoring.get("verified", False)
        result = {"active": state["environment"], "phase": state["phase"], "ready": ready, "containers": reports, "monitoring": monitoring, "artifact_digest": state["artifact_digest"]}
        try:
            _, config = self.config(state["environment"])
            result["configuration_changed"] = (digest(config) != state["config_digest"] or self.secret_digest(config) != state["secret_digest"])
        except (ValueError, OSError):
            result["configuration_changed"] = True
        return result

    def start(self, state):
        state["phase"] = "starting"
        write_json(self.root / "active.json", state)
        try:
            self.compose("up", "-d", "--remove-orphans", timeout=state["config"]["heartbeat"]["startup_timeout_seconds"] + 300)
            deadline = time.monotonic() + state["config"]["heartbeat"]["startup_timeout_seconds"]
            while time.monotonic() < deadline:
                result = self.status()
                if result["ready"]:
                    state["phase"] = "ready"
                    write_json(self.root / "active.json", state)
                    result["phase"] = "ready"
                    return result
                time.sleep(5)
            raise EnvironmentError("启动尚未通过组件与监控验收，现场保留，可用 status 回读")
        except BaseException:
            state["phase"] = "needs-attention"
            write_json(self.root / "active.json", state)
            raise

    def remove(self, erase=True):
        state = self.state()
        containers = self.docker_resources()
        if not state:
            if containers or self.network_ids:
                raise EnvironmentError("未登记现场需先核验，不自动删除")
            if self.root.exists():
                owner = self.root / "owner.json"
                if not owner.is_file() or read_json(owner).get("station_id") != self.identity:
                    raise EnvironmentError("未登记现场需先核验，不自动删除")
                archive = self.station / "runtime/tapdata-test-env-diagnostics" / uuid.uuid4().hex
                archive.mkdir(parents=True, mode=0o700)
                for record in self.root.glob("builds/*/build-record.json"):
                    shutil.copy2(record, archive / (record.parent.name + "-build-record.json"))
                shutil.rmtree(self.root)
            return
        # 日志只保存为私有诊断文件，不输出或提交。
        archive = self.station / "runtime/tapdata-test-env-diagnostics" / uuid.uuid4().hex
        archive.mkdir(parents=True, mode=0o700)
        write_json(archive / "summary.json", {"environment": state["environment"], "artifact_digest": state["artifact_digest"], "nodes": state["nodes"], "phase": state["phase"]})
        try:
            log = self.compose("logs", "--no-color", "--tail", "200")
            path = archive / "containers.log"
            path.write_text(log)
            path.chmod(0o600)
        except EnvironmentError:
            pass
        for node in state["nodes"]:
            work = self.root / "nodes" / node["name"] / "work"
            for source in (work / "logs", work / "launcher-start.log"):
                if not source.exists():
                    continue
                if source.is_symlink() or (source.is_dir() and any(p.is_symlink() for p in source.rglob("*"))):
                    raise EnvironmentError("诊断日志含链接，保全范围需核验")
                target = archive / node["name"] / source.name
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if source.is_dir():
                    shutil.copytree(source, target)
                else:
                    shutil.copy2(source, target)
                for item in [target, *target.rglob("*")] if target.is_dir() else [target]:
                    item.chmod(0o700 if item.is_dir() else 0o600)
        state["phase"] = "stopping"
        write_json(self.root / "active.json", state)
        self.release_resources()
        state["phase"] = "stopped"
        write_json(self.root / "active.json", state)
        if erase:
            shutil.rmtree(self.root)

    def deploy(self, name=None, update=False, switch=False, reuse_mongo=False):
        state = self.state()
        resources = self.docker_resources()
        if (resources or self.network_ids) and not state:
            raise EnvironmentError("存在未登记容器，不能部署第二个环境")
        if update and not state:
            raise EnvironmentError("没有当前环境可更新")
        name, config = self.config(name or (state["environment"] if update and state else None))
        if state and state["environment"] != name and not switch:
            raise EnvironmentError("当前运行 " + state["environment"] + "；切换需显式 --switch")
        if update and state["environment"] != name:
            raise EnvironmentError("update 只更新当前环境；换配置请 deploy --switch")
        if state and state["environment"] == name and not update:
            result = self.status()
            if (digest(config) != state["config_digest"] or self.secret_digest(config) != state["secret_digest"]):
                raise EnvironmentError("配置已变化，请使用 update")
            if not result["ready"]:
                raise EnvironmentError("已有环境未就绪；请检查现场或 update，不自动重建")
            return result
        # 许可证也在停止旧环境之前检查。
        for port in config["ports"].values():
            if port["license"] and not contained(self.station / "config", port["license"]).is_file():
                raise EnvironmentError("许可证文件缺失")
        if "external_tm_url" in config and reuse_mongo:
            raise EnvironmentError("外部 TM 模式始终保留已有数据库，不使用 --reuse-mongo")
        early = self.early_probe(config)
        if early and "external_tm_url" not in config and not update and early.get("collection_count", 0) and not reuse_mongo:
            raise EnvironmentError("目标 MongoDB 已有集合；先决定保留或独立清理，尚未开始构建")
        candidate, record = self.build(config)
        record["host_preflight"] = early or {"deferred": "宿主机 Node 或 Mongo 驱动尚未准备"}
        write_json(candidate / "build-record.json", record)
        if "external_tm_url" not in config and not update and record.get("mongo_preflight", {}).get("collection_count", 0) and not reuse_mongo:
            raise EnvironmentError("目标 MongoDB 已有集合；请用户选择保留，或自行执行已审核的清理命令后重新检查；保留需显式 --reuse-mongo。未停止原环境")
        generated = self.generate(name, config, candidate, record, previous=state if update else None)
        call(["docker", "compose", "-p", self.project, "-f", str(candidate / "compose.json"), "config", "--quiet"])
        owned_ports = set()
        for info in self.docker_resources():
            for bindings in info.get("NetworkSettings", {}).get("Ports", {}).values():
                for binding in bindings or []:
                    owned_ports.add(int(binding["HostPort"]))
        for node_ports in config["ports"].values():
            for port in (node_ports["tm"], node_ports["api"]):
                if port is not None and port not in owned_ports:
                    try:
                        with socket.socket() as listener:
                            listener.bind(("127.0.0.1", port))
                    except PermissionError:
                        raise EnvironmentError("缺少宿主机端口探测权限，原环境未变")
                    except OSError:
                        raise EnvironmentError("目标宿主机端口已被占用，原环境未变")
        self.docker_resources()  # 构建耗时后再次核验归属。
        if state:
            self.remove(erase=False)
            if switch and state["environment"] != name:
                shutil.rmtree(self.root / "nodes")
        if update and state:
            for node in state["nodes"]:
                if node["name"] not in config["nodes"]:
                    path = self.root / "nodes" / node["name"]
                    if path.exists():
                        shutil.rmtree(path)
        for node in generated["nodes"]:
            (self.root / "nodes" / node["name"]).mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copy2(candidate / "compose.json", self.root / "compose.json")
        write_json(self.root / "active.json", generated)
        return self.start(generated)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["prepare-source", "prepare-inputs", "check-inputs", "configure", "list", "inspect-mongo", "deploy", "update", "status", "uninstall"])
    parser.add_argument("--station", required=True)
    parser.add_argument("--env")
    parser.add_argument("--backup", help="prepare-inputs 在多个匹配备份中选择返回的候选相对路径")
    parser.add_argument("--external-tm-url", help="prepare-inputs 生成双 FE 外部 TM 草稿")
    parser.add_argument("--config", help="configure 或 check-inputs 使用的 JSON 文件")
    parser.add_argument("--preparation", help="configure 使用的 Agent 项目准备文件；用户不填写")
    parser.add_argument("--reuse-mongo", action="store_true", help="用户明确选择保留目标库已有集合；只适用于 deploy")
    parser.add_argument("--bundle", help="inspect-mongo 使用的受管 Linux 装配目录；缺省使用当前制品")
    parser.add_argument("--switch", action="store_true", help="明确切换并清理旧节点现场")
    args = parser.parse_args(argv)
    try:
        if args.backup and args.operation != "prepare-inputs":
            raise EnvironmentError("--backup 只适用于 prepare-inputs")
        if args.switch and args.operation != "deploy":
            raise EnvironmentError("--switch 只适用于 deploy")
        if args.config and args.operation not in ("configure", "check-inputs"):
            raise EnvironmentError("--config 只适用于 configure/check-inputs")
        if args.preparation and args.operation != "configure":
            raise EnvironmentError("--preparation 只适用于 configure")
        if args.reuse_mongo and args.operation != "deploy":
            raise EnvironmentError("--reuse-mongo 只适用于 deploy")
        if args.bundle and args.operation != "inspect-mongo":
            raise EnvironmentError("--bundle 只适用于 inspect-mongo")
        if args.external_tm_url is not None and args.operation != "prepare-inputs":
            raise EnvironmentError("--external-tm-url 只适用于 prepare-inputs")
        env = Environment(args.station)
        with env.lock(args.operation):
            if args.operation == "prepare-source":
                from projects.tapdata.scripts.environment_source import prepare, PreparationError
                try:
                    result = prepare(env.station)
                except PreparationError as error:
                    raise EnvironmentError(str(error)) from None
            elif args.operation == "prepare-inputs":
                result = env.prepare_inputs(args.env, args.external_tm_url, args.backup)
            elif args.operation == "check-inputs":
                if not args.config:
                    raise EnvironmentError("check-inputs 需要 --config 文件")
                result = env.check_inputs(args.config)
            elif args.operation == "configure":
                if not args.env or not NAME.fullmatch(args.env) or not args.config:
                    raise EnvironmentError("configure 需要 --env 名称与 --config 文件")
                result = env.configure(args.env, args.config, args.preparation)
            elif args.operation == "list":
                try:
                    runtime = env.status()
                except (EnvironmentError, OSError, subprocess.TimeoutExpired):
                    runtime = {"verified": False, "ready": False, "reason": "Docker 或环境状态无法核验"}
                result = {"configurations": env.names(), "runtime": runtime}
            elif args.operation == "status":
                result = env.status()
            elif args.operation == "inspect-mongo":
                state = env.state()
                _, config = env.config(args.env or (state["environment"] if state else None))
                if args.bundle:
                    bundle = contained(env.root, args.bundle)
                elif state:
                    bundle = env.root / "builds" / state["build"] / "bundle"
                else:
                    raise EnvironmentError("先由 Agent 准备目标 Linux 制品，再提供 --bundle 只读检查；不自动清理数据库")
                result = env.probe(config, bundle, [])
            elif args.operation == "uninstall":
                state = env.state()
                if args.env and state and state["environment"] != args.env:
                    raise EnvironmentError("--env 与当前环境不一致")
                env.remove()
                result = {"uninstalled": True, "configurations": env.names(), "external_mongo": "preserved"}
            else:
                result = env.deploy(args.env, update=args.operation == "update", switch=args.switch, reuse_mongo=args.reuse_mongo)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (ValueError, OSError, KeyError, TypeError, AttributeError, IndexError, subprocess.TimeoutExpired):
        # 路径和低层异常也可能包含秘密；只输出已审查的业务异常文本。
        error = sys.exc_info()[1]
        message = str(error) if isinstance(error, EnvironmentError) else "配置、状态或工具读取失败；现场保留，请核验输入"
        print(json.dumps({"error": message}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
