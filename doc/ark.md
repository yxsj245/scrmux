# RK3588 本机安卓投屏：一个 systemd 单元

本方案接管已经完成 reDroid、外置盘保护、UHID 和 MPP 配置的板子，不是空机安装包。只启用 `scrmux-ark.service`。面板和 ADB 是同一单元内的非特权进程，监控进程以 root 身份管理本机套接字、巡检和空闲降载。不要把面板用户加入 Docker 组。

## 多台安卓同时挂机

先按下文登记设备，分别打开单机串流、启动游戏，再退出串流。默认退出不会关机；支持从面板手动关机，或由管理员为单台设备启用空闲关机。面板自身启动不会拉起已停止的容器。

| 状态 | 安卓物理模式 | 视频开销 |
| --- | --- | --- |
| 单机操作 | 浏览器实际像素，刷新率恢复实例启动值；桌面使用启动尺寸 | 原生 DMA-BUF 直通 MPP，加入者复用主流 |
| 多屏预览 | 按启动比例缩至长边最多 1152，最高 10 Hz | 每台只更新自己的格子，共用一张 RGA 画布和一路 H.264 硬编 |
| 无采集会话 | 按启动比例缩至长边最多 960，最高 5 Hz | 关闭采集、重绘和编码；只保留安卓和游戏 |

从 HTTPS 控制台打开「多屏预览」，选择 2 至 16 台正在运行、没有被其它采集占用的本机安卓。每格 288×480，按列表顺序从左到右排列。需要浏览器支持 WebCodecs、代理允许实时输出。点击格子先退出整幅预览，再进入对应设备的单机操作。预览不提供声音和直接触摸；隐藏页面或退出会释放整组。单机仍以主会话断开为退出，切换标签页不等于主会话断开。并发上限按接口连接数计，整幅预览占一个。

本板 V4L2 RGA 按线性 AR24 原样覆盖，不做图层透明混合。源和目标矩形最小 34×34，超窄画面、驱动不能描述的跨页尾部或不支持的缓冲布局会报错。主线内核升级后先在空闲板上用原虚拟环境运行 `python -B -m unittest discover -s deploy/ark -v`，核对色块、旋转、布局切换与释放测试；无硬件的 CI 会跳过实机用例。

采集锁还在时，空闲巡检不能改显示，也不会关机。正常断开时采集器请求降档；服务重启、外部开机或采集被强杀由每 8 秒一次的巡检补偿。不要再启动旧 `ark-idle.py`；已有的 `IDLE_SECONDS` 只对开启自动关机的设备生效。HWC 同时更改刷新周期、物理模式和低频呈现节奏，不是抽掉投屏帧。用 `dumpsys SurfaceFlinger` 的 `activeMode`、`--latency` 第一行及 `dumpsys gfxinfo 包名 framestats` 分别验证模式、调度周期和应用绘制间隔。不同游戏可能重建界面、限制后台逻辑或自行提交离屏绘制，部署前用目标游戏验证持续挂机。不要把面板解码帧率当成游戏渲染帧率。

这里共享的是合成后的显存缓冲和编码通道：HWC 经 SCM_RIGHTS 交付 DMA-BUF，RGA 读完即确认，MPP 读画布后才允许下一轮写入。投屏本身不合并账号、游戏文件、进程地址空间或游戏引擎私有纹理。独立的[文件共享管理](ark-storage.md)负责同版本预装和方舟公共资源。

### 多核调度与排查

单机和多屏预览都通过 `/dev/mpp_service` 编码 H.264。两颗 VEPU580 按独立编码会话自动分配，不要绑核。单路不拆帧；加入同一串流不新建编码器，整幅拼屏也只建一个。单机准备、采集和拼屏共用两个接口名额，监督进程只在检查名额、启动和登记子进程时互斥，不串行编码。达到上限时先退出一路，等采集进程结束后重试。

普通投屏在观看端解码，不经过板端 RKVDEC 或 VEPU121。可选的 MCP 连续截图另走 FFmpeg 软件解码和 JPEG 编码，不影响普通投屏的编解码选择。无需为此放宽服务设备白名单。无其他转码时，在两台不同的安卓上分别开主串流，对比前后 `grep rkvenc-core /proc/interrupts` 的各行总数，两个核都应增加；只开一路时单核增加是正常的。

