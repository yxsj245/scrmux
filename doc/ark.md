# RK3588 本机安卓投屏：一个 systemd 单元

本方案接管已经完成 reDroid、外置盘保护、UHID 和 MPP 配置的板子，不是空机安装包。只启用 `scrmux-ark.service`。面板和 ADB 是同一单元内的非特权进程，监控进程以 root 身份管理本机套接字、巡检和空闲关机。不要把面板用户加入 Docker 组。

## 使用

1. 通过 HTTPS 登录 `/console`，选择「添加设备 → 添加本机安卓」。本机指的是运行面板的服务器。列表会自动显示管理脚本创建的容器，包括已停机的实例。核对名称和端口后点「添加」，无需输入地址。浏览列表和登记都不会开机；已添加的设备不重复登记，保留自定义名。新建容器后点「刷新」即可。若显示不可用，按提示核对回环 ADB、初始化、数据盘和显示组件，不要改为对外开放 ADB。
2. 每台已登记的安卓都支持相同的设置。齿轮中可调视频码率和传输协议，默认 WebSocket（需要 WebCodecs），可改为 WebRTC；选择保存在当前浏览器，按设备生效，恢复默认会切回 WebSocket，不跟随全局协议。点击串流，在当前页申请全屏。主会话按需开机，不会解锁或启动游戏。
3. 在侧栏内上下滑动或用滚轮查找控制项。全屏按钮切换全屏或在浏览器拒绝后重试，叉号退出串流。默认提供安卓控制与状态统计；需要 AI 等扩展功能时，在插件商店的已安装列表中启用。
4. 在侧栏打开「显示调整」分别拖动左右留白，单位是设备像素，按设备在当前浏览器保存。拖动时先预览，停下约 220 毫秒后自动提交。画面尺寸为视口乘以设备像素比再减留白，奇数边向下对齐到偶数。短边至少 200、至多 2160，长边至多 3840，超界不截小。主会话控制安卓物理尺寸，加入者只改变自己的画布。切换可能引起应用重新布局；若硬件不支持，将显示失败原因。退出主会话会结束所有加入会话并请求恢复原物理尺寸。
5. 游戏强制横屏或返回竖屏时，串流跟随安卓方向更新画面和触控，不需要重连。方向与浏览器不同时画面等比居中。物理缓冲行数不足时，只尝试一次交换长短边并重新检查，仍不安全就停止。
6. 同一设备已有串流时选择加入，不要重复开机。桌面入口和网页仍共用该实例的采集锁，不能同时采集。最后退出后，连续空闲 1800 秒会结束容器内的应用并停机；保持 ADB 在线不算使用。不同设备使用独立的本机反连端口，监督进程原有的两路硬编接口并发上限不变。
7. 在普通局域网 HTTP 或浏览器缺少 WebCodecs 等必要接口时，本次连接自动使用 WebRTC 原生播放，不覆盖保存的协议。WebRTC 需要客户端能与板端建立媒体连接；反代只转发网页且 UDP 不通时，请通过受信任的 HTTPS 入口使用 WebSocket。原生播放不提供画布取帧插件功能。
8. 网页串流连续约 80 毫秒没有新画面时，板端会请求安卓重绘，避免部分手机迟迟不显示最后一次操作。正常连续出帧时不额外请求，桌面采集不变。静止时会增加少量编码和传输开销；补帧通道异常时保留原有关键帧刷新，重连可重试。

## 运行依赖和配置

