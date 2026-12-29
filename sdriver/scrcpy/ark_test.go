package scrcpy

import (
	"bufio"
	"bytes"
	"encoding/binary"
	"io"
	"net"
	"testing"
	"time"

	"scrmux/consts"
	"scrmux/sdriver"
)

func TestNewArkSessionDetection(t *testing.T) {
	t.Setenv("ARK_VIDEO", "/run/scrmux-ark.sock")
	session := newArkSession("127.0.0.1:5557")
	if session == nil || session.port != "5557" || session.socket != "/run/scrmux-ark.sock" {
		t.Fatalf("loopback device session = %+v", session)
	}
	for _, deviceID := range []string{"192.168.1.10:5557", "127.0.0.1", "127.0.0.1:0", "127.0.0.1:abc", "127.0.0.2:5557"} {
		if session := newArkSession(deviceID); session != nil {
			t.Errorf("device %q must use the generic ADB path, got %+v", deviceID, session)
		}
	}
	t.Setenv("ARK_VIDEO", "")
	if session := newArkSession("127.0.0.1:5557"); session != nil {
		t.Fatalf("empty ARK_VIDEO must disable native MPP, got %+v", session)
	}
}

func TestArkDynamicSize(t *testing.T) {
	for _, size := range []string{"3840x2160", "2160x3840", "2320x1080", "200x200"} {
		if _, err := arkSize(size); err != nil {
			t.Fatal(size, err)
		}
	}
	for _, size := range []string{"3842x2160", "3000x3000", "1081x2320", "198x200", "1080x2400\n"} {
		if _, err := arkSize(size); err == nil {
			t.Fatal("未拒绝非法尺寸", size)
		}
	}
	client, server := net.Pipe()
	defer client.Close()
	defer server.Close()
	d := &ScrcpyDriver{ark: &arkSession{}, videoConn: client, arkGeo: &arkGeometryState{}}
	d.arkGeo.Store(&arkGeometry{2400, 1080, 2400, 1080})
	result := make(chan error, 1)
	go func() { result <- d.ResizeArk("2320x1080") }()
	var packet [8]byte
	if _, err := io.ReadFull(server, packet[:]); err != nil {
		t.Fatal(err)
	}
	if err := <-result; err != nil || d.arkGeo.Load() != nil || binary.BigEndian.Uint32(packet[:]) != 2320 || binary.BigEndian.Uint32(packet[4:]) != 1080 {
		t.Fatalf("切换时必须暂停触控并发送新尺寸：%x %v", packet, err)
	}
}

func TestArkAppRotation(t *testing.T) {
	want := &arkGeometry{1154, 2510, 1154, 2510}
	rotated := arkGeometry{2510, 1154, 2510, 1154}
	if !rotated.matches(want) || !want.matches(want) {
		t.Fatal("游戏横竖屏切换应保持触控")
	}
	rotated.touchWidth = 2490
	if rotated.matches(want) {
		t.Fatal("不能接受触控区域未同步的画面")
	}
}

func TestArkPrepareConn(t *testing.T) {
	for _, tc := range []struct {
		name    string
		reply   string
		wantErr bool
	}{
		{"ready", "ready\n", false},
		{"rejected", "error\n", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			server, client := net.Pipe()
			defer server.Close()
			defer client.Close()
			lines := make(chan string, 1)
			go func() {
				line, err := bufio.NewReader(server).ReadString('\n')
				if err != nil {
					return
				}
				lines <- line
				_, _ = io.WriteString(server, tc.reply)
			}()
			err := arkPrepareConn(client, "5557", 2*time.Second)
			if (err != nil) != tc.wantErr {
				t.Fatalf("arkPrepareConn error = %v, wantErr %v", err, tc.wantErr)
			}
			if line := <-lines; line != "prepare 5557\n" {
				t.Fatalf("prepare request = %q", line)
			}
		})
	}
}

func TestArkPrepareConnTimeout(t *testing.T) {
	server, client := net.Pipe()
	defer server.Close()
	defer client.Close()
	go func() { _, _ = io.Copy(io.Discard, server) }()
	start := time.Now()
	if err := arkPrepareConn(client, "5557", 50*time.Millisecond); err == nil {
		t.Fatal("prepare without reply must fail")
	}
	if elapsed := time.Since(start); elapsed > 2*time.Second {
		t.Fatalf("prepare timeout took %v", elapsed)
	}
}

