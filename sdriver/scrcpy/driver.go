package scrcpy

import (
	"bytes"
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"os/exec"
	"scrmux/consts"
	"scrmux/sdriver"
	"scrmux/sdriver/comm"
	"scrmux/utils"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

type ScrcpyDriver struct {
	VideoChan chan sdriver.AVBox
	AudioChan chan sdriver.AVBox
	// Device -> Browser 的消息通道,主要用于传递剪贴板内容,以及文本消息(浏览器Toast显示). 下游依然可以使用MsgChan来发送消息(非只读)
	MsgChan chan sdriver.Event
	// Browser-> Device 的消息通道,主要用于传递控制事件(触摸、按键、滚动、旋转、剪贴板等)
	ControlChan chan sdriver.Event

	// LinearBuffer 管理器
	videoBuffer atomic.Pointer[videoLinearBuffer]
	audioBuffer *comm.LinearBuffer

	metaMu     sync.RWMutex
	mediaMeta  sdriver.MediaMeta
	deviceName string

	videoConn   net.Conn
	audioConn   net.Conn
	controlConn net.Conn

	audioTranscoderPath string
	audioTranscoderDone chan struct{}

	options map[string]string

	capabilities sdriver.DriverCaps

	ctx       context.Context
	cancel    context.CancelFunc
	adbClient *ADBClient
	scid      string

	ark    *arkSession
	arkGeo *arkGeometryState

	cacheMutex         sync.RWMutex
	LastVPS            []byte
	LastSPS            []byte
	LastPPS            []byte
	LastIDR            []byte
	LastPTS            uint64
	LastIDRRequestTime time.Time
	lastAV1IDRRequest  time.Time
}

type videoLinearBuffer struct {
	buffer *comm.LinearBuffer
	size   int
}

// UpdateBitrate resizes the video buffer for approximately two seconds of
// bitrate (in bits per second), bounded by 8 MiB and 64 MiB. It does not change the encoder.
func (da *ScrcpyDriver) UpdateBitrate(bitrate int) error {
	if bitrate <= 0 {
		return fmt.Errorf("invalid video bitrate: %d", bitrate)
	}
	const minSize = 8 * 1024 * 1024
	const maxSize = 64 * 1024 * 1024
	size := bitrate / 4
	if bitrate%4 != 0 {
		size++
	}
	if size < minSize {
		size = minSize
	} else if size > maxSize {
		size = maxSize
	}
	log.Printf("[scrcpy-driver] video bitrate: %d, updating video buffer size to %d bytes", bitrate, size)
	da.videoBuffer.Store(&videoLinearBuffer{
		buffer: comm.NewLinearBuffer(size),
		size:   size,
	})
	return nil
}

func parseVideoBitrate(value string) (int, error) {
	if strings.HasSuffix(strings.ToUpper(value), "K") ||
		strings.HasSuffix(strings.ToUpper(value), "M") ||
		strings.HasSuffix(strings.ToUpper(value), "G") {
		return utils.ParseBitrate(value)
	}
	return utils.ParseMbps(value, 1_000_000)
}

// 一个ScrcpyDriver对应一个scrcpy实例，通过本地端口建立三个连接：视频、音频、控制
func New(config map[string]string) (_ *ScrcpyDriver, retErr error) {
	var err error
	da := &ScrcpyDriver{
		VideoChan:   make(chan sdriver.AVBox, 2),
		AudioChan:   make(chan sdriver.AVBox, 2),
		MsgChan:     make(chan sdriver.Event, 10),
		ControlChan: make(chan sdriver.Event, 2),
		audioBuffer: comm.NewLinearBuffer(4 * 1024 * 1024), // 4MB 音频缓冲区

		// scid: GenerateSCID(),
		scid: "00000000",

		capabilities: sdriver.DriverCaps{
			Platform:  sdriver.PLATFORM_ANDROID,
			Protocol:  sdriver.PROTOCOL_SCRCPY,
			Abilities: sdriver.ABILITY_CAN_SHELL,
		},
	}
	da.ctx, da.cancel = context.WithCancel(context.Background())
	// da.localMode = utils.IsLocalRootMode()
	da.adbClient = NewADBClient(config["device_id"], da.scid, da.ctx)
	defer func() {
		if retErr != nil {
			if da.ark != nil && da.videoConn != nil {
				da.videoConn.Close()
			}
			da.adbClient.Stop()
			da.cancel()
		}
	}()

	// 板端直连模式：准备容器必须在音频编码探测之前完成。
	selection := arkSelect(config["device_id"])
	da.ark = selection.session
	if err := selection.reject(config["device_id"]); err != nil {
		return nil, err
	}
	if da.ark != nil {
		if config["new_display"] == "true" {
			if _, err := arkSize(config["new_display_resolution"]); err != nil {
				return nil, err
			}
		}
		da.arkGeo = &arkGeometryState{}
		if err := da.ark.prepare(da.ctx); err != nil {
			return nil, err
		}
	}

	applyStreamDefaults(config)

	if config["audio"] == "true" {
		supportOpus := false
		if da.ark == nil {
			supportOpus, err = da.adbClient.SupportOpusAudio()
			if err != nil {
				return nil, err
			}
		}
		if err := da.configureAudio(config, supportOpus); err != nil {
			return nil, err
		}
	}

	data, err := scrcpyServerData.ReadFile(SCRCPY_EMBED_PATH)
	if err != nil {
		log.Printf("[scrcpy] read scrcpy-server failed: %v", err)
		return nil, err
	}

	var listener net.Listener
	// 初始化失败时释放监听和已建立的连接。
	defer func() {
		if retErr == nil {
			return
		}
		if listener != nil {
			listener.Close()
		}
		for _, conn := range []net.Conn{da.videoConn, da.audioConn, da.controlConn} {
			if conn != nil {
				conn.Close()
			}
		}
	}()

	localPort := SCRCPY_PROXY_PORT_DEFAULT
	if da.ark != nil && selection.listMode {
		// 受管本机设备各自使用独立回环端口，多台并发串流时不抢占固定端口。
		listener, localPort, err = listenArkProxy()
		if err != nil {
			return nil, fmt.Errorf("无法监听本机安卓反连端口，请检查网络后重试：%w", err)
		}
	}
	scrcpyServerPath := SCRCPY_SERVER_ANDROID_DST

	// 多台设备同时启动时不能共用同一个待推送文件。
	server, err := os.CreateTemp("", "scrcpy-server-*")
	if err != nil {
		return nil, fmt.Errorf("创建安卓服务端临时文件失败，请检查临时目录后重试：%w", err)
	}
	defer os.Remove(server.Name())
	_, err = server.Write(data)
	closeErr := server.Close()
	if err := errors.Join(err, closeErr); err != nil {
		return nil, fmt.Errorf("写入安卓服务端临时文件失败，请检查磁盘后重试：%w", err)
	}

	da.adbClient.ReverseRemove(fmt.Sprintf("localabstract:scrcpy_%s", da.scid))
	err = da.adbClient.Reverse(fmt.Sprintf("localabstract:scrcpy_%s", da.scid), "tcp:"+localPort)
	if err != nil {
		log.Printf("[scrcpy] Set up reverse tunnel failed: %v", err)
		// listener.Close()
		return nil, err
	}
	log.Printf("[scrcpy] set up reverse tunnel success: localabstract:scrcpy_%s -> tcp:%s", da.scid, localPort)

	err = da.adbClient.PushScrcpyServer(server.Name(), SCRCPY_SERVER_ANDROID_DST)
	if err != nil {
		log.Printf("[scrcpy] Push scrcpy-server failed: %v", err)
		return nil, err
	}

	if listener == nil {
		listenAddr := ":" + localPort
		if os.Getenv("ARK_VIDEO") != "" {
			// 板端的全部 ADB 反连都走本机，不能因选择其它设备而放开监听。
			listenAddr = "127.0.0.1:" + localPort
		}
		listener, err = net.Listen("tcp", listenAddr)
		if err != nil {
			log.Printf("[scrcpy] cannot listen on port %s: %v", localPort, err)
			return nil, err
		}
	}

	// da.adbClient.cancel()
	log.Printf("[scrcpy] driver config: %v", config)
	// video_codec_options_webrtc := "max-bframes=0"
	var max_size int
	switch config["video_quality"] {
	case "720p":
		max_size = 1280
	case "1080p":
		max_size = 1920
	case "1440p":
		max_size = 2560
	case "2160p":
		max_size = 3840
	default:
		max_size = 1920
	}
	max_fps, err := strconv.Atoi(config["max_fps"])
	if err != nil {
		max_fps = 120
	}
	video_bit_rate_str, ok := config["video_bit_rate"]
	if !ok || video_bit_rate_str == "" {
		video_bit_rate_str = "4M"
		config["video_bit_rate"] = "4M" // 默认 4 Mbps
	}
	video_bit_rate, err := parseVideoBitrate(video_bit_rate_str)
	if err != nil {
		return nil, fmt.Errorf("invalid video bit rate: %v", err)
	}
	if video_bit_rate <= 0 {
		video_bit_rate = fallbackBitrate(config)
	}
	if err := da.UpdateBitrate(video_bit_rate); err != nil {
		return nil, err
	}

	// video_codec_options_user := config["video_codec_options"]
	// if video_codec_options_user != "" {
	// 	video_codec_options_webrtc = video_codec_options_user
	// 	log.Printf("Using user-provided video codec options: %s", video_codec_options_user)
	// }
	video_codec_options := "max-bframes=0"
	if config["intra_refresh"] == "true" {
		// if strings.HasSuffix(video_codec_options_webrtc, ",") {
		// 	video_codec_options_webrtc += "intra-refresh-period=120,i-frame-interval=-1"
		// }
		video_codec_options += ",intra-refresh-period=300,i-frame-interval=-1"
		// video_codec_options = strings.TrimPrefix(video_codec_options, ",")
		log.Printf("Enabling intra refresh for the video stream: %s", video_codec_options)
	} else {
		video_codec_options += ",i-frame-interval=4"
	}

	options := map[string]string{
		"CLASSPATH":           scrcpyServerPath,
		"Version":             SCRCPY_VERSION,
		"scid":                da.scid,
		"max_size":            strconv.Itoa(max_size),
		"max_fps":             strconv.Itoa(max_fps),
		"video":               config["video"],
		"video_bit_rate":      strconv.Itoa(video_bit_rate),
		"video_codec":         config["video_codec"],
		"video_codec_options": video_codec_options, // bitrate-mode=2 to enable CBR
		"audio":               config["audio"],
		// "audio_bit_rate":      config["audio_bit_rate"],
		// "audio_codec_options": "durationUs=10000", // 10ms
		"control": config["control"],
		// "raw_stream": "true",
		"cleanup":   "true",
		"log_level": "info",

		"video_encoder": config["video_encoder"],
		"audio_codec":   consts.CODEC_TYPE_OPUS,
	}
	// For test
	// da.audioTranscoderPath, _ = exec.LookPath("ffmpeg")

	if da.audioTranscoderPath != "" {
		options["audio_codec"] = "aac"
	}
	if config["video_encoder"] != "" {
		options["video_encoder"] = config["video_encoder"]
		log.Printf("Using user-specified video encoder: %s", config["video_encoder"])
	}
	// if config["no_video_codec_options"] == "true" {
	// 	delete(options, "video_codec_options")
	// 	log.Println("User requested to disable video codec options, ignoring all codec options.")
	// }
	if config["new_display"] == "true" {
		options["new_display"] = config["new_display_resolution"]
	}

	if da.ark != nil {
		arkDisplay, err := da.ark.prepareServerOptions(options)
		if err != nil {
			return nil, err
		}
		delete(options, "max_size")
		conn, err := da.ark.openVideo(video_bit_rate, 0, arkDisplay)
		if err != nil {
			return nil, err
		}
		da.videoConn = conn
		if options["audio"] == "true" || options["control"] == "true" {
			da.adbClient.StartScrcpyServerImmediate(options)
		}
		if err := arkStartVideo(conn); err != nil {
			return nil, err
		}
	} else {
		da.adbClient.StartScrcpyServer(options)
	}
	da.options = options
	// log.Println("Scrcpy server started successfully")
	// conns := make([]net.Conn, 3)
	log.Println("start tcp listening")

	// 设置一个总的超时时间，如果在这个时间内没有建立所有连接，就认为失败
	// scrcpy-server 启动失败通常会很快退出，或者根本连不上
	timeout := time.Second * 5
	setAcceptDeadline(listener, timeout)

	if da.ark != nil {
		// 板端视频直接来自 MPP 的 Unix 连接，不经过 scrcpy server，也没有
		// 设备名/编码声明握手；音频与控制连接仍由 server 反向连入。
		da.deviceName = config["device_id"]
		da.capabilities.Abilities |= sdriver.ABILITY_CAN_VIDEO
		da.mediaMeta.VideoCodec = consts.CODEC_TYPE_H264
	} else if options["video"] == "true" {
		conn, err := listener.Accept()
		if err != nil {
			log.Printf("[scrcpy] Accept failed (可能是 scrcpy-server 启动失败): %v", err)
			listener.Close()
			da.adbClient.ReverseRemove(fmt.Sprintf("localabstract:scrcpy_%s", da.scid))
			return nil, fmt.Errorf("failed to accept connection from scrcpy-server: %v", err)
		}
		da.videoConn = conn
		err = da.readDeviceMeta(da.videoConn)
		if err != nil {
			log.Println("Failed to read device metadata:", err)
			return nil, err
		}
		log.Printf("[scrcpy] Connected Device: %s", da.deviceName)
		da.capabilities.Abilities |= sdriver.ABILITY_CAN_VIDEO
		codecID := readCodecID(da.videoConn)
		da.mediaMeta.VideoCodec = codecID
	}
	if options["audio"] == "true" {
		conn, err := listener.Accept()
		if err != nil {
			log.Printf("[scrcpy] Accept failed (可能是 scrcpy-server 启动失败): %v", err)
			listener.Close()
			da.adbClient.ReverseRemove(fmt.Sprintf("localabstract:scrcpy_%s", da.scid))
			return nil, fmt.Errorf("failed to accept connection from scrcpy-server: %v", err)
		}
		da.audioConn = conn
		codecID := readCodecID(conn)
		if codecID == "\x00\x00\x00\x00" {
			conn.Close()
			da.audioConn = nil
			config["audio"] = "false"
			msg := "[scrcpy] Device could not capture audio; audio is disabled."
			log.Print(msg)
			da.MsgChan <- sdriver.TextMsgEvent{Msg: msg}
		} else {
			if da.audioTranscoderPath != "" && codecID == "\x00aac" {
				codecID = consts.CODEC_TYPE_OPUS
			} else if codecID != consts.CODEC_TYPE_OPUS {
				return nil, fmt.Errorf("unsupported scrcpy audio codec ID %q", codecID)
			} else if da.audioTranscoderPath != "" {
				return nil, fmt.Errorf("scrcpy returned Opus when AAC was requested")
			}
			da.capabilities.Abilities |= sdriver.ABILITY_CAN_AUDIO
			da.mediaMeta.AudioCodec = codecID
			log.Println("Scrcpy Audio Connection Established")
		}
	}
	if options["control"] == "true" {
		conn, err := listener.Accept()
		if err != nil {
			log.Printf("[scrcpy] Accept failed (可能是 scrcpy-server 启动失败): %v", err)
			listener.Close()
			da.adbClient.ReverseRemove(fmt.Sprintf("localabstract:scrcpy_%s", da.scid))
			return nil, fmt.Errorf("failed to accept connection from scrcpy-server: %v", err)
		}
		da.controlConn = conn
		da.capabilities.Abilities |= sdriver.ABILITY_CAN_INPUT
		da.capabilities.Abilities |= sdriver.ABILITY_CAN_UHID
		da.capabilities.Abilities |= sdriver.ABILITY_CAN_CLIPBOARD
		log.Println("Scrcpy Control Connection Established")
	}

	listener.Close()

	tuneReadBuffer(da.videoConn, videoSocketBuffer)
	tuneReadBuffer(da.audioConn, audioSocketBuffer)

	return da, nil
}

func (da *ScrcpyDriver) configureAudio(config map[string]string, supportOpus bool) error {
	config["audio_codec"] = consts.CODEC_TYPE_OPUS
	if supportOpus {
		return nil
	}
	path, err := exec.LookPath("ffmpeg")
	if err != nil {
		if !errors.Is(err, exec.ErrNotFound) {
			return fmt.Errorf("find ffmpeg for AAC transcoding: %w", err)
		}
		config["audio"] = "false"
		msg := "[scrcpy] Device has no Opus encoder and ffmpeg was not found; audio is disabled."
		log.Print(msg)
		da.MsgChan <- sdriver.TextMsgEvent{Msg: msg}
		return nil
	}
	da.audioTranscoderPath = path
	log.Println("[scrcpy] Device has no Opus encoder; transcoding AAC to Opus with ffmpeg.")
	return nil
}

const (
	defaultVideoBitrate = 4_000_000
	videoSocketBuffer   = 4 << 20
	audioSocketBuffer   = 64 << 10
)

// applyStreamDefaults fills in the stream switches the web UI leaves out for
// never-configured devices; scrcpy-server would otherwise wait for sockets
// that are never opened.
func applyStreamDefaults(config map[string]string) {
	defaults := map[string]string{
		"video":       "true",
		"audio":       "true",
		"control":     "true",
		"video_codec": consts.CODEC_TYPE_H264,
	}
	for key, val := range defaults {
		if config[key] == "" {
			config[key] = val
		}
	}
}

// fallbackBitrate replaces a zero or negative bitrate, which would make the
// encoder emit no frames, with the default and records it in config.
func fallbackBitrate(config map[string]string) int {
	log.Printf("[scrcpy] bitrate %q is not usable, using %d bps", config["video_bit_rate"], defaultVideoBitrate)
	config["video_bit_rate"] = "4M"
	return defaultVideoBitrate
}

func setAcceptDeadline(l net.Listener, d time.Duration) {
	if dl, ok := l.(interface{ SetDeadline(time.Time) error }); ok {
		dl.SetDeadline(time.Now().Add(d))
	}
}

func tuneReadBuffer(c net.Conn, size int) {
	if buf, ok := c.(interface{ SetReadBuffer(int) error }); ok {
		buf.SetReadBuffer(size)
	}
}
func (da *ScrcpyDriver) ShowDeviceInfo() {
	log.Printf("[scrcpy] Device Name: %s", da.deviceName)
	log.Printf("[scrcpy] media Meta: %v", da.mediaMeta)
}

func (da *ScrcpyDriver) readDeviceMeta(conn net.Conn) error {
	// 1. Device Name (64 bytes)
	nameBuf := make([]byte, 64)
	_, err := io.ReadFull(conn, nameBuf)
	if err != nil {
		return err
	}
	log.Println("read nameBuf from scrcpy: ", string(nameBuf))
	da.deviceName = string(nameBuf)
	return nil
}

func (da *ScrcpyDriver) updateVideoMetaFromSPS(sps []byte, codec string) {
	// log.Printf("last SPS len=%d, new SPS len=%d", len(da.LastSPS), len(sps))
	if da.LastSPS != nil && bytes.Equal(da.LastSPS, sps) {
		// log.Println("SPS unchanged, no need to update video meta")
		return
	}
	var spsInfo comm.SPSInfo
	var err error
	switch codec {
	case consts.CODEC_TYPE_H264:
		spsInfo, err = comm.ParseSPS_H264(sps, true)
	case consts.CODEC_TYPE_H265:
		spsInfo, err = comm.ParseSPS_H265(sps)
	default:
		log.Println("Unknown codec type for SPS parsing:", codec)
		return
	}

	if err != nil {
		log.Println("Failed to parse SPS for video meta update:", err)
		return
	}
	da.updateSize(spsInfo.Width, spsInfo.Height)
}

func (da *ScrcpyDriver) updateSize(width, height uint32) {
	da.metaMu.Lock()
	defer da.metaMu.Unlock()
	if da.mediaMeta.Width == width && da.mediaMeta.Height == height {
		return
	}
	da.mediaMeta.Width = width
	da.mediaMeta.Height = height
	select {
	case da.MsgChan <- sdriver.UpdateVideoMetaEvent{Width: width, Height: height}:
	default:
		log.Printf("[scrcpy] Failed to send UpdateVideoMetaEvent, channel full")
	}
	// log.Printf("[scrcpy] Updated Video Meta from session packet: Width=%d, Height=%d", da.mediaMeta.Width, da.mediaMeta.Height)
}

func readScrcpyFrameHeader(headerBuf []byte, header *ScrcpyFrameHeader) error {

	ptsAndFlags := binary.BigEndian.Uint64(headerBuf[0:8])
	packetSize := binary.BigEndian.Uint32(headerBuf[8:12])

	// 提取标志位
	isConfig := (headerBuf[0] & 0x40) != 0
	isKeyFrame := (headerBuf[0] & 0x20) != 0

	// 提取PTS (低61位)
	pts := ptsAndFlags & 0x1FFFFFFFFFFFFFFF
	header.IsConfig = isConfig
	header.IsKeyFrame = isKeyFrame
	header.PTS = pts
	header.Size = packetSize
	return nil
}

func readCodecID(conn net.Conn) string {
	// Codec ID (4 bytes)
	codecBuf := make([]byte, 4)
	if _, err := io.ReadFull(conn, codecBuf); err != nil {
		log.Println("Failed to read codec ID:", err)
		return ""
	}

	if string(codecBuf) == "\x00av1" {
		return consts.CODEC_TYPE_AV1
	}
	return string(codecBuf)
}

func createCopy(src []byte, context string) []byte {
	if len(src) == 0 {
		log.Printf("createCopy called with src length: %d, context: %s", len(src), context)
		log.Println("createCopy called with empty src")
		return nil
	}
	dst := make([]byte, len(src))
	copy(dst, src)
	return dst
}

func ShowFrameHeaderInfo(header ScrcpyFrameHeader) {
	log.Printf("[scrcpy] Frame Header - PTS: %d, Size: %d, IsConfig: %v, IsKeyFrame: %v",
		header.PTS, header.Size, header.IsConfig, header.IsKeyFrame)
}
