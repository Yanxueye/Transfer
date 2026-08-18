# RepoBeam

RepoBeam 通过电脑屏幕和 Android 手机摄像头离线传输 Git 代码仓库，传输期间不需要网络、移动硬盘、U 盘或生成中间视频。

```text
Git repository -> standard Git bundle -> live color/fountain stream
               <- git clone           <- Android camera receiver
```

核心命令：

```powershell
python -m pip install -e .

repobeam inspect D:\code\my-project
repobeam prepare D:\code\my-project D:\transfer\my-project.bundle
repobeam send D:\transfer\my-project.bundle

repobeam assemble D:\received D:\received\my-project.bundle
repobeam restore D:\received\my-project.bundle D:\code\restored-project
```

光学发送端已经作为自包含网页内置，不需要在线加载。Android 接收端使用经过真机验证的 [CameraFileCopy/CFC](https://github.com/sz3/cfc/releases)。完整安装说明、脏工作区快照、Git LFS/子模块限制、200 MiB 参数以及手机拍摄方法见 [REPOBEAM.md](REPOBEAM.md)。

RepoBeam 的最终产物是 Git 官方 bundle，可由 Git 自行验证和克隆，不使用 `.p2o` 或自定义目录归档格式。
