package webservice

import (
	"crypto/rand"
	"encoding/base32"
	"encoding/base64"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"

	"scrmux/auth"
	"scrmux/config"
	"scrmux/consts"
	db "scrmux/database"
	"scrmux/sdriver"
	"scrmux/sdriver/gamestream"
	linuxDriver "scrmux/sdriver/linux"
	rockchipDriver "scrmux/sdriver/rockchip-hdmirx"
	"scrmux/sdriver/scrcpy"
	"scrmux/sdriver/vnc"

	"github.com/gin-gonic/gin"
	qrcode "github.com/skip2/go-qrcode"
)

// MobileAPIVersion is bumped whenever the companion API changes incompatibly.
const MobileAPIVersion = 1

const mobilePairTTL = 5 * time.Minute

type mobilePairEntry struct {
	UserID    int
	Username  string
	ExpiresAt time.Time
}

// mobilePairStore holds one-time pairing codes exchanged for a JWT by the
// companion app. The zero value is ready to use.
type mobilePairStore struct {
	mu      sync.Mutex
	entries map[string]mobilePairEntry
}

func (s *mobilePairStore) create(userID int, username string, ttl time.Duration) (string, time.Time, error) {
	raw := make([]byte, 5)
	if _, err := rand.Read(raw); err != nil {
		return "", time.Time{}, err
	}
	code := base32.StdEncoding.WithPadding(base32.NoPadding).EncodeToString(raw)
	expiresAt := time.Now().Add(ttl)

	s.mu.Lock()
	defer s.mu.Unlock()
	now := time.Now()
	if s.entries == nil {
		s.entries = make(map[string]mobilePairEntry)
	}
	for key, entry := range s.entries {
		if now.After(entry.ExpiresAt) {
			delete(s.entries, key)
		}
	}
	s.entries[code] = mobilePairEntry{UserID: userID, Username: username, ExpiresAt: expiresAt}
	return code, expiresAt, nil
}

func (s *mobilePairStore) exchange(code string) (mobilePairEntry, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	entry, ok := s.entries[code]
	if !ok {
		return mobilePairEntry{}, false
	}
	delete(s.entries, code)
	if time.Now().After(entry.ExpiresAt) {
		return mobilePairEntry{}, false
	}
	return entry, true
}

func normalizePairCode(raw string) string {
	code := strings.ToUpper(strings.TrimSpace(raw))
	code = strings.ReplaceAll(code, "-", "")
	code = strings.ReplaceAll(code, " ", "")
	return code
}

type mobileServerInfo struct {
	Name          string   `json:"name"`
	APIVersion    int      `json:"api_version"`
	Version       string   `json:"version"`
	Commit        string   `json:"commit"`
	Demo          bool     `json:"demo"`
	TLS           bool     `json:"tls"`
	MCPEnabled    bool     `json:"mcp_enabled"`
	ServerURL     string   `json:"server_url,omitempty"`
	WebSocketPath string   `json:"websocket_path"`
	Features      []string `json:"features"`
	ICEServers    []string `json:"ice_servers"`
}

type mobileUserInfo struct {
	Username string `json:"username"`
	Role     string `json:"role"`
}

type mobilePreset struct {
	ID          string            `json:"id"`
	Label       string            `json:"label"`
	Description string            `json:"description"`
	Config      map[string]string `json:"config"`
}

func (wm *WebMaster) mobileServerInfo(c *gin.Context) mobileServerInfo {
	cfg := wm.configStore.Get()
	features := []string{
		"webrtc",
		"websocket",
		"pair-code",
		"media-meta",
		"touch-multi",
		"text-input",
		"clipboard",
	}
	if !consts.DEMO_MODE {
		features = append(features, "android-files", "android-shell", "android-apps")
	}
	ice := cfg.ICEServers
	if ice == nil {
		ice = []string{}
	}
	return mobileServerInfo{
		Name:          "scrmux",
		APIVersion:    MobileAPIVersion,
		Version:       consts.VERSION,
		Commit:        consts.COMMIT,
		Demo:          consts.DEMO_MODE,
		TLS:           cfg.TLS || c.Request.TLS != nil,
		MCPEnabled:    !cfg.DisableMCP && !consts.DEMO_MODE,
		ServerURL:     mobilePublicServerURL(c, cfg),
		WebSocketPath: "/screen/ws",
		Features:      features,
		ICEServers:    ice,
	}
}