func arkTestOptions() map[string]string {
	return map[string]string{
		"video_codec":           "h264",
		"max_size":              "1920",
		"scid":                  "00000000",
		"video_bit_rate":        "4000000",
		"video":                 "true",
		"audio":                 "true",
		"control":               "true",
		"new_display":           "1920x1080",
		"vd_destroy_content":    "true",
		"vd_system_decorations": "true",
	}
}

func TestArkPrepareServerOptions(t *testing.T) {
	session := &arkSession{port: "5557"}
	options := arkTestOptions()
	display, err := session.prepareServerOptions(options)
	if err != nil {
		t.Fatal(err)
	}
	if display != "1920x1080" {
		t.Fatalf("display = %q", display)
	}
	if options["video"] != "false" || options["send_device_meta"] != "false" || options["display_id"] != "0" {
		t.Fatalf("server options = %v", options)
	}
	for _, key := range []string{"new_display", "vd_destroy_content", "vd_system_decorations"} {
		if _, ok := options[key]; ok {
			t.Errorf("server option %q must be removed", key)
		}
	}
	options = arkTestOptions()
	delete(options, "new_display")
	if display, err := session.prepareServerOptions(options); err != nil || display != "" {
		t.Fatalf("display without new_display = %q, error = %v", display, err)
	}
}

func TestArkPrepareServerOptionsRejectsInvalidValues(t *testing.T) {
	session := &arkSession{port: "5557"}
	for _, tc := range []struct {
		key   string
		value string
	}{
		{"video_codec", "h265"},
		{"control", "invalid"},
		{"new_display", "1920"},
		{"scid", "xyz"},
		{"video_bit_rate", "1000"},
		{"video_bit_rate", "abc"},
		{"max_size", "100"},
	} {
		options := arkTestOptions()
		options[tc.key] = tc.value
		if _, err := session.prepareServerOptions(options); err == nil {
			t.Errorf("%s=%q should be rejected", tc.key, tc.value)
		}
	}
}

func arkGeometryPacket(w, h, lw, lh uint32) ([]byte, []byte) {
	var header [12]byte
	header[0] = 0x80
	binary.BigEndian.PutUint32(header[4:8], w)
	binary.BigEndian.PutUint32(header[8:12], h)
	var extra [8]byte
	binary.BigEndian.PutUint32(extra[0:4], lw)
	binary.BigEndian.PutUint32(extra[4:8], lh)
	return header[:], extra[:]
}

func TestArkParseGeometry(t *testing.T) {
	header, extra := arkGeometryPacket(1920, 1080, 2560, 1440)
	geometry, err := arkParseGeometry(header, extra)
	if err != nil {
		t.Fatal(err)
	}
	if geometry.width != 1920 || geometry.height != 1080 || geometry.touchWidth != 2560 || geometry.touchHeight != 1440 {
		t.Fatalf("geometry = %+v", geometry)
	}
	for _, dims := range [][4]uint32{
		{0, 1080, 2560, 1440},
		{1920, 0, 2560, 1440},
		{1920, 1080, 1000, 1440},
		{1920, 1080, 2560, 1000},
		{1920, 1080, 5000, 1440},
		{1920, 1080, 2560, 1600},
	} {
		header, extra := arkGeometryPacket(dims[0], dims[1], dims[2], dims[3])
		if _, err := arkParseGeometry(header, extra); err == nil {
			t.Errorf("geometry %v should be rejected", dims)
		}
	}
}

func TestArkKeyframeStripsSEIAndPrefersIDR(t *testing.T) {
	sei := []byte{0, 0, 0, 1, 0x06, 0x05, 0xff}
	idr := []byte{0, 0, 1, 0x65, 0x88, 0x84}
	raw := append(append([]byte{}, sei...), idr...)
	got, err := arkKeyframe(raw)
	if err != nil {
		t.Fatal(err)
	}
	want := append([]byte{0}, idr...)
	if !bytes.Equal(got, want) {
		t.Fatalf("keyframe = %x, want %x", got, want)
	}
	fourByte := []byte{0, 0, 0, 1, 0x65, 0x11}
	got, err = arkKeyframe(fourByte)
	if err != nil || !bytes.Equal(got, fourByte) {
		t.Fatalf("four-byte keyframe = %x, error = %v", got, err)
	}
	if _, err := arkKeyframe([]byte{0, 0, 0, 1, 0x41, 0}); err == nil {
		t.Fatal("keyframe without IDR must fail")
	}
}