拼屏与行对齐画布优先从本板 4 GiB 以下的 `default_cma_region` 分配，缺少该设备或分配失败时尝试 `system`。这不改变安卓交付的源缓冲。若提交缓冲区报 `errno 22` 且内核同时报告 `rockchip-rga ... swiotlb buffer is full`，检查源缓冲和画布的分配位置，减小尺寸或释放其它画布后重试。仅更新这两项修复时，先备份和替换监督进程 `supervisor.py` 与管理器的 `stream/rga.py`，无人投屏时重启 `scrmux-ark` 即可，回退时成对恢复。内核多核调度本身不要求重启该服务。

## 使用

1. 通过 HTTPS 登录 `/console`，选择「添加设备 → 添加本机安卓」。本机指的是运行面板的服务器。列表会自动显示管理脚本创建的容器，包括已停机的实例。核对名称和端口后点「添加」，无需输入地址。浏览列表和登记都不会开机；已添加的设备不重复登记，保留自定义名。新建容器后点「刷新」即可。若显示不可用，按提示核对回环 ADB、初始化、数据盘和显示组件，不要改为对外开放 ADB。
2. 每台已登记的安卓都支持相同的设置。齿轮中可调视频码率和传输协议，默认 WebSocket（需要 WebCodecs），可改为 WebRTC；选择保存在当前浏览器，按设备生效，恢复默认会切回 WebSocket，不跟随全局协议。点击串流，在当前页申请全屏。主会话按需开机，不会解锁或启动游戏。
3. 在侧栏内上下滑动或用滚轮查找控制项。全屏按钮切换全屏或在浏览器拒绝后重试，叉号退出串流。默认提供安卓控制与状态统计；需要 AI 等扩展功能时，在插件商店的已安装列表中启用。
4. 在侧栏打开「显示调整」分别拖动左右留白，单位是设备像素，按设备在当前浏览器保存。拖动时先预览，停下约 220 毫秒后自动提交。画面尺寸为视口乘以设备像素比再减留白，奇数边向下对齐到偶数。短边至少 200、至多 2160，长边至多 3840，超界不截小。主会话控制安卓物理尺寸，加入者只改变自己的画布。切换可能引起应用重新布局；若硬件不支持，将显示失败原因。退出主会话会结束所有加入会话并请求空闲模式。
5. 游戏强制横屏或返回竖屏时，串流跟随安卓方向更新画面和触控，不需要重连。方向与浏览器不同时画面等比居中。物理缓冲行数不足时由 RGA 写入对齐画布，失败才尝试一次交换长短边并重新检查，仍不安全就停止，不走 CPU 缩放。
6. 同一设备已有串流时选择加入，不要重复开机。桌面入口、网页和多屏预览共用实例采集锁，不能同时采集同一实例。不同设备使用独立的本机反连端口，监督进程原有的两路硬编接口并发上限不变。
7. 在普通局域网 HTTP 或浏览器缺少 WebCodecs 等必要接口时，本次连接自动使用 WebRTC 原生播放，不覆盖保存的协议。WebRTC 需要客户端能与板端建立媒体连接；反代只转发网页且 UDP 不通时，请通过受信任的 HTTPS 入口使用 WebSocket。原生播放不提供画布取帧插件功能。
8. 网页串流连续约 80 毫秒没有新画面时，板端会请求安卓重绘，避免部分手机迟迟不显示最后一次操作。正常连续出帧时不额外请求，桌面采集不变。静止时会增加少量编码和传输开销；补帧通道异常时保留原有关键帧刷新，重连可重试。

### 账户分配与手机电源