// mobilePublicServerURL guesses the URL a phone on the LAN can reach. The app
// always lets the user override the address manually.
func mobilePublicServerURL(c *gin.Context, cfg config.Config) string {
	scheme := "http"
	if cfg.TLS || c.Request.TLS != nil {
		scheme = "https"
	}

	host := strings.TrimSpace(c.Request.Host)
	hostName := host
	if h, _, err := net.SplitHostPort(host); err == nil {
		hostName = h
	}
	isLoopback := hostName == "localhost" || hostName == "0.0.0.0" || hostName == "::1" ||
		strings.HasPrefix(hostName, "127.")

	domain := strings.TrimSpace(cfg.Domain)
	if domain != "" && domain != "localhost" && (host == "" || isLoopback) {
		port := listenPort(cfg.Listen)
		if port != "" && !isDefaultPort(scheme, port) {
			host = net.JoinHostPort(domain, port)
		} else {
			host = domain
		}
	}
	if host == "" {
		host = net.JoinHostPort("localhost", defaultListenPort(cfg.Listen))
	}
	return scheme + "://" + host
}

func listenPort(listen string) string {
	if listen == "" {
		return ""
	}
	if _, port, err := net.SplitHostPort(listen); err == nil {
		return port
	}
	return ""
}

func defaultListenPort(listen string) string {
	if port := listenPort(listen); port != "" {
		return port
	}
	return "8081"
}

func isDefaultPort(scheme, port string) bool {
	return (scheme == "https" && port == "443") || (scheme == "http" && port == "80")
}

func mobilePresets() []mobilePreset {
	return []mobilePreset{
		{
			ID:          "smooth",
			Label:       "流畅",
			Description: "720p · 30fps · 4Mbps，适合移动网络",
			Config: map[string]string{
				"video_quality":  "720p",
				"max_fps":        "30",
				"video_bit_rate": "4",
				"resolution":     "1280x720",
				"frame_rate":     "30",
			},
		},
		{
			ID:          "balanced",
			Label:       "均衡",
			Description: "1080p · 60fps · 8Mbps，推荐",
			Config: map[string]string{
				"video_quality":  "1080p",
				"max_fps":        "60",
				"video_bit_rate": "8",
				"resolution":     "1920x1080",
				"frame_rate":     "60",
			},
		},
		{
			ID:          "hd",
			Label:       "高清",
			Description: "1080p · 60fps · 16Mbps，局域网优先",
			Config: map[string]string{
				"video_quality":  "1080p",
				"max_fps":        "60",
				"video_bit_rate": "16",
				"resolution":     "1920x1080",
				"frame_rate":     "60",
			},
		},
		{
			ID:          "ultra",
			Label:       "超清",
			Description: "1440p · 60fps · 24Mbps，高带宽网络",
			Config: map[string]string{
				"video_quality":  "1440p",
				"max_fps":        "60",
				"video_bit_rate": "24",
				"resolution":     "2560x1440",
				"frame_rate":     "60",
			},
		},
	}
}

// GET /api/mobile/hello (public)
func (wm *WebMaster) handleMobileHello(c *gin.Context) {
	c.Header("Cache-Control", "no-store")
	info := wm.mobileServerInfo(c)
	c.JSON(http.StatusOK, gin.H{
		"name":        info.Name,
		"api_version": info.APIVersion,
		"version":     info.Version,
		"demo":        info.Demo,
		"tls":         info.TLS,
		"server_url":  info.ServerURL,
		"features":    info.Features,
	})
}

