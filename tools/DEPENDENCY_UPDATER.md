# 宿主依赖更新器

一键启动 EXE 调用根目录 `start_docker.ps1`，该脚本在 Docker 栈启动后启动单例宿主 Python 后台；关闭 EXE 经 `stop_docker.ps1` 等待后台完成当前更新或回退，再停栈。没有注册系统计划任务或 Codex 任务，也没有向容器挂载 Docker socket。

```powershell
.\tools\dependency_updater.ps1 -Action start
.\tools\dependency_updater.ps1 -Action status
.\tools\dependency_updater.ps1 -Action stop
```

仅使用官方 GitHub 稳定 release，正常每两小时检查，失败十五分钟后重试。AstrBot 拉取 `soulter/astrbot:<官方tag>`，核对镜像内版本、实际导入本项目桥及 OneBot 消息序列化；NeroNet 下载官方 release 列出的 linux-x64 tar.gz，验证 GitHub 发布 SHA256、归档路径和内嵌产品版本，在现有运行镜像基础上构建候选并在容器内解包保留权限。隔离探针使用 `--network none`，不挂载账号数据。

新版本通过探针、当前 QQ/Core 在线后才更新对应服务；相同或更低版本不重启。停对应服务后复制并逐文件校验账号数据，再保留最后一份回退副本。更新后等待新鲜的 Core 在线 heartbeat，失败恢复旧镜像及该服务数据；未完成的事务由下次启动恢复。`.dependency-updater/` 保存状态、固定镜像 override 和每服务一份回退备份，位于容器数据挂载之外。启动 `-Build` 仅重建 Core，并保留已固定的 NeroNet 镜像。

限制：未来上游改变资产命名、内嵌版本结构、镜像版本文件或桥 API 时，检查会保留当前版本并重试，需调整探针。隔离探针覆盖版本和桥接口，实际登录与连接由更新后 heartbeat 验证。当前发布源连接失败会延后候选下载；不会为此切换不明镜像。
