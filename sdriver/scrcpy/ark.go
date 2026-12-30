package scrcpy

import (
	"bytes"
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	"scrmux/consts"
)

const (
	arkPrepareTimeout = 70 * time.Second
	arkVideoTimeout   = 6 * time.Second
)

var (
	arkLoopbackPattern = regexp.MustCompile(`^127\.0\.0\.1:([1-9][0-9]{0,4})$`)
	arkScidPattern     = regexp.MustCompile(`^[0-9a-fA-F]{8}$`)
	arkDisplayPattern  = regexp.MustCompile(`^[1-9][0-9]{2,3}x[1-9][0-9]{2,3}$`)
	arkIDRStartCode    = []byte{0, 0, 1, 0x65}
)

// arkSession 是板端 MPP 直连模式的会话参数。该模式只在 ARK_VIDEO 指向 Unix
// 套接字、且设备地址是本机回环端口时启用；配置了 ARK_LOCAL_DEVICES 时还必须
// 在受管清单中，其它设备仍走原有 ADB 路径。
type arkSession struct {
	socket    string
	port      string
	failure   atomic.Pointer[string]
	requested atomic.Pointer[arkGeometry]
}

func arkReadLocalDevices(path string) []string {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var devices []string
	for _, line := range strings.Split(string(data), "\n") {
		if comment := strings.IndexByte(line, '#'); comment >= 0 {
			line = line[:comment]
		}
		fields := strings.Fields(line)
		if len(fields) < 2 {
			continue
		}
		port, err := strconv.Atoi(fields[0])
		if err != nil || port < 1 || port > 65535 || strconv.Itoa(port) != fields[0] {
			continue
		}
		devices = append(devices, "127.0.0.1:"+fields[0])
	}
	return devices
}

// ArkManagedDevices 返回本机受管的安卓 ADB 地址。配置了 ARK_LOCAL_DEVICES 时，
// 只取该清单（每行「端口 空白 名字」，# 之后为注释）；未配置清单时兼容旧的
// 单设备 ARK_STRETCH_DEVICE。
func ArkManagedDevices() []string {
	if path := os.Getenv("ARK_LOCAL_DEVICES"); path != "" {
		return arkReadLocalDevices(path)
	}
	if device := os.Getenv("ARK_STRETCH_DEVICE"); device != "" {
		return []string{device}
	}
	return nil
}

// arkSelection 是一次受管设备判定的结果，避免同一设备重复读取清单。
type arkSelection struct {
	session  *arkSession
	listMode bool
	managed  bool
}

func arkSelect(deviceID string) arkSelection {
	path := os.Getenv("ARK_LOCAL_DEVICES")
	selection := arkSelection{listMode: path != ""}
	selection.managed = slices.Contains(ArkManagedDevices(), deviceID)
	socket := os.Getenv("ARK_VIDEO")
	match := arkLoopbackPattern.FindStringSubmatch(deviceID)
	if socket == "" || match == nil || selection.listMode && !selection.managed {
		return selection
	}
	selection.session = &arkSession{socket: socket, port: match[1]}
	return selection
}

// reject 返回本机设备不允许进入普通 ADB 串流的原因。旧部署只在指定设备缺少
// 硬编接口时拒绝；清单模式还拒绝未登记的回环设备，避免绕过受管端校验退到
// 软编。普通非回环设备和非受管部署不受影响。
func (s arkSelection) reject(deviceID string) error {
	if s.listMode && !s.managed && arkLoopbackPattern.MatchString(deviceID) {
		return errors.New("该本机回环设备尚未登记，请先在面板添加本机安卓后再串流")
	}
	if s.managed && s.session == nil {
		return errors.New("本机安卓缺少硬编接口，已禁止回退，请检查服务配置后重试")
	}
	return nil
}

// ArkAdaptive 判断设备是否由清单或旧配置指定并可使用方舟模式。
func ArkAdaptive(id string) bool {
	selection := arkSelect(id)
	return selection.managed && selection.session != nil
}

// ArkDevice 判断设备是否由清单或旧配置指定为方舟受管设备。
func ArkDevice(id string) bool {
	return arkSelect(id).managed
}

// listenArkProxy 为清单模式下的受管设备分配独立的回环代理端口，避免多台并发
// 串流抢占固定端口。
func listenArkProxy() (net.Listener, string, error) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return nil, "", err
	}
	return listener, strconv.Itoa(listener.Addr().(*net.TCPAddr).Port), nil
}

func arkSize(display string) (*arkGeometry, error) {
	var w, h uint32
	if arkDisplayPattern.MatchString(display) {
		_, _ = fmt.Sscanf(display, "%dx%d", &w, &h)
	}
	if min(w, h) < 200 || min(w, h) > 2160 || max(w, h) > 3840 || (w|h)&1 != 0 {
		return nil, fmt.Errorf("显示尺寸必须为偶数，短边 200 至 2160，长边不超过 3840，请调整窗口或留白后重试")
	}
	return &arkGeometry{w, h, w, h}, nil
}

