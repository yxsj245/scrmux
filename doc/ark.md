# RK3588 方舟投屏：一个 systemd 单元

本方案接管已经完成 reDroid、外置盘保护、UHID 和 MPP 配置的板子，不是空机安装包。只启用 `scrmux-ark.service`。面板和 ADB 是同一单元内的非特权进程，监控进程以 root 身份管理本机套接字、巡检和空闲关机。不要把面板用户加入 Docker 组。

## 使用

1. 通过原来的反代或局域网 `/console` 登录。浏览设备不会开机。选择已登记的安卓设备，视频选 H.264，推荐 1440p。主会话会启动已停止的容器；不会创建容器、解锁或启动游戏。
2. 手机上横放后选择「横屏全屏连接」，按需指定挖孔位置。「普通连接」使用面板设置。全屏选项会调整安卓主屏的渲染尺寸，不会新建隔离屏幕。改变尺寸需新建主会话。
3. 同一设备已有串流时选择加入，不要重复开机。桌面入口和网页仍共用采集锁，不能同时采集。最后退出后，连续空闲 1800 秒会结束容器内的应用并停机；保持 ADB 在线不算使用。

## 运行依赖和配置

- `deploy/ark/scrmux-ark.service` 是模板。安装时用旧单元 `systemctl show -p IPAddressAllow --value scrmux-ark` 的非空结果替换 `@ALLOW@`，用受管存储配置 `storage.env` 的 `DATA_ROOT` 替换 `@DATA_ROOT@`；不得放宽成全网。保留 `ark.env`、`lucky-http.env`、`devices.list`、面板数据目录、证书及现有反代。撤下旧单元的覆盖目录，以免启动旧程序。
- 在 `/opt/scrmux/ark/` 放入 `scrmux`、`supervisor.py`，把 `ffmpeg` 链接到原有 `../bin/ffmpeg`。由 root 管理这个目录，面板用户只能读和执行。`display.env` 中的 `ARK_STRETCH_DEVICE` 取登记的回环 ADB 地址，`ARK_LONG_EDGE` 取容器启动参数 `androidboot.redroid_width` 和 `androidboot.redroid_height` 的较大值。更换物理尺寸后更新该值并重启。
- 使用原有虚拟环境、`bin/video.sh`、`prepare.sh`、`devices.py`、`connect.sh`、`ark-idle.py` 以及共享的 reDroid 管理器和 MPP 编码器。服务使用系统 ADB，不再调用 ADB 包装器或视频桥。原 `ARK_VIDEO` 由监督进程覆盖为 `/run/scrmux-ark/video.sock`，只允许 root 和面板组连接。ADB 与反向握手仅绑定本机。不要对外开放这些接口。
- 受管端校验容器、端口、挂载和采集锁。Go 驱动发送 `prepare` 后再请求 `video`，直接接收硬编 H.264、解析触控尺寸及缓存关键帧。Android 只提供 AAC 和控制通道，板上 FFmpeg 将 AAC 转为 Opus。硬编准备失败时不会切换到安卓软编。
- 备份原脚本后，在 `/opt/scrmux` 下用 `patch --dry-run --fuzz=0 -p0` 检查 `deploy/ark/adb-user.patch`，匹配后再去掉 `--dry-run` 应用。它只把开机和重连脚本的 ADB 客户端改为 `setpriv` 降权，避免每次巡检启动 PAM 登录会话。ADB 服务端使用 `-L tcp:端口`，不加 `-a`；用 `ss -lntp` 确认它只监听回环地址。

## 编译与检查

在昆山独占节点选择 GLIBC 2.33，先以 `getconf GNU_LIBC_VERSION` 核验。依赖在登录节点按现有清单预取并核对完整性，构建和缓存放在计算节点临时目录。用 Vite 构建 `web` 至 `public/console` 后再编译 Go，避免嵌入空面板。运行 `go test ./sdriver/scrcpy ./nexus ./webservice ./integration/ark`，以 `CGO_ENABLED=0 GOOS=linux GOARCH=arm64` 构建主程序和 `go test -c -o ark-check ./integration/ark`。产物不需要板端安装 Go 或 Node。升级内嵌 scrcpy-server 时同步更新 `sdriver/scrcpy/config.go` 的协议声明和 JAR，重新验证音频、触控和加入。

```bash
systemctl status scrmux-ark --no-pager
systemctl list-unit-files 'scrmux*'
journalctl -u scrmux-ark -b -n 60
stat -c '%a %U:%G' /run/scrmux-ark/video.sock
```

只在无人投屏时，以面板账户和面板进程的环境执行 `ARK_TEST_STREAM=1 ./ark-check -test.v -test.timeout=120s`。这会真实开机和请求采集，但不发送游戏操作；未设置此开关时测试跳过。另需用浏览器验证登录、声音、双端加入和触控。重启该单元会断开所有网页会话。

## 回滚

切换前保存原有 8 个单元、覆盖目录、启用状态、程序、脚本和配置，并用 SQLite 在线备份数据库。若新服务异常，先停新单元，恢复原单元及覆盖目录、原 ADB 包装和桥接文件，执行 `systemctl daemon-reload`，按原状态启用 ADB、视频套接字、重连定时器、空闲监控和面板。确认旧防火墙单元已随面板启动。默认不覆盖数据库、账号、证书或安卓数据，不重建容器。

本次迁移的 `rollback.sh` 放在板端 `/opt/scrmux/rollback.XXXXXXXX/` 下（以实际目录为准），目录仅 root 可读写。先在该目录执行 `bash rollback.sh --check`，确认没有活跃连接后再执行 `bash rollback.sh --restore`。脚本还会恢复原来的 `connect.sh` 与 `prepare.sh`。回滚后以旧版说明为准。