- `deploy/ark/scrmux-ark.service` 是模板。安装时用旧单元 `systemctl show -p IPAddressAllow --value scrmux-ark` 的非空结果替换 `@ALLOW@`，用受管存储配置 `storage.env` 的 `DATA_ROOT` 替换 `@DATA_ROOT@`；不得放宽成全网。保留 `ark.env`、`lucky-http.env`、`devices.list`、面板数据目录、证书及现有反代。撤下旧单元的覆盖目录，以免启动旧程序。
- 在 `/opt/scrmux/ark/` 放入 `scrmux`、`supervisor.py` 和 `local_android.py`，把 `ffmpeg` 链接到原有 `../bin/ffmpeg`。由 root 管理这个目录，面板用户只能读和执行程序。新版不要求 `display.env` 指定某台设备。仅使用旧监督进程且没有 `ARK_LOCAL_DEVICES` 时，才兼容 `ARK_STRETCH_DEVICE`。
- 新监督进程把原有 `ARK_DEVICES` 清单与管理器目录的 `.scrmux-devices.list` 合并，原文件不改动。每行是 `端口 容器名`。`/run/scrmux-ark/devices.list` 是只读运行副本，不要直接修改。面板通过 `ARK_LOCAL_ANDROID` 指向的本地套接字列举、登记；新增设备立即纳入受管清单，重连和空闲巡检自动识别。删除面板卡片不删除容器、数据或受管登记。彻底退管或复用旧端口前，先停串流、停服务，备份并移除相应登记行，再启动服务。
- 在 `ARK_MANAGER` 同级的 `template` 和 `template/android12` 分别放入已验证的 ARM64 动态 `hwcomposer.redroid.so`，并在各自 `compose.gpu.yaml` 的 `services.android.volumes` 下追加只读 bind，来源 `./hwcomposer.redroid.so`，目标 `/vendor/lib64/hw/hwcomposer.redroid.so`，设置 `bind.create_host_path: false`。有实例专属挂载时核对合并后的来源。模板只影响新建或重建的容器；旧实例须先停机、备份数据并取得管理与采集锁，在原环境和项目名下核对 `docker compose config`，确认镜像、端口、其他挂载均不变，才可 `docker compose up --no-start --pull never --no-build android`。不得删除数据卷。
- 对已经初始化、重建后为 `created` 的实例，在 `/opt/scrmux` 先用 `patch --dry-run --fuzz=0 -p0 < prepare-created.patch` 核对，再去掉 `--dry-run` 应用。该修改使它与 `exited` 一样先检查运行时、挂载、磁盘和初始化标志，再按需开机。未初始化的实例仍须先通过管理脚本启动并完成初始化。
- 先确认实例已安装动态 HWC，具备 `hwc-mode.sock`、`hwcomposer.sock`，安卓没有 `wm size` 覆盖。网页采集使用 `VEPU3`，桌面保持 `VEPU2`。在无人投屏时备份并配套更新以上两项和管理器目录下的 `stream/redroid-mpp.py`，保留原权限、虚拟环境和 `mpp-library`。后者由桌面与网页共用；仅升级面板会拒绝旧握手。回退此功能时一起恢复这三项，再重启单元，不需要更换安卓镜像。
- 只允许 Mali-G610 合成、线性 RGBA DMA-BUF 直送 MPP。高度非 16 倍数时，缓冲容量仍须容纳向上对齐的完整行数，不足则拒绝。触控、网络、音频仍可用 CPU。客户端请求优先硬解，浏览器无法保证实际解码器。尺寸通过受管连接传递，切勿对外暴露 HWC 接口。
- 使用原有虚拟环境、`bin/video.sh`、`prepare.sh`、`devices.py`、`connect.sh`、`ark-idle.py` 以及共享的 reDroid 管理器和 MPP 编码器。服务使用系统 ADB，不再调用 ADB 包装器或视频桥。原 `ARK_VIDEO` 由监督进程覆盖为 `/run/scrmux-ark/video.sock`，只允许 root 和面板组连接。ADB 与反向握手仅绑定本机。不要对外开放这些接口。
- 受管端校验容器、端口、挂载和采集锁。Go 驱动发送 `prepare` 后再请求 `video`，直接接收硬编 H.264、解析触控尺寸及缓存关键帧。Android 只提供 AAC 和控制通道，板上 FFmpeg 将 AAC 转为 Opus。硬编准备失败时不会切换到安卓软编。
- 备份原脚本后，在 `/opt/scrmux` 下用 `patch --dry-run --fuzz=0 -p0` 检查 `deploy/ark/adb-user.patch`，匹配后再去掉 `--dry-run` 应用。它只把开机和重连脚本的 ADB 客户端改为 `setpriv` 降权，避免每次巡检启动 PAM 登录会话。ADB 服务端使用 `-L tcp:端口`，不加 `-a`；用 `ss -lntp` 确认它只监听回环地址。