- 用管理员密码或通行密钥登录，在「设置 → 账户 → 普通用户」创建用户，勾选该用户可以使用的设备并保存。普通用户只看到分配给自己的设备，可以操作串流、拼屏以及使用设备卡上的电源按钮，但不能添删设备、分享串流或使用面板的高级调试接口。撤销设备分配或删除用户会结束其受影响的串流。已有管理员账户及其设备无需迁移操作。
- 正在运行的手机可在设备卡点击「关机」。如果还有单机或多屏采集，请先退出采集再重试。已停机且**没有开启自动关机**的手机才显示「开机」；打开串流仍会按需启动设备。开机使用现有受管准备流程，关机不会删除容器和数据。
- 管理员可在设备卡上逐台开启「自动关机」，默认关闭。开启后，设备没有采集活动并达到原来的空闲时长才会关机；默认 1800 秒（30 分钟），部署若已有 `IDLE_SECONDS` 则沿用该值。面板内开关不改时长。开启前请确认这台手机不需要无人挂机；游戏在后台运行并不等于有人在采集。

### ADB 调试（局域网直连、NPS 或 Lucky）

ADB 调试默认关闭，服务重启后需重新开启。管理员在受管手机的设备设置中打开「允许 ADB 调试」，每行填写一个允许连接的精确 IPv4 或 IPv6 地址。直连填客户端的局域网 IP，经代理访问填代理实际看到的客户端 IP（从公网访问时通常是出口 IP）。不要填网段、域名、端口，也不要用代理本身的地址代替客户端。关掉开关或更换白名单会断开该手机的旧 ADB 连接。白名单不能识别面板账户，也不能区分同一出口 IP 背后的客户端；不会修改手机自身的 ADB 认证。

**从局域网直连：** 将 `ARK_ADB_LISTEN_IP` 设为板端明确的局域网地址，使 systemd 和主机防火墙允许所需局域网客户端访问 ADB 端口。在 QtScrcpy 填写板端局域网 IP 和设备端口，或执行 `adb connect <板端局域网IP>:<设备端口>`。即使同一个监听地址也供 NPS 或 Lucky 使用，局域网客户端仍可直接连接，按实际 TCP 来源匹配白名单，不需要 PROXY v2。

**用 NPS 穿透（推荐同机运行 `npc`）：**

