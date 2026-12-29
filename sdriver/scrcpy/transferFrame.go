package scrcpy

import (
	"bytes"
	"encoding/binary"
	"fmt"
	"io"
	"log"

	"scrmux/consts"
	"scrmux/sdriver"

	"github.com/pion/rtp/codecs/av1/obu"
)

const maxVideoFrameSize = 64 * 1024 * 1024

func (da *ScrcpyDriver) convertVideoFrame() {
	defer func() {
		// 板端视频断开时结束整个会话，避免 scrcpy server 与音频残留。
		if da.ark != nil && da.cancel != nil && (da.ctx == nil || da.ctx.Err() == nil) {
			da.cancel()
		}
	}()
	var headerBuf [12]byte
	header := ScrcpyFrameHeader{}
	var nalTypeF func(byte) byte
	var nalType byte
	var av1Config []byte
	var av1ConfigPending bool

	for {
		// read frame header
		if _, err := io.ReadFull(da.videoConn, headerBuf[:]); err != nil {
			log.Println("Failed to read scrcpy frame header:", err)
			return
		}

		// check if it's a session packet (MSB == 1)
		if (headerBuf[0] & 0x80) != 0 {
			if da.ark != nil && binary.BigEndian.Uint32(headerBuf[:4]) == 0xffffffff {
				if n := binary.BigEndian.Uint32(headerBuf[8:]); n > 0 && n <= 1024 {
					message := make([]byte, n)
					if _, err := io.ReadFull(da.videoConn, message); err == nil {
						reason := string(message)
						da.ark.failure.Store(&reason)
					}
				}
				return
			}
			av1Config = nil
			av1ConfigPending = false
			width := binary.BigEndian.Uint32(headerBuf[4:8])
			height := binary.BigEndian.Uint32(headerBuf[8:12])
			if da.ark != nil {
				// 板端 MPP 在会话尺寸后附带 8 字节触控区域尺寸。
				var extra [8]byte
				if _, err := io.ReadFull(da.videoConn, extra[:]); err != nil {
					log.Println("读取硬编触控尺寸失败，请重新连接：", err)
					return
				}
				geometry, err := arkParseGeometry(headerBuf[:], extra[:])
				if err != nil {
					log.Printf("硬编画面尺寸无效：%v", err)
					return
				}
				da.cacheMutex.Lock()
				da.LastSPS, da.LastPPS, da.LastIDR = nil, nil, nil
				da.cacheMutex.Unlock()
				if geometry.matches(da.ark.requested.Load()) {
					da.arkGeo.Store(geometry)
				} else {
					da.arkGeo.Store(nil)
				}
				width = geometry.width
				height = geometry.height
				log.Printf("MPP 主屏幕 %d×%d，触控 %d×%d", geometry.width, geometry.height, geometry.touchWidth, geometry.touchHeight)
			}
			da.updateSize(width, height)
			continue
		}

		if err := readScrcpyFrameHeader(headerBuf[:], &header); err != nil {
			log.Println("Failed to read scrcpy frame header:", err)
			return
		}
		// log.Println("header:", string(headerBuf[:]))

		da.cacheMutex.Lock()
		da.LastPTS = header.PTS
		da.cacheMutex.Unlock()
		// showFrameHeaderInfo(frame.Header)
		frameSize := int(header.Size)
		if frameSize <= 0 || frameSize > maxVideoFrameSize {
			log.Printf("视频帧长度无效：%d，请检查编码器后重试", frameSize)
			return
		}

		videoBuffer := da.videoBuffer.Load()
		var payloadBuf []byte
		if frameSize > videoBuffer.size {
			payloadBuf = make([]byte, frameSize)
		} else {
			payloadBuf = videoBuffer.buffer.Get(frameSize)
		}

		if _, err := io.ReadFull(da.videoConn, payloadBuf); err != nil {
			log.Println("Failed to read video frame payload:", err)
			return
		}
		if da.ark != nil && header.IsKeyFrame {
			// MPP 关键帧在首个 IDR 前带 SEI 与三字节起始码，驱动上层需要
			// 从四字节起始码的 IDR 开始，以便缓存与回放关键帧。
			keyframe, err := arkKeyframe(payloadBuf)
			if err != nil {
				log.Printf("[scrcpy] %v", err)
				return
			}
			payloadBuf = keyframe
		}

		if da.mediaMeta.VideoCodec == consts.CODEC_TYPE_AV1 {
			if header.IsConfig {
				info, err := inspectAV1OBUs(payloadBuf)
				if err != nil {
					log.Printf("[scrcpy] invalid AV1 config: %v", err)
					av1Config = nil
					av1ConfigPending = false
					continue
				}
				if info.sequenceEnd == info.sequenceStart {
					log.Print("[scrcpy] AV1 config has no sequence header")
					av1Config = nil
					av1ConfigPending = false
					continue
				}
				av1Config = makeAV1Config(payloadBuf, info)
				av1ConfigPending = true
				continue
			}
			if header.IsKeyFrame || av1ConfigPending {
				info, err := inspectAV1OBUs(payloadBuf)
				if err != nil {
					log.Printf("[scrcpy] invalid AV1 frame: %v", err)
					continue
				}
				if info.sequenceEnd > info.sequenceStart {
					sequence := payloadBuf[info.sequenceStart:info.sequenceEnd]
					sequenceInfo, err := inspectAV1OBUs(sequence)
					if err != nil {
						log.Printf("[scrcpy] invalid AV1 sequence header: %v", err)
						continue
					}
					newSequence := makeAV1Config(sequence, sequenceInfo)
					if len(av1Config) == 0 {
						av1Config = newSequence
					} else {
						cachedInfo, err := inspectAV1OBUs(av1Config)
						if err != nil {
							log.Printf("[scrcpy] invalid cached AV1 config: %v", err)
							av1Config = newSequence
						} else if cachedInfo.sequenceEnd == cachedInfo.sequenceStart ||
							!bytes.Equal(av1Config[cachedInfo.sequenceStart:cachedInfo.sequenceEnd], newSequence) {
							av1Config = newSequence
						}
					}
				}
				if info.sequenceEnd == info.sequenceStart && len(av1Config) != 0 {
					merged := make([]byte, 0, len(av1Config)+len(payloadBuf))
					merged = append(merged, payloadBuf[:info.delimiterEnd]...)
					merged = append(merged, av1Config...)
					payloadBuf = append(merged, payloadBuf[info.delimiterEnd:]...)
				} else if header.IsKeyFrame && info.sequenceEnd == info.sequenceStart {
					log.Print("[scrcpy] AV1 keyframe has no sequence header or cached config")
					da.RequestIDR(false)
					continue
				}
				av1ConfigPending = false
			}
			if len(payloadBuf) == 0 {
				log.Print("[scrcpy] empty AV1 frame")
				continue
			}
			select {
			case da.VideoChan <- sdriver.AVBox{Data: payloadBuf, PTS: header.PTS, Type: 0, IsKeyFrame: header.IsKeyFrame}:
			default:
			}
			continue
		}

		switch da.mediaMeta.VideoCodec {
		case consts.CODEC_TYPE_H265:
			nalTypeF = func(payloadBuf byte) byte { return (payloadBuf >> 1) & 0x3F }
		case consts.CODEC_TYPE_H264:
			nalTypeF = func(payloadBuf byte) byte { return payloadBuf & 0x1F }
		default:
			log.Println("Unknown codec type for NALU parsing:", da.mediaMeta.VideoCodec)
			continue
		}
		if len(payloadBuf) < 5 {
			log.Printf("[scrcpy] short %s video frame: %d bytes", da.mediaMeta.VideoCodec, len(payloadBuf))
			continue
		}
		nalType = nalTypeF(payloadBuf[4]) // 注意：payloadBuf 前 4 字节是起始码
		// log.Printf("ScrcpyDriver: isKeyFrame=%v, nal Type=%v, Size=%d bytes\n", header.IsKeyFrame, nalType, len(payloadBuf))
		// parts := bytes.Split(payloadBuf, []byte{0x00, 0x00, 0x00, 0x01})
		// for _, part := range parts {
		// 	if len(part) == 0 {
		// 		continue
		// 	}
		// 	log.Printf("NALU Part: nalType=%v, Size=%d bytes\n", nalTypeF(part[0]), len(part))
		// }
		if header.IsKeyFrame {
			switch nalType {
			case 5, 19, 20, 21: // H.264 IDR / H.265 IDR_W_RADL
				da.cacheMutex.Lock()
				da.LastIDR = createCopy(payloadBuf[4:], "last IDR") // 去掉起始码
				da.cacheMutex.Unlock()
				da.sendWithCachedConfigFrame(da.LastPTS, payloadBuf)
				// log.Printf("Cached new IDR frame, size=%d bytes\n", len(da.LastIDR))
				continue
			case 6, 39, 40: // H.264 SEI / H.265 Prefix/Suffix SEI
				payloadBuf = PruneSEI(payloadBuf, da.mediaMeta.VideoCodec)
				da.sendWithCachedConfigFrame(da.LastPTS, payloadBuf)
				continue
			case 7, 32: // H.264 SPS / H.265 VPS
				go da.updateCache(payloadBuf, da.mediaMeta.VideoCodec)
				select {
				case da.VideoChan <- sdriver.AVBox{
					Data:       payloadBuf,
					PTS:        da.LastPTS,
					Type:       0, // 0 for video
					NoDuration: true,
				}:
					continue
				default:
					// log.Println("Video channel is full, dropping frame")
					continue
				}
			default:
				continue
			}
		}
		switch nalType {
		case 7, 32: // H.264 SPS / H.265 VPS
			// 参数集必须在下一张 IDR 之前可用，尤其是硬编的静止画面。
			da.updateCache(payloadBuf, da.mediaMeta.VideoCodec)
			continue
		}
		select {
		case da.VideoChan <- sdriver.AVBox{
			Data:       payloadBuf,
			PTS:        header.PTS,
			Type:       0,
			NoDuration: false,
		}:
			continue
		default:
			// log.Println("Video channel is full, dropping frame")
			continue

		}
	}
}

