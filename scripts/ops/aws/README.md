# AWS 后端与编程沙箱一起发布

GitHub Actions 继续使用现有的 `Deploy AWS backend`、部署 SSH 密钥和受限 SSH 命令。通过 CI 的 main 提交由 Lightsail 下载和部署。`smartai-deploy` 是服务器发布命令的维护源。镜像在 Lightsail 以现有 `smartai` 账号和 rootless Podman 构建，因此 GitHub 和 AWS 都无需配置镜像仓库。

私有仓库下，Actions 用任务自带的 `GITHUB_TOKEN`（`contents: read`）核对 GitHub `main`。Lightsail 使用另一个仓库级只读 Deploy Key 拉取并打包通过 CI 的源码。服务器会再次核对 `main`，如果拉到的版本已经变化，就停止这次部署。原有 `AWS_BACKEND_DEPLOY_SSH_KEY` 仍用于 Actions 连接 Lightsail。

每次发布先在目标版本验证镜像。在构建输入相同的情况下复用本机镜像。验证包括四项隔离检查、Python 函数返回、标准输入和请求校验。验证通过后，把不可变镜像 ID 写入该版本的 `.runner.env`，再切换 `/opt/smartai/current`。systemd 从这一目录读取镜像 ID。启动后检查主服务的 `/ready`、线上进程实际加载的镜像 ID，以及发布前在运行的管理端。

未执行数据库迁移时，启动或就绪失败会把后端和镜像一起切回上一次发布，并检查恢复结果。停服或备份阶段中断时，发布脚本会启动旧服务，并核对原先在运行的服务的就绪接口和原镜像。Alembic 一旦开始，失败或中断均须管理员确认数据库版本，再决定恢复步骤。日志记录完整备份和候选发布目录的位置。已发布版本的镜像应与对应版本一同保留，供回滚使用。

## 管理端按需开关

Mac 已配置管理员 SSH 别名 `smartai-aws`、可信主机密钥和远端免交互 sudo 后，双击 [开启管理端.command](mac/开启管理端.command)。它按需启动管理端，建立仅监听本机回环地址的 SSH 隧道，验证登录页后打开 [管理端](http://127.0.0.1:18001/login)。重复开启会复用专用隧道。若 18001 端口已被其他程序占用，请先退出自己的旧隧道。请勿把管理端暴露到公网。

用完退出登录、关掉管理页，确认其他管理员都已退出，再双击 [关闭管理端.command](mac/关闭管理端.command)。这会停止整台主机的管理端和本机专用隧道。现有连接、未完成的正式账号清理、查询失败或发布占锁时会拒绝关闭。关停后再检查一次正式账号清理，如出现新任务或查询失败会尝试重新启动。连接检查无法发现所有空闲登录。仅关闭浏览器不会停止服务。脚本不改开机设置，主机重启后按 systemd 原配置启动。

每个新版本始终构建并校验管理端页面，随同后端一起切换 `/opt/smartai/current`。管理端已正常停止时，发布、迁移、恢复及重复发布都跳过 8001 就绪探针，也不会拉起管理端。下次开启使用最近一次成功发布的代码和页面。离线时无法验证运行时功能，请在下次开启后验证管理端业务。管理端已开启时，照常更新并检查就绪状态。服务单元缺失、失败或正在切换时停止发布，请先排查。主服务、数据库和沙箱检查不变。

已安装旧版发布工具的服务器需单独升级一次。合并 PR 不会覆盖 `/usr/local/sbin/smartai-deploy`。先按下文核对并暂存三个审核过的文件，在现有主机上比对旧工具 SHA-256 和服务配置。仅限旧版校验值一致时执行以下命令。

```bash
sudo bash ./install-deploy-tool 5288679f50fc90955d7082104524e33d5038e0fad65237f9970b417375390ed0
sudo /usr/local/sbin/smartai-deploy --self-check
```

需要回退工具时，先开启管理端。核对安装输出的备份目录中旧工具的校验值，使用备份工具和已审核的原安装脚本与配置文件，以当前已安装版本的校验值执行相同安装流程，再做自检。旧工具要求管理端在线，关闭脚本会拒绝在该版本上停服。

## 班级作答 ZIP 上传入口

正式教师 ZIP 文件上限为 150 MiB。发布此功能时，将同目录的 `class-submission-upload.nginx.conf` 安装到 `/etc/nginx/snippets/`，在正式 API 的 HTTPS `server` 内、与 `location /` 同级的位置添加 `include /etc/nginx/snippets/class-submission-upload.nginx.conf;`。作答上传路由采用现有的转发地址、请求头和超时，整条请求限 160 MiB，其中 ZIP 最多 150 MiB，名单最多 5 MiB，另留 5 MiB 给 multipart 边界和其他表单字段。ZIP 解压后合计最多 200 MiB、500 个文件，每份作答最多 20 MiB。先运行 `sudo nginx -t`，成功后运行 `sudo systemctl reload nginx`。可用一份超过 100 MiB 的合成班级 ZIP 从教师页面核验端到端上传。

## 首次启用

1. 在 GitHub 审核这个目录下的发布工具和测试。保留现有 GitHub Actions Secrets 与 SSH 配置。为新建或重建的服务器在 `/etc/smartai/github-deploy/` 生成 Ed25519 密钥 `id_ed25519`，目录权限 `0700`，私钥权限 `0600`，仅 root 可访问。将公钥加入仓库 Settings → Deploy keys，保持 **Allow write access** 未勾选。把 [GitHub 官方 Ed25519 主机公钥](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints) 写入同目录的 `known_hosts`。
2. 合并前，把审核过的 `smartai-deploy`、`40-release-runner.conf` 和 `install-deploy-tool` 复制到 Lightsail 上的管理员暂存目录。用管理员账号运行以下一次性安装。校验值对应本次改造前审核过的服务器脚本。如果不符，先比对服务器版本再安装。

   ```bash
   sudo bash ./install-deploy-tool f2cd09ac86cad6a4097053de9f118d01577b9656f02824f99936a31f3740dd7d
   ```

   安装会备份原发布脚本，为 `smartai.service` 增加一条读取配置的规则，并核对现有服务。它保留 `30-oci-runner.conf` 中的镜像，作为第一次配套发布之前以及回滚到旧目录时的后备。安装只重读 systemd 配置，不重启应用。
3. 合并 PR，等待 main 的 CI 与原部署流程。核对部署日志中的候选检查、已启动服务的 `/ready` 和进程镜像，以及 `current` 对应目录的 `.runner.env`。首次上线后，无需手改镜像 ID、追加 GitHub Secrets 或单独重启。

之后修改发布工具本身时，审核后同样由管理员安装该工具。项目的正常后端与沙箱镜像更新由已安装的工具自动处理。