func TestArkMapTouch(t *testing.T) {
	geometry := &arkGeometry{width: 1920, height: 1080, touchWidth: 2560, touchHeight: 1440}
	x, y, width, height, ok := arkMapTouch(geometry, 960, 540, 1920, 1080)
	if !ok || x != 1280 || y != 720 || width != 2560 || height != 1440 {
		t.Fatalf("mapped = (%d,%d) %dx%d, ok=%v", x, y, width, height, ok)
	}
	x, y, _, _, ok = arkMapTouch(geometry, 5000, 5000, 1920, 1080)
	if !ok || x != 2559 || y != 1439 {
		t.Fatalf("clamped = (%d,%d), ok=%v", x, y, ok)
	}
	if _, _, _, _, ok := arkMapTouch(geometry, 960, 540, 1280, 720); ok {
		t.Fatal("mismatched video size must not map")
	}
	if _, _, _, _, ok := arkMapTouch(nil, 960, 540, 1920, 1080); ok {
		t.Fatal("missing geometry must not map")
	}
}

func TestConvertVideoFrameArkGeometry(t *testing.T) {
	reader, writer := net.Pipe()
	d := &ScrcpyDriver{
		videoConn: reader,
		VideoChan: make(chan sdriver.AVBox, 2),
		MsgChan:   make(chan sdriver.Event, 4),
		ark:       &arkSession{port: "5557"},
		arkGeo:    &arkGeometryState{},
		mediaMeta: sdriver.MediaMeta{VideoCodec: consts.CODEC_TYPE_H264},
	}
	if err := d.UpdateBitrate(4); err != nil {
		t.Fatal(err)
	}
	finished := make(chan struct{})
	go func() {
		d.convertVideoFrame()
		close(finished)
	}()
	header, extra := arkGeometryPacket(1920, 1080, 2560, 1440)
	if _, err := writer.Write(append(append([]byte{}, header...), extra...)); err != nil {
		t.Fatal(err)
	}
	select {
	case event := <-d.MsgChan:
		update, ok := event.(sdriver.UpdateVideoMetaEvent)
		if !ok || update.Width != 1920 || update.Height != 1080 {
			t.Fatalf("video meta event = %#v", event)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for geometry update")
	}
	geometry := d.arkGeo.Load()
	if geometry == nil || geometry.touchWidth != 2560 || geometry.touchHeight != 1440 {
		t.Fatalf("geometry = %+v", geometry)
	}
	_ = writer.Close()
	_ = reader.Close()
	<-finished
}

func TestConvertVideoFrameRejectsOversizedFrame(t *testing.T) {
	reader, writer := net.Pipe()
	d := &ScrcpyDriver{
		videoConn: reader,
		VideoChan: make(chan sdriver.AVBox, 2),
		mediaMeta: sdriver.MediaMeta{VideoCodec: consts.CODEC_TYPE_H264},
	}
	if err := d.UpdateBitrate(4); err != nil {
		t.Fatal(err)
	}
	finished := make(chan struct{})
	go func() {
		d.convertVideoFrame()
		close(finished)
	}()
	var header [12]byte
	binary.BigEndian.PutUint32(header[8:12], maxVideoFrameSize+1)
	if _, err := writer.Write(header[:]); err != nil {
		t.Fatal(err)
	}
	select {
	case <-finished:
	case <-time.After(3 * time.Second):
		t.Fatal("oversized frame was not rejected")
	}
	_ = writer.Close()
	_ = reader.Close()
}

func TestConvertVideoFrameArkKeyframe(t *testing.T) {
	reader, writer := net.Pipe()
	d := &ScrcpyDriver{
		videoConn: reader,
		VideoChan: make(chan sdriver.AVBox, 2),
		ark:       &arkSession{port: "5557"},
		arkGeo:    &arkGeometryState{},
		mediaMeta: sdriver.MediaMeta{VideoCodec: consts.CODEC_TYPE_H264},
	}
	if err := d.UpdateBitrate(4); err != nil {
		t.Fatal(err)
	}
	finished := make(chan struct{})
	go func() {
		d.convertVideoFrame()
		close(finished)
	}()
	sei := []byte{0, 0, 0, 1, 0x06, 0x05, 0xff}
	idr := []byte{0, 0, 1, 0x65, 0x88, 0x84, 0x21}
	payload := append(append([]byte{}, sei...), idr...)
	var header [12]byte
	header[0] = 0x20
	binary.BigEndian.PutUint32(header[8:12], uint32(len(payload)))
	if _, err := writer.Write(append(header[:], payload...)); err != nil {
		t.Fatal(err)
	}
	select {
	case box := <-d.VideoChan:
		if !box.IsKeyFrame {
			t.Fatal("keyframe flag lost")
		}
		wantIDR := append([]byte{0, 0, 0, 1, 0x65}, idr[4:]...)
		if !bytes.Contains(box.Data, wantIDR) {
			t.Fatalf("IDR was not forwarded with a four-byte start code: %x", box.Data)
		}
		if bytes.Contains(box.Data, sei) {
			t.Fatalf("SEI before IDR was not stripped: %x", box.Data)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for keyframe")
	}
	_ = writer.Close()
	_ = reader.Close()
	<-finished
}

func TestArkJoinReplaysCompleteIDR(t *testing.T) {
	d := &ScrcpyDriver{ark: &arkSession{}, VideoChan: make(chan sdriver.AVBox, 1)}
	d.RequestIDR(false)
	if len(d.VideoChan) != 0 {
		t.Fatal("没有关键帧时不应发送空画面")
	}
	d.LastSPS, d.LastPPS, d.LastIDR = []byte{0x67}, []byte{0x68}, []byte{0x65}
	d.RequestIDR(false)
	select {
	case frame := <-d.VideoChan:
		if !frame.IsKeyFrame || !bytes.Equal(frame.Data, []byte{0, 0, 0, 1, 0x67, 0, 0, 0, 1, 0x68, 0, 0, 0, 1, 0x65}) {
			t.Fatal("加入时未收到完整参数集和关键帧")
		}
	default:
		t.Fatal("未向新观看者补发关键帧")
	}
}

func TestSendTouchEventMapsArkGeometry(t *testing.T) {
	client, server := net.Pipe()
	defer client.Close()
	defer server.Close()
	d := &ScrcpyDriver{
		controlConn: client,
		ark:         &arkSession{port: "5557"},
		arkGeo:      &arkGeometryState{},
		mediaMeta:   sdriver.MediaMeta{Width: 1920, Height: 1080},
	}
	d.arkGeo.Store(&arkGeometry{width: 1920, height: 1080, touchWidth: 2560, touchHeight: 1440})
	done := make(chan error, 1)
	go func() {
		done <- d.SendTouchEvent(sdriver.TouchEvent{PosX: 32768, PosY: 32768, Pressure: 65535})
	}()
	buf := make([]byte, 32)
	if _, err := io.ReadFull(server, buf); err != nil {
		t.Fatal(err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if got := binary.BigEndian.Uint32(buf[10:14]); got != 1280 {
		t.Errorf("touch x = %d, want 1280", got)
	}
	if got := binary.BigEndian.Uint32(buf[14:18]); got != 720 {
		t.Errorf("touch y = %d, want 720", got)
	}
	if got := binary.BigEndian.Uint16(buf[18:20]); got != 2560 {
		t.Errorf("touch width = %d, want 2560", got)
	}
	if got := binary.BigEndian.Uint16(buf[20:22]); got != 1440 {
		t.Errorf("touch height = %d, want 1440", got)
	}
}

func TestSendScrollEventMapsArkGeometry(t *testing.T) {
	client, server := net.Pipe()
	defer client.Close()
	defer server.Close()
	d := &ScrcpyDriver{
		controlConn: client,
		ark:         &arkSession{port: "5557"},
		arkGeo:      &arkGeometryState{},
		mediaMeta:   sdriver.MediaMeta{Width: 1920, Height: 1080},
	}
	d.arkGeo.Store(&arkGeometry{width: 1920, height: 1080, touchWidth: 2560, touchHeight: 1440})
	go d.SendScrollEvent(sdriver.ScrollEvent{PosX: 32768, PosY: 32768})
	buf := make([]byte, 21)
	if _, err := io.ReadFull(server, buf); err != nil {
		t.Fatal(err)
	}
	if got := binary.BigEndian.Uint32(buf[1:5]); got != 1280 {
		t.Errorf("scroll x = %d, want 1280", got)
	}
	if got := binary.BigEndian.Uint32(buf[5:9]); got != 720 {
		t.Errorf("scroll y = %d, want 720", got)
	}
	if got := binary.BigEndian.Uint16(buf[9:11]); got != 2560 {
		t.Errorf("scroll width = %d, want 2560", got)
	}
	if got := binary.BigEndian.Uint16(buf[11:13]); got != 1440 {
		t.Errorf("scroll height = %d, want 1440", got)
	}
}
