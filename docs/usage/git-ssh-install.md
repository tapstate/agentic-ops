# Git SSH 安装

使用[终端一行命令](../usage-guide.md#终端安装)前，先确认具备[仓库读取权限](../security/git-ssh-access.md)。已有安装请按[更新与回退](update-and-rollback.md)处理。

## 首次安装

命令在临时目录浅克隆 `git@github.com:tapstate/agentic-ops.git` 的 `main`，成功取出安装脚本后才执行，退出时清理临时副本。脚本写入安装配置并初始化工位登记。默认使用部分克隆，禁止隐式下载（如 `GIT_NO_LAZY_FETCH=1`）时下载产品分支的完整对象，不预取业务工程。

## 产品专用 Python

安装会查找本机可用的 Python 3.12.x，包括 PATH、uv 本地安装和常用的 pyenv 目录。要指定现有解释器，可在执行安装脚本时设置 `AGENTIC_OPS_PYTHON` 为绝对路径。显式配置无效时先修正配置。

找不到时，安装器会显示版本、来源和目标位置。确认后从 [Astral 发布页](https://github.com/astral-sh/python-build-standalone/releases/tag/20261215)下载适用平台的 CPython 3.12.16，核对固定 SHA-256 后解压到安装目录的 `.local/python`。支持 macOS、Linux（glibc 或 musl）的 arm64 和 x86_64，需要 curl、tar 和 sha256sum 或 shasum。取消、下载失败或校验不符时可重新运行原命令。

没有交互终端时默认不下载。研发同意本次下载后，将终端安装命令中的 `bash "$d/install.sh"` 换成 `bash "$d/install.sh" --confirm-python-download`。该参数不会强制重复下载。

## 自定义安装

| 选项 | 默认值 |
|---|---|
| `--install-home` | `AGENTIC_OPS_HOME` 指定的位置，未设置时为 `~/.agentic-ops` |
| `--source-pool` | `~/.agentic-ops-repos`，用于加速[独立源码下载](station-materials.md) |
| `--branch` | `main`，后续更新跟踪此分支 |
| `--repository` | 上述产品仓库。仅更换受信产品来源时指定，勿填业务仓库 |

可在一行命令的 `bash "$d/install.sh"` 后追加选项。已有产品副本时，也可设置 `ao_install` 为该副本路径后执行下例。显式参数优先。

```sh
"$ao_install/agenticops" install --install-home "$HOME/tools/agentic-ops" --source-pool "$HOME/agent-repos"
```

## 安装与初始化输出

出现“产品已安装”后，用 Agent 打开输出中的[安装目录](../usage-guide.md#安装目录会话)。失败时按阶段、退出码和 Git 报错[排查](faq.md)。进度和警告写入 stderr，成功摘要写入 stdout。安装完成只说明工具就绪，工位和业务环境在后续任务中核验。