1. 若只需要同机代理，设置 `ARK_ADB_LISTEN_IP=127.0.0.2`；若同时需要局域网直连，或 `npc` 不在本机网络命名空间，则使用板端实际的局域网地址。将 `ARK_ADB_TRUSTED_PROXY_IP` 设为板端实际看到的 `npc` 来源地址（同机通常为 `127.0.0.1`），仅从该对端读取 PROXY v2 首部。防火墙按需放行代理和局域网客户端，不直接对公网开放板端监听。不要把 `127.0.0.1:<设备端口>` 或系统 ADB 服务端口作为 NPS 目标；那会绕过面板白名单。
2. 在 NPS 创建 **TCP 隧道**，目标填 `127.0.0.2:<设备端口>`（或上一步配置的内网监听地址），公网端口自行选定，为每台需要远程调试的手机创建一条规则。使用支持该功能的 NPS，在隧道设置中选择 **Proxy Protocol V2**，例如 [djylb/nps 的官方说明](https://github.com/djylb/nps/blob/master/docs/reference/features-http.md#proxy-protocol)。NPS 公网入口应根据实际 TCP 来源生成首部，不可接受公网客户端自行声明的来源。无 PROXY v2 的普通 TCP 隧道不能传递真实 IP，SCRMUX 会拒绝，不会以 `npc` 的地址代替客户地址。
3. 从允许的网络执行 `adb connect <NPS公网主机>:<NPS公网端口>`；IPv6 地址写成 `[IPv6]:端口`。面板域名只有在解析到 NPS 公网入口时才可用作 ADB 地址。部署后再从一个不在白名单的地址确认连接失败，并验证关闭开关后已有会话被断开。

**用 Lucky 转发：** 网页可继续走普通 HTTPS 反代；ADB 要另建 TCP 端口转发，在支持该选项的 Lucky 上启用「追加 ProxyProtocolV2」，禁用从不受信公网来源接收代理首部。`ARK_ADB_TRUSTED_PROXY_IP` 填面板实际看到的 Lucky TCP 来源。普通 `X-Forwarded-For` 和 `X-Real-IP` 请求头只适用于网页，不用于 ADB。只用局域网直连时不需要配置 `ARK_ADB_TRUSTED_PROXY_IP`。保留 systemd 和主机防火墙约束，不要将 `IPAddressAllow` 放宽到全网。

### QtScrcpy / scrcpy 直连硬编（Android 12 和 16）

已接入的 Android 12 和 16 实例使用 H.264，编码器留空。`scrcpy -s <序列号> --list-encoders` 中 H.264 应只有 `OMX.redroid.h264.encoder`。它是安卓 MediaCodec 的 Surface 输入组件，编码在宿主 VEPU 上完成。服务未就绪、设备忙、不支持的输入或显式选择 Google H.264 软编都会失败，不回退。该策略影响实例内所有使用系统 AVC 编码的应用，包括可能不兼容的字节缓冲录制；不改变 H.264 解码、其他格式、自带编码器或 Windows 解码方式。

- 只连接 ADB 不提刷。首帧到来时恢复启动刷新率，保持当下物理尺寸以免编码器反复重建。退出后由空闲巡检降档。与网页版、桌面、拼屏按实例互斥，共用两个并发名额。要切换入口先断开原投屏。
- 「新建虚拟显示屏」可填 `1080x1920/320`，斜杠后是 **DPI**，帧率在另一项填 `60`。新屏不是主屏的复制。只有一个归属 shell 的 scrcpy 副屏，且该屏为空或仅有 Android 16 的系统副屏桌面时，安装了 `io.scrmux.desktop` 的设备会直接显示铺满窗口的应用网格，可搜索、点开应用，返回键回到列表。未安装时沿用 Launcher3 右下角抽屉。已有应用的副屏不抢焦点。也可用 `scrcpy --new-display=1080x1920/320 --start-app=com.android.settings` 直接打开设置。
- **声音单独连接**：QtScrcpy 视频服务的 `audio=false` 是正常参数。在主窗口设备框选中同一台设备，点「开始音频」，不需要「安装 sndcpy」。音频走系统输出，不采集麦克风，默认不再由安卓本地播放。关闭视频窗口不等于停止音频；换设备或结束时点「停止音频」或完全退出 Qt。不要同时运行其他音频转发。
- **Windows 原声按钮**：需要可从 PATH 启动的 `pwsh.exe`、`scrcpy.exe` 及 Qt 目录内的 `adb.exe`。将 `deploy/ark/qt-audio/` 中两个文件一起放到 QtScrcpy 目录。脚本使用 Qt 传入的设备和回环端口，端口仅跟踪启停，声音由独立的 `scrcpy --no-video --no-window --no-control --require-audio --audio-source=output --audio-codec=raw --audio-buffer=80` 播放。此设置对这份客户端所连的设备生效，须支持 scrcpy 系统音频转发。若启动失败，检查 Qt 日志和 `%TEMP%\scrmux-audio.log`，停止音频后重试。要恢复原版音频，先停止播放，再从对应 QtScrcpy 发行包提取原 `sndcpy.bat` 替换。
- 故障先查 `journalctl -u scrmux-ark` 和 `adb logcat -s ScrmuxOMX scrcpy ACodec`。核对 `dumpsys SurfaceFlinger` 的 `activeMode` 和 `mIdealPeriod`，连续滑动核实实际出帧及 `/proc/interrupts` 的 `rkvenc-core` 增量。静止时不保证持续满帧。不要单靠编码器名字判定硬编。

**板外准备**：确认目标有 32 位 ARM `vendor.media.omx`、reDroid 原厂 OMX 插件与 `OMX.redroid.h264.encoder` 声明，`debug.stagefright.ccodec=0`，GBM 线性 RGBA/RGBX，并已登记到本机设备清单。两版分别核对原厂清单和启动参数；镜像更新后重新验证，不跨镜像盲用覆盖。使用 Windows NDK 和 [AOSP OpenMAX 头文件目录](https://android.googlesource.com/platform/frameworks/native/+/refs/heads/main/headers/media_plugin/media/openmax/)，从同一目标复制原 `vendor/etc/media_codecs_google_video.xml` 和基础 `compose.yaml` 至板外。输出目录必须独立于模板：

```powershell
# 先设置 ANDROID_NDK_HOME，$headers、$out、$serial、$original、$template 和虚拟环境解释器 $python。
$api = adb -s $serial shell getprop ro.build.version.sdk
./deploy/ark/omx/build.ps1 -Headers $headers -Api $api -Output $out
& $python -B deploy/ark/omx/prepare.py $original $template $out
```

**副屏桌面单独更新**：在 Windows 上使用 JDK、目标 Android SDK 的平台库、构建工具和同一签名库，先在进程环境中设置 `DESKTOP_STORE_PASS`，再执行下列命令。应用没有 HOME 注册，不替换主桌面。配套更新 `virtual_display.py` 后在下次新建副屏时生效，不必重启服务。以下安装命令仅用于单机更新。模板预装需同步更新对应版本的共享目录。

```powershell
./deploy/ark/desktop/build.ps1 -AndroidJar $androidJar -Tools $buildTools -Api $api -KeyStore $keyStore -Output $out
adb -s $serial install -r "$out/desktop.apk"
```

**新建模板**：在管理器的 `template/android12/omx`（12）、`template/omx`（16）分别放入已验证的 `compose.omx.yaml`、`media_codecs_google_video.xml`、`libOmxCore.so`。把签名一致的桌面 APK 以 0644 放在 `template/preload/<安卓版本>/io.scrmux.desktop/Desktop.apk`，目录 0755，随只读预装在开机时扫描。管理器先应用 `omx/manager.patch`，再应用 `omx/rollout.patch`，各补丁只应用一次。新建实例复制本版硬编组件并自动写入配置，缺组件则拒绝创建。新实例还需通过面板登记并保持本机 ADB 访问策略，未登记的编码请求会被拒绝。

**已有实例**：先在隔离实例验证，确认目标没有活跃观看。持有管理锁和实例采集锁操作。将 `deploy/ark` 下的 `omx.py`、`virtual_display.py`、`render.py`、`supervisor.py` 与 `local_android.py` 配套安装到面板程序目录，保留 root 属主。在管理器目录用 `patch --dry-run --fuzz=0 -p0` 核对 `omx/manager.patch` 后再应用。将三个板外产物放到目标实例目录下的 `omx/`，设置该实例的 `OMX_DIR` 为此绝对路径、`OMX_SOCKET_DIR` 为管理器同级的 `stream/omx`（root 创建、0711，只有编码套接字），在 `COMPOSE_FILE` 的 `compose.preload.yaml` 前插入生成的 `compose.omx.yaml` 的绝对路径。不要挂载其他控制套接字，不开放网络端口。

在原项目名和环境下对比 `docker compose config`：只应增加三个只读挂载和 `androidboot.use_redroid_omx=1`。核实外置盘、运行时和本地镜像未变后执行 `docker compose up --no-start --pull never --no-build android`，再启动实例和面板。重启面板会关闭临时 ADB 放行，需管理员重新开启。仅撤销单台硬编时，停机持锁，移除该实例的 `OMX_DIR`、`OMX_SOCKET_DIR` 和 `COMPOSE_FILE` 中的硬编覆盖项，核对差异后按同样命令重建；不要删除数据卷。多实例推广后不得只撤下仍被其他实例依赖的服务端。

## 运行依赖和配置

- 先将各实例与模板的显示库升级为支持 `<III` 小端 `0x80000000 | 宽、高、Hz` 请求和 `0xc0000000 | 宽` 同模式重新枚举、回 ASCII `2` 的 `redroid-hwc`，在停机和持锁状态下原子替换挂载源，再启动容器。旧组件只回 `1`，不能用于本版本。安卓 12 如果物理模式已变但调度器仍为旧周期，会在 1 秒后尝试一次重新枚举，再核对实际调度周期。
- 一次配套升级：把 `render.py` 与 `supervisor.py`、`local_android.py`、`scrmux` 放一起，`rga.py` 与 `redroid-mpp.py` 放在管理器的 `stream/` 下。用 `/sys/class/video4linux/video*/name` 中名称恰好为 `rockchip-rga` 的设备对应的 `/dev/videoN` 替换单元的 `@RGA_DEVICE@`。不要授权整个摄像头设备组。检测路径变化后重新生成单元，执行 `systemctl daemon-reload` 再重启服务。`ARK_MOSAIC` 由监督进程设置为受限的本机 Unix 套接字，不能向外部开放。回滚要一起恢复原单元、原脚本、面板和显示库；旧版会重新启用超时停机。

- `deploy/ark/scrmux-ark.service` 是模板。安装时用旧单元 `systemctl show -p IPAddressAllow --value scrmux-ark` 的非空结果替换 `@ALLOW@`，用受管存储配置 `storage.env` 的 `DATA_ROOT` 替换 `@DATA_ROOT@`；不得放宽成全网。保留 `ark.env`、`lucky-http.env`、`devices.list`、面板数据目录、证书及现有反代。撤下旧单元的覆盖目录，以免启动旧程序。
- 在 `/opt/scrmux/ark/` 放入 `scrmux`、`supervisor.py` 和 `local_android.py`，把 `ffmpeg` 链接到原有 `../bin/ffmpeg`。由 root 管理这个目录，面板用户只能读和执行程序。新版不要求 `display.env` 指定某台设备。仅使用旧监督进程且没有 `ARK_LOCAL_DEVICES` 时，才兼容 `ARK_STRETCH_DEVICE`。
- 新监督进程把原有 `ARK_DEVICES` 清单与管理器目录的 `.scrmux-devices.list` 合并，原文件不改动。每行是 `端口 容器名`。`/run/scrmux-ark/devices.list` 是只读运行副本，不要直接修改。面板通过 `ARK_LOCAL_ANDROID` 指向的本地套接字列举、登记；新增设备立即纳入受管清单，重连和空闲巡检自动识别。删除面板卡片不删除容器、数据或受管登记。彻底退管或复用旧端口前，先停串流、停服务，备份并移除相应登记行，再启动服务。
- 在 `ARK_MANAGER` 同级的 `template` 和 `template/android12` 分别放入已验证的 ARM64 动态 `hwcomposer.redroid.so`，并在各自 `compose.gpu.yaml` 的 `services.android.volumes` 下追加只读 bind，来源 `./hwcomposer.redroid.so`，目标 `/vendor/lib64/hw/hwcomposer.redroid.so`，设置 `bind.create_host_path: false`。有实例专属挂载时核对合并后的来源。模板只影响新建或重建的容器；旧实例须先停机、备份数据并取得管理与采集锁，在原环境和项目名下核对 `docker compose config`，确认镜像、端口、其他挂载均不变，才可 `docker compose up --no-start --pull never --no-build android`。不得删除数据卷。
- 对已经初始化、重建后为 `created` 的实例，在 `/opt/scrmux` 先用 `patch --dry-run --fuzz=0 -p0 < prepare-created.patch` 核对，再去掉 `--dry-run` 应用。该修改使它与 `exited` 一样先检查运行时、挂载、磁盘和初始化标志，再按需开机。未初始化的实例仍须先通过管理脚本启动并完成初始化。
- 先确认实例已安装动态 HWC，具备 `hwc-mode.sock`、`hwcomposer.sock`，安卓没有 `wm size` 覆盖。网页采集使用 `VEPU3`，桌面保持 `VEPU2`。在无人投屏时备份并配套更新以上两项和管理器目录下的 `stream/redroid-mpp.py`，保留原权限、虚拟环境和 `mpp-library`。后者由桌面与网页共用；仅升级面板会拒绝旧握手。回退此功能时一起恢复这三项，再重启单元，不需要更换安卓镜像。
- 只允许 Mali-G610 合成、线性 RGBA DMA-BUF、RGA 硬件处理及 MPP 硬编。单机直通高度非 16 倍数时，缓冲容量仍须容纳向上对齐的完整行数。触控、网络、音频仍可用 CPU。客户端请求优先硬解，浏览器无法保证实际解码器。尺寸通过受管连接传递，切勿对外暴露 HWC 接口。
- 使用原有虚拟环境、`bin/video.sh`、`prepare.sh`、`devices.py`、`connect.sh` 以及共享的 reDroid 管理器和 MPP 编码器。服务使用系统 ADB，不再调用 ADB 包装器或视频桥。原 `ARK_VIDEO` 由监督进程覆盖为 `/run/scrmux-ark/video.sock`，只允许 root 和面板组连接。ADB 与反向握手仅绑定本机。不要对外开放这些接口。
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
