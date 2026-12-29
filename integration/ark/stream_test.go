package ark_test

import (
	"bytes"
	"os"
	"testing"
	"time"

	"scrmux/consts"
	"scrmux/sdriver/scrcpy"
)

// 只由板端管理员显式运行。建立一次真实串流，不发送按键、不操作游戏。
func TestBoardStream(t *testing.T) {
	if os.Getenv("ARK_TEST_STREAM") != "1" {
		t.Skip("未启用板端实测")
	}
	device := os.Getenv("ARK_STRETCH_DEVICE")
	if os.Geteuid() == 0 || os.Getenv("ARK_VIDEO") == "" || device == "" {
		t.Fatal("请以面板用户运行并载入设备与硬编配置")
	}
	config := map[string]string{"device_id": device, "video_quality": "1440p", "video_bit_rate": "12M"}
	if size := os.Getenv("ARK_TEST_SIZE"); size != "" {
		config["new_display"], config["new_display_resolution"] = "true", size
	}
	d, err := scrcpy.New(config)
	if err != nil {
		t.Fatal(err)
	}
	if err := d.Start(); err != nil {
		t.Fatal(err)
	}
	defer d.Stop()
	caps := d.Capabilities()
	if !caps.CanInput() || !caps.CanUHID() || !caps.CanAudio() || d.MediaMeta().AudioCodec != consts.CODEC_TYPE_OPUS {
		t.Fatalf("音频或控制通道未就绪：%+v", caps)
	}
	video, audio, events, _ := d.GetReceivers()
	deadline := time.After(20 * time.Second)
	var frames, packets, idr int
	for frames < 3 || packets < 5 || idr == 0 {
		select {
		case v, ok := <-video:
			if !ok {
				t.Fatal("视频意外断开")
			}
			if v.IsKeyFrame && bytes.Contains(v.Data, []byte{0, 0, 0, 1, 0x65}) {
				idr++
			}
			if len(v.Data) > 0 {
				frames++
			}
		case a, ok := <-audio:
			if !ok {
				t.Fatal("音频意外断开")
			}
			if len(a.Data) > 0 {
				packets++
			}
		case _, ok := <-events:
			if !ok {
				t.Fatal("控制通道意外断开")
			}
		case <-deadline:
			t.Fatalf("等待音视频超时，视频 %d 帧，关键帧 %d，音频 %d 包", frames, idr, packets)
		}
	}
	meta := d.MediaMeta()
	if meta.VideoCodec != consts.CODEC_TYPE_H264 || meta.Width == 0 || meta.Height == 0 {
		t.Fatalf("视频元数据无效：%+v", meta)
	}
	t.Logf("%d×%d，视频 %d 帧，关键帧 %d，Opus %d 包，控制与 UHID 通道就绪", meta.Width, meta.Height, frames, idr, packets)
}