type mobileAuthResponse struct {
	Token     string           `json:"token"`
	ExpiresIn int64            `json:"expires_in"`
	User      mobileUserInfo   `json:"user"`
	Server    mobileServerInfo `json:"server"`
}

// POST /api/mobile/login (public) — 与浏览器登录等价，但直接返回 Bearer Token。
func (wm *WebMaster) handleMobileLogin(c *gin.Context) {
	var req struct {
		Username string `json:"username"`
		Password string `json:"password"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "Invalid request format"})
		return
	}
	req.Username = strings.TrimSpace(req.Username)
	if req.Username == "" || req.Password == "" {
		c.JSON(http.StatusBadRequest, gin.H{"error": "Please enter the username and password"})
		return
	}
	if consts.DEMO_MODE {
		// Demo 模式不校验账号，客户端凭任意非空凭据即可进入演示设备
		c.Header("Cache-Control", "no-store")
		c.JSON(http.StatusOK, mobileAuthResponse{
			Token:     "demo",
			ExpiresIn: 0,
			User:      mobileUserInfo{Username: req.Username, Role: "admin"},
			Server:    wm.mobileServerInfo(c),
		})
		return
	}

	wm.authMu.Lock()
	token, _, role, err := wm.authService.LoginWithUser(req.Username, req.Password)
	wm.authMu.Unlock()
	if err != nil {
		if errors.Is(err, auth.ErrInvalidCredentials) {
			c.JSON(http.StatusUnauthorized, gin.H{"error": "Invalid username or password"})
		} else {
			c.JSON(http.StatusInternalServerError, gin.H{"error": "Login failed"})
		}
		return
	}
	c.Header("Cache-Control", "no-store")
	c.JSON(http.StatusOK, mobileAuthResponse{
		Token:     token,
		ExpiresIn: int64(7 * 24 * time.Hour / time.Second),
		User:      mobileUserInfo{Username: req.Username, Role: role},
		Server:    wm.mobileServerInfo(c),
	})
}

// POST /api/mobile/pair/code (authed) — 生成一次性配对码与二维码，供手机 App 扫码登录。
func (wm *WebMaster) handleMobilePairCode(c *gin.Context) {
	if consts.DEMO_MODE {
		c.JSON(http.StatusBadRequest, gin.H{"error": "Pairing is not available in demo mode"})
		return
	}
	userID, err := strconv.Atoi(c.GetString("userid"))
	if err != nil || userID <= 0 {
		c.JSON(http.StatusForbidden, gin.H{"error": "请使用账号密码或通行密钥登录后生成配对码"})
		return
	}
	username := c.GetString("username")
	code, expiresAt, err := wm.mobilePairs.create(userID, username, mobilePairTTL)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": "Failed to generate pairing code"})
		return
	}

	info := wm.mobileServerInfo(c)
	serverURL := info.ServerURL
	if serverURL == "" {
		serverURL = "https://localhost:8081"
	}
	query := url.Values{}
	query.Set("server", serverURL)
	query.Set("code", code)
	payload := "scrmux://pair?" + query.Encode()
	png, err := qrcode.Encode(payload, qrcode.Medium, 360)
	qrDataURL := ""
	if err == nil {
		qrDataURL = "data:image/png;base64," + base64.StdEncoding.EncodeToString(png)
	}
	c.Header("Cache-Control", "no-store")
	c.JSON(http.StatusOK, gin.H{
		"code":        code,
		"expires_in":  int64(mobilePairTTL / time.Second),
		"expires_at":  expiresAt.Unix(),
		"server_url":  serverURL,
		"qr_payload":  payload,
		"qr_data_url": qrDataURL,
	})
}

// POST /api/mobile/pair/exchange (public) — 用一次性配对码换取 Token。
func (wm *WebMaster) handleMobilePairExchange(c *gin.Context) {
	if consts.DEMO_MODE {
		c.JSON(http.StatusBadRequest, gin.H{"error": "Pairing is not available in demo mode"})
		return
	}
	var req struct {
		Code string `json:"code"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "Invalid request format"})
		return
	}
	code := normalizePairCode(req.Code)
	if code == "" {
		c.JSON(http.StatusBadRequest, gin.H{"error": "Pairing code is required"})
		return
	}
	entry, ok := wm.mobilePairs.exchange(code)
	if !ok {
		c.JSON(http.StatusUnauthorized, gin.H{"error": "Invalid or expired pairing code"})
		return
	}

	wm.authMu.Lock()
	token, expiresIn, role, err := wm.authService.IssueTokenForUser(entry.UserID, entry.Username, "pair")
	wm.authMu.Unlock()
	if err != nil {
		c.JSON(http.StatusUnauthorized, gin.H{"error": "账号不存在或已失效，请重新生成配对码"})
		return
	}
	c.Header("Cache-Control", "no-store")
	c.JSON(http.StatusOK, mobileAuthResponse{
		Token:     token,
		ExpiresIn: expiresIn,
		User:      mobileUserInfo{Username: entry.Username, Role: role},
		Server:    wm.mobileServerInfo(c),
	})
}