## 编译与检查

在 GitHub Actions 选择「方舟面板与硬编验证」，或推送 `custom`。工作流构建控制台、运行 Chromium 模拟设备交互、Python 协议和 Go 测试，并生成 `scrmux-ark-arm64`。部署前对照工作流日志核验 SHA256，并为下载的 `scrmux` 恢复可执行权限。模拟测试不覆盖板端真实 GPU、硬编吞吐和手机浏览器权限。

```bash
systemctl status scrmux-ark --no-pager
systemctl list-unit-files 'scrmux*'
journalctl -u scrmux-ark -b -n 60
stat -c '%a %U:%G' /run/scrmux-ark/video.sock
```

只在无人投屏时，以面板账户和面板进程的环境执行 `ARK_TEST_STREAM=1 ./ark-check -test.v -test.timeout=120s`。默认测试清单首台，可通过 `ARK_TEST_DEVICE` 选择其他已登记的回环 ADB 地址。这会真实开机和请求采集，但不发送游戏操作；未设置此开关时测试跳过。另需用浏览器验证登录、声音、双端加入和触控。重启该单元会断开所有网页会话。

### 手机解码延迟复测

网页串流使用 H.264 Constrained High 和 POC 类型 2，明确按解码顺序显示，尝试减少手机硬解等待。保留 CABAC、分辨率、目标码率和静止补帧，桌面采集不变。仅更新此项时，备份并替换管理器目录下的 `stream/redroid-mpp.py`，退出所有观看端后新建主串流即可，无需重启服务。若 MPP 拒绝参数或手机黑屏、花屏，恢复备份后重连。

保持同一手机、浏览器、分辨率和码率，分别用 WebSocket 和 WebRTC 打开统计面板。静止 5 秒、轻划一次，再连续滑动 10 秒，记录滑动后半段的 `Decoded FPS` 和 `Decode latency`，WS 另记 `Decode queue` 和跳帧数。停下后检查最终位置是否及时更新。若静止时仍反复出现秒级等待，检查服务日志中的「静止画面补帧失败」。

WS 的 `Decode latency` 是提交视频包到解码回调的平滑耗时，队列为零也可能有已被解码器接收、尚未输出的帧。WebRTC 显示采样区间内浏览器报告的平均解码耗时。两者都不是触摸到屏幕显示的总耗时。原码流已声明零重排，是否能进一步减少等待取决于手机解码器。

## 回滚

只回退多设备升级时，先停止串流和面板，恢复本次备份中的面板程序、监督进程、采集器、`prepare.sh` 及服务单元，再重载单元并启动。不覆盖数据库和安卓数据。若还要恢复原显示组件，另在停机且持锁时恢复两个模板的原挂载配置，核对后仅重建受影响的容器。下文的八单元回滚仅适用于更早的单服务迁移。

切换前保存原有 8 个单元、覆盖目录、启用状态、程序、脚本和配置，并用 SQLite 在线备份数据库。若新服务异常，先停新单元，恢复原单元及覆盖目录、原 ADB 包装和桥接文件，执行 `systemctl daemon-reload`，按原状态启用 ADB、视频套接字、重连定时器、空闲监控和面板。确认旧防火墙单元已随面板启动。默认不覆盖数据库、账号、证书或安卓数据，不重建容器。

本次迁移的 `rollback.sh` 放在板端 `/opt/scrmux/rollback.XXXXXXXX/` 下（以实际目录为准），目录仅 root 可读写。先在该目录执行 `bash rollback.sh --check`，确认没有活跃连接后再执行 `bash rollback.sh --restore`。脚本还会恢复原来的 `connect.sh` 与 `prepare.sh`。回滚后以旧版说明为准。