func (da *ScrcpyDriver) ResizeArk(display string) error {
	if da.ark == nil || da.videoConn == nil {
		return fmt.Errorf("当前设备不支持物理尺寸切换")
	}
	g, err := arkSize(display)
	if err != nil {
		return err
	}
	var packet [8]byte
	binary.BigEndian.PutUint32(packet[:4], g.width)
	binary.BigEndian.PutUint32(packet[4:], g.height)
	if err := da.videoConn.SetWriteDeadline(time.Now().Add(arkVideoTimeout)); err != nil {
		return err
	}
	da.ark.requested.Store(g)
	da.arkGeo.Store(nil)
	if _, err := da.videoConn.Write(packet[:]); err != nil {
		da.videoConn.Close()
		return fmt.Errorf("发送硬件尺寸失败，请重新连接：%w", err)
	}
	return nil
}

func (da *ScrcpyDriver) ArkDone() <-chan struct{} {
	if da.ark == nil {
		return nil
	}
	return da.ctx.Done()
}

func (da *ScrcpyDriver) ArkFailure() string {
	if reason := da.ark.failure.Load(); reason != nil {
		return *reason
	}
	return "硬编串流中断，请检查合成器与 MPP 后重新连接"
}

// prepare 请求板端准备容器。未登记的端口会在特权端校验中失败，从而阻止回环
// 设备回退到安卓软编；必须在探测安卓音频编码器之前调用。
func (a *arkSession) prepare(ctx context.Context) error {
	dialCtx, cancel := context.WithTimeout(ctx, arkPrepareTimeout)
	defer cancel()
	dialer := net.Dialer{Timeout: arkPrepareTimeout}
	conn, err := dialer.DialContext(dialCtx, "unix", a.socket)
	if err != nil {
		return fmt.Errorf("连接板端硬编接口失败：%w", err)
	}
	defer conn.Close()
	return arkPrepareConn(conn, a.port, arkPrepareTimeout)
}

func arkPrepareConn(conn net.Conn, port string, timeout time.Duration) error {
	if err := conn.SetDeadline(time.Now().Add(timeout)); err != nil {
		return fmt.Errorf("设置硬编接口超时失败：%w", err)
	}
	if _, err := io.WriteString(conn, "prepare "+port+"\n"); err != nil {
		return fmt.Errorf("发送按需开机请求失败：%w", err)
	}
	var reply [6]byte
	if _, err := io.ReadFull(conn, reply[:]); err != nil {
		return fmt.Errorf("容器启动或安卓连接检查失败：%v；请查看按需开机日志后重试", err)
	}
	if string(reply[:]) != "ready\n" {
		return fmt.Errorf("容器启动或安卓连接检查失败，请查看按需开机日志后重试")
	}
	return nil
}

// openVideo 复用旧 video.sh 协议：video 端口 码率 长边上限 [宽x高]，收到
// VEPU3 后同一连接还可发送物理尺寸；旧采集器可能软件缩放，必须拒绝。
func (a *arkSession) openVideo(rate, limit int, display string) (net.Conn, error) {
	conn, err := net.DialTimeout("unix", a.socket, arkVideoTimeout)
	if err != nil {
		return nil, fmt.Errorf("连接板端硬编视频接口失败：%w", err)
	}
	if err := conn.SetDeadline(time.Now().Add(arkVideoTimeout)); err != nil {
		conn.Close()
		return nil, fmt.Errorf("设置硬编视频超时失败：%w", err)
	}
	line := fmt.Sprintf("video %s %d %d %s\n", a.port, rate, limit, display)
	if _, err := io.WriteString(conn, line); err != nil {
		conn.Close()
		return nil, fmt.Errorf("发送硬编视频请求失败：%w", err)
	}
	var hello [6]byte
	if _, err := io.ReadFull(conn, hello[:]); err != nil {
		conn.Close()
		return nil, fmt.Errorf("硬编接口握手失败：%w", err)
	}
	if string(hello[:]) != "VEPU3\n" {
		conn.Close()
		return nil, fmt.Errorf("硬编协议不兼容，请更新板端采集器后重试")
	}
	// 握手完成后流式读取由驱动生命周期控制，停止时关闭连接即可解除阻塞。
	if err := conn.SetDeadline(time.Time{}); err != nil {
		conn.Close()
		return nil, fmt.Errorf("清除硬编视频超时失败：%w", err)
	}
	return conn, nil
}

// arkStartVideo 通知板端开始输出 MPP 帧。
func arkStartVideo(conn net.Conn) error {
	if err := conn.SetWriteDeadline(time.Now().Add(arkVideoTimeout)); err != nil {
		return fmt.Errorf("设置硬编视频超时失败：%w", err)
	}
	if _, err := io.WriteString(conn, "1"); err != nil {
		return fmt.Errorf("启动硬编视频失败：%w", err)
	}
	if err := conn.SetWriteDeadline(time.Time{}); err != nil {
		return fmt.Errorf("清除硬编视频写超时失败：%w", err)
	}
	return nil
}