// GET /api/mobile/bootstrap (authed) — 手机客户端首屏一次拉取服务器信息、设备列表与串流预设。
func (wm *WebMaster) handleMobileBootstrap(c *gin.Context) {
	views, err := wm.collectDeviceViews(c.Request.Context(), c.GetString("role"), c.GetString("userid"))
	if err != nil {
		log.Printf("[mobile-bootstrap] collect devices failed: %v", err)
		c.JSON(http.StatusInternalServerError, gin.H{"error": "Internal server error"})
		return
	}
	username := c.GetString("username")
	c.Header("Cache-Control", "no-store")
	c.JSON(http.StatusOK, gin.H{
		"server":  wm.mobileServerInfo(c),
		"user":    mobileUserInfo{Username: username, Role: c.GetString("role")},
		"devices": views,
		"presets": mobilePresets(),
	})
}

type mobileStreamInfo struct {
	Join              bool              `json:"join"`
	ProtocolTransport string            `json:"protocol_transport"`
	VideoCodec        string            `json:"video_codec"`
	AudioCodec        string            `json:"audio_codec"`
	ActiveConfig      map[string]string `json:"active_config,omitempty"`
	RemoteDefaults    map[string]string `json:"remote_defaults"`
}

// GET /api/mobile/device/:uuid (authed) — 返回设备详情、当前串流状态以及客户端开流所需的默认参数。
func (wm *WebMaster) handleMobileDeviceInfo(c *gin.Context) {
	deviceUUID := strings.TrimSpace(c.Param("uuid"))
	if deviceUUID == "" {
		c.JSON(http.StatusBadRequest, gin.H{"error": "device uuid is required"})
		return
	}
	device, err := db.QueryDeviceByUUID(consts.DB, deviceUUID)
	if err != nil {
		c.JSON(http.StatusNotFound, gin.H{"error": "Device not found"})
		return
	}
	if allowed, err := deviceAccess(c.Request.Context(), c.GetString("role"), c.GetString("userid"), deviceUUID); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": "Internal server error"})
		return
	} else if !allowed {
		c.JSON(http.StatusForbidden, gin.H{"error": "此设备未分配给当前账户"})
		return
	}

	streaming, activeCfg := wm.Nexus.GetStreamingConfigByRemoteUUID(deviceUUID)
	defaults := mobileRemoteDefaults(device)

	videoCodec := consts.CODEC_TYPE_H264
	if streaming && activeCfg["video_codec"] != "" {
		videoCodec = activeCfg["video_codec"]
	}
	audioCodec := consts.CODEC_TYPE_OPUS
	if streaming && activeCfg["audio_codec"] != "" {
		audioCodec = activeCfg["audio_codec"]
	}

	streamInfo := mobileStreamInfo{
		Join:              streaming,
		ProtocolTransport: consts.PROTOCOL_TYPE_WEBRTC,
		VideoCodec:        videoCodec,
		AudioCodec:        audioCodec,
		RemoteDefaults:    defaults,
	}
	if streaming && activeCfg != nil {
		streamInfo.ActiveConfig = activeCfg
	}

	c.Header("Cache-Control", "no-store")
	c.JSON(http.StatusOK, gin.H{
		"device": gin.H{
			"device_uuid":         device.DeviceUUID,
			"device_type":         device.DeviceType,
			"device_id":           device.DeviceID,
			"device_display_name": device.DeviceDisplayName,
			"device_ip":           device.DeviceIP,
			"device_ipv6":         device.DeviceIPv6,
			"device_port":         device.DevicePort,
		},
		"streaming": streaming,
		"stream":    streamInfo,
	})
}

