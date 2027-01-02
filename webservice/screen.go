package webservice

import (
	"bytes"
	"encoding/json"
	"io/fs"
	"log"
	"net/http"
	"regexp"
	"scrmux/consts"
	"scrmux/nexus"
	"scrmux/sdriver/scrcpy"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/gorilla/websocket"
)

// 显示参数只用于已登录的主屏页面，不能作为服务端选择设备的依据。
func (wm *WebMaster) serveScreen(c *gin.Context) {
	device := c.Query("device_id")
	if !scrcpy.ArkDevice(device) {
		c.FileFromFS("screen.html", http.FS(wm.staticFS))
		return
	}
	page, err := fs.ReadFile(wm.staticFS, "screen.html")
	if err != nil {
		log.Printf("读取投屏页面失败：%v，请检查构建产物后重试", err)
		c.Status(http.StatusInternalServerError)
		return
	}
	data, _ := json.Marshal(gin.H{"device_id": device})
	script := "<script>window.__SCRMUX_STRETCH__=" + string(data) + ";</script></head>"
	c.Header("Cache-Control", "private, no-store")
	c.Data(http.StatusOK, "text/html; charset=utf-8", bytes.Replace(page, []byte("</head>"), []byte(script), 1))
}

var upgrader = websocket.Upgrader{
	// CheckOrigin: func(r *http.Request) bool {
	// 	return true
	// },
}

func (wm *WebMaster) handleScreenWS(c *gin.Context) {
	conn, err := upgrader.Upgrade(c.Writer, c.Request, nil)
	if err != nil {
		log.Println("Failed to upgrade to websocket:", err)
		return
	}
	defer conn.Close()
	// log.Println("Request params:", c.Params)
	userID, exists := c.Get("userid")
	if !exists {
		conn.WriteJSON(map[string]any{"status": "error", "message": "Unauthorized"})
		return
	}
	role := c.GetString("role")
	session_uuid := c.Query("transport_for")
	if session_uuid != "" {
		log.Println("Establishing transport connection for session UUID:", session_uuid)
		if vs, exists := wm.Nexus.GetViewSession(session_uuid); exists {
			log.Println("Found existing view session for transport:", vs.SessionID)
			if vs.UserID != userID.(string) {
				conn.WriteJSON(map[string]any{"status": "error", "message": "User ID mismatch"})
				log.Println("User ID mismatch for transport connection")
				return
			}
			vs.WSConnTransport = conn
			vs.WSConnTransport.SetCloseHandler(func(code int, text string) error {
				vs.ShouldClose = true
				log.Println("WebSocket transport connection closed for session:", vs.SessionID)
				wm.Nexus.CloseViewSession(vs.SessionID)
				return nil
			})
			vs.ShouldStart = true
			log.Println("WebSocket transport connection completed for session:", vs.SessionID)
			conn.WriteJSON(map[string]any{"status": "complete", "message": "WebSocket transport connection established"})
			for {
				if vs.ShouldClose {
					return
				}
				time.Sleep(1 * time.Second)
			}
		} else {
			conn.WriteJSON(map[string]any{"status": "error", "message": "View session not found"})
			log.Println("No existing view session found for transport:", session_uuid)
			return
		}
	}
	conn.SetReadLimit(256 << 10)
	if err := conn.SetReadDeadline(time.Now().Add(15 * time.Second)); err != nil {
		return
	}
	connectionConfig := nexus.ConnectionConfig{WSConn: conn}
	err = conn.ReadJSON(&connectionConfig)
	if err != nil {
		log.Println("Failed to read connection options:", err)
		conn.WriteJSON(map[string]any{"status": "error", "message": err.Error()})
		return
	}
	log.Println("Received connection config: ", connectionConfig.Protocol, connectionConfig.RemoteUUID, connectionConfig.VideoCodec, connectionConfig.AudioCodec)
	remoteUUID := connectionConfig.RemoteUUID
	if remoteUUID == "" {
		conn.WriteJSON(map[string]any{"status": "error", "message": "Remote UUID is required"})
		return
	}
	if allowed, err := deviceAccess(c.Request.Context(), role, userID.(string), remoteUUID); err != nil || !allowed {
		conn.WriteJSON(gin.H{"status": "error", "message": "无法访问设备，请核对设备分配后重试"})
		return
	}

	var defaultPermission nexus.Permission = 0b110

	viewSession, err := wm.Nexus.NewViewSession(userID.(string), defaultPermission, connectionConfig.VideoCodec, connectionConfig.DontTrustRemoteTimestamp)
	if err != nil {
		log.Println("Failed to create view session:", err)
		conn.WriteJSON(map[string]any{"status": "error", "message": err.Error()})
		return
	}
	bound := false
	defer func() {
		if !bound {
			wm.Nexus.CloseViewSession(viewSession.SessionID)
		}
	}()

	err = viewSession.ConnectToNexus(wm.Nexus, connectionConfig, conn)
	if err != nil {
		log.Println("Failed to connect view session to Nexus:", err)
		conn.WriteJSON(map[string]any{"status": "error", "message": err.Error()})
		return
	}

	conn.WriteJSON(map[string]any{"status": "incomplete", "session_id": viewSession.SessionID})

	if connectionConfig.Protocol == consts.PROTOCOL_TYPE_WEBRTC {
		finalSDP := viewSession.FinalSDP2Nexus
		if finalSDP == "" {
			log.Println("Failed to create view session: Final SDP is empty")
			conn.WriteJSON(map[string]any{"status": "error", "message": "Failed to create view session: Final SDP is empty"})
			return
		}
		conn.WriteJSON(map[string]any{"status": "incomplete", "sdp": finalSDP, "session_id": viewSession.SessionID})
	}

	remoteConfig := nexus.RemoteConfig{}
	err = conn.ReadJSON(&remoteConfig)
	if err != nil {
		log.Println("Failed to read remote config:", err)
		conn.WriteJSON(map[string]any{"status": "error", "message": err.Error()})
		return
	}
	if err := conn.SetReadDeadline(time.Time{}); err != nil {
		return
	}
	conn.SetReadLimit(0)
	if role == "viewer" {
		remoteConfig = viewerStreamConfig(remoteConfig)
		if allowed, err := deviceAccess(c.Request.Context(), role, userID.(string), remoteUUID); err != nil || !allowed {
			conn.WriteJSON(gin.H{"status": "error", "message": "设备授权已撤销，请刷新列表"})
			return
		}
	}
	// Connect to the remote device using the provided remote UUID
	isFirst, err := wm.Nexus.ConnectToRemote(remoteUUID, remoteConfig)
	if err != nil {
		log.Println("Failed to connect to remote device:", err)
		conn.WriteJSON(map[string]any{"status": "error", "message": err.Error()})
		return
	}
	if isFirst && role == "admin" {
		viewSession.UpdatePermission(defaultPermission | nexus.PERMISSION_ADVANCED)
	}
	capabilities := wm.Nexus.GetRemoteCapabilities(remoteUUID)
	media_meta := wm.Nexus.GetRemoteMediaMeta(remoteUUID)
	log.Printf("Remote Capabilities: %+v", capabilities)
	log.Printf("Remote Media Meta: %+v", media_meta)
	conn.WriteJSON(map[string]any{"status": "incomplete", "capabilities": capabilities, "permission": viewSession.Permission, "media_meta": media_meta})
	err = wm.Nexus.BindViewSessionToRemote(viewSession.SessionID, remoteUUID)
	if err != nil {
		log.Println("Failed to bind view session to remote:", err)
		conn.WriteJSON(map[string]any{"status": "error", "message": err.Error()})
		return
	}
	if role == "viewer" {
		if allowed, err := deviceAccess(c.Request.Context(), role, userID.(string), remoteUUID); err != nil || !allowed {
			return
		}
	}
	bound = true
	if connectionConfig.Protocol == consts.PROTOCOL_TYPE_WEBRTC {
		viewSession.WriteSignal("complete", "WebRTC 连接已建立")
	}
	viewSession.PushingAVM() // 启动独立协程处理视频/音频缓存队列，避免阻塞 pumpRemote
}