// arkKeyframe 去掉 IDR 之前的数据（MPP 会在首个 IDR 前写入 SEI），并把三字节
// 起始码补成驱动侧要求的四字节起始码。
func arkKeyframe(data []byte) ([]byte, error) {
	offset := bytes.Index(data, arkIDRStartCode)
	if offset < 0 {
		return nil, fmt.Errorf("硬编关键帧缺少 IDR")
	}
	out := make([]byte, 1+len(data)-offset)
	out[0] = 0
	copy(out[1:], data[offset:])
	return out, nil
}

type arkGeometry struct {
	width       uint32
	height      uint32
	touchWidth  uint32
	touchHeight uint32
}

type arkGeometryState = atomic.Pointer[arkGeometry]

func (g arkGeometry) matches(want *arkGeometry) bool {
	return want == nil || g == *want || g == (arkGeometry{want.height, want.width, want.touchHeight, want.touchWidth})
}

// arkParseGeometry 校验并解析 MPP 的 12 字节头 + 8 字节附带尺寸。校验条件与
// 旧 bridge.py 一致：画面不得大于触控区域，长宽比误差不超过 2 像素。
func arkParseGeometry(header, extra []byte) (*arkGeometry, error) {
	if len(header) < 12 || len(extra) < 8 {
		return nil, fmt.Errorf("硬编画面尺寸数据无效")
	}
	w := binary.BigEndian.Uint32(header[4:8])
	h := binary.BigEndian.Uint32(header[8:12])
	lw := binary.BigEndian.Uint32(extra[0:4])
	lh := binary.BigEndian.Uint32(extra[4:8])
	if w == 0 || h == 0 || w > lw || h > lh || lw > 4096 || lh > 4096 {
		return nil, fmt.Errorf("硬编画面与触控比例不匹配，请恢复原生分辨率")
	}
	diff := int64(w)*int64(lh) - int64(h)*int64(lw)
	if diff < 0 {
		diff = -diff
	}
	longest := lw
	if lh > longest {
		longest = lh
	}
	if diff > 2*int64(longest) {
		return nil, fmt.Errorf("硬编画面与触控比例不匹配，请恢复原生分辨率")
	}
	return &arkGeometry{width: w, height: h, touchWidth: lw, touchHeight: lh}, nil
}

// arkMapTouch 把以视频画面为基准的触摸/滚轮坐标换算到主屏触控尺寸。首个
// 几何包未到或尺寸不匹配时返回 false，与旧桥接丢弃此类控制包的语义一致。
func arkMapTouch(geometry *arkGeometry, x, y, width, height uint32) (uint32, uint32, uint32, uint32, bool) {
	if geometry == nil || geometry.width == 0 || geometry.height == 0 ||
		geometry.touchWidth == 0 || geometry.touchHeight == 0 ||
		geometry.width != width || geometry.height != height {
		return 0, 0, 0, 0, false
	}
	scale := func(value, source, target uint32) uint32 {
		scaled := uint64(value) * uint64(target) / uint64(source)
		if scaled >= uint64(target) {
			return target - 1
		}
		return uint32(scaled)
	}
	return scale(x, width, geometry.touchWidth), scale(y, height, geometry.touchHeight),
		geometry.touchWidth, geometry.touchHeight, true
}

// prepareServerOptions 把传给 scrcpy-server 的参数改成只采集音频与控制：
// 视频由 MPP 提供，显示固定主屏，坐标由驱动侧直接映射。
func (a *arkSession) prepareServerOptions(options map[string]string) (string, error) {
	if options["video_codec"] != consts.CODEC_TYPE_H264 {
		return "", fmt.Errorf("方舟主屏硬编需要选择 H.264")
	}
	display := options["new_display"]
	if display != "" {
		g, err := arkSize(display)
		if err != nil {
			return "", err
		}
		a.requested.Store(g)
	}
	delete(options, "vd_destroy_content")
	delete(options, "vd_system_decorations")
	delete(options, "video_encoder")
	for _, key := range []string{"audio", "control"} {
		if options[key] != "true" && options[key] != "false" {
			return "", fmt.Errorf("%s 开关无效，请检查串流参数后重试", key)
		}
	}
	options["display_id"] = "0"
	delete(options, "new_display")
	options["video"] = "false"
	options["send_device_meta"] = "false"
	if !arkScidPattern.MatchString(options["scid"]) {
		return "", fmt.Errorf("无效的投屏会话编号")
	}
	rate, err := strconv.Atoi(options["video_bit_rate"])
	if err != nil {
		return "", fmt.Errorf("请检查 Scrmux 的码率和长边上限")
	}
	limit := 0
	if value, ok := options["max_size"]; ok && value != "" {
		limit, err = strconv.Atoi(value)
		if err != nil {
			return "", fmt.Errorf("请检查 Scrmux 的码率和长边上限")
		}
	}
	if rate < 100_000 || rate > 100_000_000 || limit < 0 || (limit != 0 && (limit < 128 || limit > 16384)) {
		return "", fmt.Errorf("请检查 Scrmux 的码率和长边上限")
	}
	return display, nil
}