// mobileRemoteDefaults builds the RemoteConfig map the client sends over the
// /screen/ws signaling channel. Driver schema defaults come from the same
// definitions the web console uses, so new options stay in sync automatically.
func mobileRemoteDefaults(device db.DeviceInfo) map[string]string {
	defaults := map[string]string{
		"protocol_transport":          consts.PROTOCOL_TYPE_WEBRTC,
		"video_codec":                 consts.CODEC_TYPE_H264,
		"audio_codec":                 consts.CODEC_TYPE_OPUS,
		"av_sync":                     "false",
		"dont_trust_remote_timestamp": "false",
		"device_uuid":                 device.DeviceUUID,
		"device_type":                 device.DeviceType,
		"device_id":                   device.DeviceID,
	}
	if device.DeviceDisplayName != "" {
		defaults["device_display_name"] = device.DeviceDisplayName
	}

	ip := device.DeviceIP
	if ip == "" {
		ip = device.DeviceIPv6
	}
	if device.DeviceType == consts.DEVICE_TYPE_GAMESTREAM {
		preferred := gamestream.PreferredAddress(device.DevicePreferredIP, device.DeviceIP, device.DeviceIPv6)
		if preferred != "" {
			ip = preferred
		}
	}
	if ip != "" {
		defaults["device_ip"] = ip
	}
	if device.DevicePort > 0 {
		defaults["device_port"] = strconv.Itoa(device.DevicePort)
	}

	for _, param := range deviceConfigSchema(device.DeviceType) {
		value, ok := configDefaultString(param.Default)
		if !ok {
			continue
		}
		if _, exists := defaults[param.Name]; !exists {
			defaults[param.Name] = value
		}
	}
	return defaults
}

func configDefaultString(value any) (string, bool) {
	switch v := value.(type) {
	case nil:
		return "", false
	case bool:
		if v {
			return "true", true
		}
		return "false", true
	case string:
		if strings.TrimSpace(v) == "" {
			return "", false
		}
		return v, true
	case int:
		return strconv.Itoa(v), true
	case int64:
		return strconv.FormatInt(v, 10), true
	case float64:
		return strconv.FormatFloat(v, 'f', -1, 64), true
	default:
		text := strings.TrimSpace(fmt.Sprint(v))
		if text == "" {
			return "", false
		}
		return text, true
	}
}

func deviceConfigSchema(deviceType string) []sdriver.ConfigParamDescription {
	switch strings.ToLower(deviceType) {
	case consts.DEVICE_TYPE_ANDROID:
		return scrcpy.ConfigDescription()
	case consts.DEVICE_TYPE_LINUX:
		return linuxDriver.ConfigDescription()
	case consts.DEVICE_TYPE_ROCKCHIP_HDMIRX:
		return rockchipDriver.ConfigDescription()
	case consts.DEVICE_TYPE_GAMESTREAM:
		return gamestream.ConfigDescription()
	case consts.DEVICE_TYPE_VNC:
		return vnc.ConfigDescription()
	default:
		return nil
	}
}
