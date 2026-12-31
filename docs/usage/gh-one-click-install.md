# 用 GitHub CLI 安装

`gh` 只负责获取安装脚本，下载产品仍需 [Git SSH 读取权限](../security/git-ssh-access.md)。已有安装请看[更新与回退](update-and-rollback.md)。未安装 `gh` 可直接用[终端安装](../usage-guide.md#终端安装)。

准备 Git，运行 `gh auth status -h github.com`。如未登录，执行以下命令。

```sh
gh auth login --hostname github.com --git-protocol ssh --skip-ssh-key --scopes repo
```

从任意目录执行一行，获取 `main` 上的安装脚本并运行。

```sh
(s=$(gh api -H 'Accept: application/vnd.github.raw' 'repos/tapstate/agentic-ops/contents/bootstrap/install.sh?ref=main') && test -n "$s" && bash -c "$s")
```

若无终端且已明确同意[下载 Python](git-ssh-install.md#产品专用-python)，将上面的 `bash -c "$s"` 换成 `bash -c "$s" -- --confirm-python-download`。成功后打开[安装目录](../usage-guide.md#安装目录会话)。若 `gh api` 被拒绝，检查当前账号的仓库读取权限和 `repo` 授权。