type av1OBUInfo struct {
	delimiterEnd   int
	sequenceStart  int
	sequenceEnd    int
	unsizedStart   int
	unsizedPayload int
}

func inspectAV1OBUs(data []byte) (av1OBUInfo, error) {
	// log.Printf("AV1 OBU First 8 Bytes: %v", data[:8])
	info := av1OBUInfo{unsizedStart: -1}
	if len(data) == 0 {
		return info, fmt.Errorf("empty OBU stream")
	}
	for offset := 0; offset < len(data); {
		start := offset
		header, err := obu.ParseOBUHeader(data[offset:])
		if err != nil {
			return info, err
		}
		offset += header.Size()
		if header.HasSizeField {
			size, n, err := obu.ReadLeb128(data[offset:])
			if err != nil {
				return info, err
			}
			offset += int(n)
			if size > uint(len(data)-offset) {
				return info, fmt.Errorf("OBU payload exceeds packet")
			}
			offset += int(size)
		} else {
			info.unsizedStart = start
			info.unsizedPayload = offset
			offset = len(data)
		}
		if start == 0 && header.Type == obu.OBUTemporalDelimiter {
			info.delimiterEnd = offset
		}
		if header.Type == obu.OBUSequenceHeader {
			info.sequenceStart, info.sequenceEnd = start, offset
		}
	}
	return info, nil
}