var (
	streamDimension = regexp.MustCompile(`^[1-9][0-9]{1,3}x[1-9][0-9]{1,3}$`)
	streamNumber    = regexp.MustCompile(`^[0-9]{1,3}$`)
	streamBitrate   = regexp.MustCompile(`^[0-9]{1,6}(\.[0-9]{1,2})?[kKmM]?$`)
)

// 普通用户只能调整媒体参数；设备地址、凭据和宿主硬件路径由服务端决定。
func viewerStreamConfig(config nexus.RemoteConfig) nexus.RemoteConfig {
	filtered := make(nexus.RemoteConfig)
	for key, value := range config {
		ok := false
		switch key {
		case "audio", "video", "control", "intra_refresh", "new_display", "sops", "host_audio":
			ok = value == "true" || value == "false"
		case "video_codec":
			ok = value == "h264" || value == "h265" || value == "av1"
		case "audio_codec":
			ok = value == "opus"
		case "video_quality":
			ok = value == "720p" || value == "1080p" || value == "1440p" || value == "2160p"
		case "frame_rate", "max_fps":
			ok = streamNumber.MatchString(value)
		case "resolution", "new_display_resolution":
			ok = streamDimension.MatchString(value)
		case "video_bit_rate":
			ok = streamBitrate.MatchString(value)
		case "backend":
			ok = value == "sway" || value == "wayland" || value == "xorg" || value == "xvfb"
		case "device_type":
			ok = value == "Switch 1/2" || value == "PC" || value == "View Only"
		case "audio_source":
			ok = value == "none" || value == "usb" || value == "bluetooth"
		}
		if ok {
			filtered[key] = value
		}
	}
	return filtered
}

// func (wm *WebMaster) removeScreenSession(deviceIdentifier string) {
// 	log.Printf("Removing screen session: %s", deviceIdentifier)
// 	if session, exists := wm.ScreenSessions[deviceIdentifier]; exists {
// 		if session.WSConn != nil {
// 			session.WSConn.Close()
// 		}
// 	}
// 	delete(wm.ScreenSessions, deviceIdentifier)
// }