func makeAV1Config(data []byte, info av1OBUInfo) []byte {
	if info.unsizedStart < 0 {
		return append([]byte(nil), data[info.delimiterEnd:]...)
	}
	// A size-less OBU must be delimited before it can be followed by a frame.
	config := append([]byte(nil), data[info.delimiterEnd:info.unsizedPayload]...)
	config[info.unsizedStart-info.delimiterEnd] |= 0x02
	config = append(config, obu.WriteToLeb128(uint(len(data)-info.unsizedPayload))...)
	return append(config, data[info.unsizedPayload:]...)
}

func (da *ScrcpyDriver) convertAudioFrame() {
	var headerBuf [12]byte
	header := ScrcpyFrameHeader{}
	for {
		// read frame header
		if _, err := io.ReadFull(da.audioConn, headerBuf[:]); err != nil {
			log.Println("Failed to read scrcpy audio frame header:", err)
			return
		}
		if err := readScrcpyFrameHeader(headerBuf[:], &header); err != nil {
			log.Println("Failed to read scrcpy audio frame header:", err)
			return
		}
		frameSize := int(header.Size)
		payloadBuf := da.audioBuffer.Get(frameSize)

		// read frame payload
		if _, err := io.ReadFull(da.audioConn, payloadBuf); err != nil {
			log.Println("Failed to read scrcpy audio frame payload:", err)
			return
		}
		if header.IsConfig {
			log.Printf("[scrcpy] skipping audio config frame, size=%d", frameSize)
			continue
		}
		select {
		case da.AudioChan <- sdriver.AVBox{
			Data:       payloadBuf,
			PTS:        header.PTS,
			Type:       1, // 1 for audio
			NoDuration: false,
		}:
			continue
		default:
			// log.Println("Audio channel is full, dropping frame")
			continue
		}

	}
}

func (da *ScrcpyDriver) transferControlMsg() {
	header := make([]byte, 5) // Type (1) + Length (4)
	for {
		_, err := io.ReadFull(da.controlConn, header)
		if err != nil {
			log.Println("Control connection read error:", err)
			return
		}

		msgType := header[0]
		length := binary.BigEndian.Uint32(header[1:])

		switch msgType {
		case DEVICE_MSG_TYPE_CLIPBOARD:
			content := make([]byte, length)
			_, err := io.ReadFull(da.controlConn, content)
			if err != nil {
				log.Println("Control connection read content error:", err)
				return
			}
			da.MsgChan <- sdriver.ReceiveClipboardEvent{
				Content: content,
			}
		default:
			// Skip unknown message
			if length > 0 {
				io.CopyN(io.Discard, da.controlConn, int64(length))
			}
		}
	}
}
