package webservice

import (
	"bytes"
	"encoding/json"
	"io/fs"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"testing/fstest"

	"scrmux/auth"
	"scrmux/config"
	"scrmux/consts"
	db "scrmux/database"
	"scrmux/nexus"
	scrmcp "scrmux/webservice/mcp"

	"github.com/gin-gonic/gin"
)

func newMobileTestWebMaster(t *testing.T) (*WebMaster, string) {
	t.Helper()
	database, err := db.InitDB(filepath.Join(t.TempDir(), "mobile.db"))
	if err != nil {
		t.Fatal(err)
	}
	previousDB := consts.DB
	previousDemo := consts.DEMO_MODE
	consts.DB = database
	consts.DEMO_MODE = false
	t.Cleanup(func() {
		consts.DB = previousDB
		consts.DEMO_MODE = previousDemo
		_ = database.Close()
	})

	service := auth.NewService("test-secret")
	if err := service.SetupAdmin("admin", "test-password-123"); err != nil {
		t.Fatal(err)
	}
	gin.SetMode(gin.TestMode)
	var assets fs.FS = fstest.MapFS{"static/test": {Data: []byte("test")}}
	wm := &WebMaster{
		authService:       service,
		jwtSecret:         []byte("test-secret"),
		staticFS:          assets,
		devicesDiscovered: make(map[string]db.DeviceInfo),
	}
	wm.configStore = &config.Store{}
	wm.configStore.Dummy(config.Config{
		DisableMCP: true,
		Listen:     "0.0.0.0:8081",
		TLS:        true,
		Domain:     "scrmux.test",
	})
	wm.Nexus = nexus.NewNexus(wm.configStore)
	wm.MCPManager = scrmcp.NewMCPServer(wm.Nexus)
	wm.setRouter()

	token, err := service.Login("admin", "test-password-123")
	if err != nil {
		t.Fatal(err)
	}
	return wm, token
}

func mobileRequest(t *testing.T, wm *WebMaster, method, path, token string, body any) *httptest.ResponseRecorder {
	t.Helper()
	var reader *bytes.Reader
	if body != nil {
		data, err := json.Marshal(body)
		if err != nil {
			t.Fatal(err)
		}
		reader = bytes.NewReader(data)
	} else {
		reader = bytes.NewReader(nil)
	}
	req := httptest.NewRequest(method, "https://scrmux.test"+path, reader)
	req.Host = "192.168.1.10:8081"
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	rec := httptest.NewRecorder()
	wm.router.ServeHTTP(rec, req)
	return rec
}

func TestMobileHelloAndLogin(t *testing.T) {
	wm, _ := newMobileTestWebMaster(t)

	rec := mobileRequest(t, wm, http.MethodGet, "/api/mobile/hello", "", nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("hello status = %d: %s", rec.Code, rec.Body.String())
	}
	var hello map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &hello); err != nil {
		t.Fatal(err)
	}
	if hello["name"] != "scrmux" || hello["api_version"] != float64(MobileAPIVersion) {
		t.Fatalf("unexpected hello payload: %v", hello)
	}
	if hello["server_url"] != "https://192.168.1.10:8081" {
		t.Fatalf("server_url = %v", hello["server_url"])
	}

	rec = mobileRequest(t, wm, http.MethodPost, "/api/mobile/login", "", map[string]string{
		"username": "admin",
		"password": "wrong-password",
	})
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("wrong password status = %d: %s", rec.Code, rec.Body.String())
	}

	rec = mobileRequest(t, wm, http.MethodPost, "/api/mobile/login", "", map[string]string{
		"username": "admin",
		"password": "test-password-123",
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("login status = %d: %s", rec.Code, rec.Body.String())
	}
	var authResp mobileAuthResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &authResp); err != nil {
		t.Fatal(err)
	}
	if authResp.Token == "" || authResp.User.Username != "admin" || authResp.Server.Name != "scrmux" {
		t.Fatalf("unexpected login payload: %+v", authResp)
	}

	rec = mobileRequest(t, wm, http.MethodGet, "/api/mobile/bootstrap", authResp.Token, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("bootstrap unauthorized status = %d: %s", rec.Code, rec.Body.String())
	}
}

func TestMobileBootstrapDemo(t *testing.T) {
	wm, _ := newMobileTestWebMaster(t)
	consts.DEMO_MODE = true

	rec := mobileRequest(t, wm, http.MethodGet, "/api/mobile/bootstrap", "", nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("bootstrap status = %d: %s", rec.Code, rec.Body.String())
	}
	var payload struct {
		Server  mobileServerInfo `json:"server"`
		Devices []deviceView     `json:"devices"`
		Presets []mobilePreset   `json:"presets"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &payload); err != nil {
		t.Fatal(err)
	}
	if len(payload.Devices) == 0 {
		t.Fatalf("expected demo device in bootstrap: %s", rec.Body.String())
	}
	if len(payload.Presets) != 4 || payload.Presets[1].Config["video_bit_rate"] != "8" {
		t.Fatalf("unexpected presets: %+v", payload.Presets)
	}
	if payload.Server.Demo != true || payload.Server.WebSocketPath != "/screen/ws" {
		t.Fatalf("unexpected server info: %+v", payload.Server)
	}

	// Demo 模式允许任意凭据登录
	rec = mobileRequest(t, wm, http.MethodPost, "/api/mobile/login", "", map[string]string{
		"username": "demo",
		"password": "anything",
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("demo login status = %d: %s", rec.Code, rec.Body.String())
	}
}

func TestMobileDeviceInfoDefaults(t *testing.T) {
	wm, token := newMobileTestWebMaster(t)
	device := db.DeviceInfo{
		DeviceUUID:        "dev-android-1",
		DeviceType:        consts.DEVICE_TYPE_ANDROID,
		DeviceID:          "192.168.1.20:5555",
		DeviceDisplayName: "Pixel",
		DeviceIP:          "192.168.1.20",
		DevicePort:        5555,
	}
	if err := db.InsertDevice(consts.DB, device); err != nil {
		t.Fatal(err)
	}

	rec := mobileRequest(t, wm, http.MethodGet, "/api/mobile/device/dev-android-1", "", nil)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("unauthenticated status = %d, want 401", rec.Code)
	}

	rec = mobileRequest(t, wm, http.MethodGet, "/api/mobile/device/dev-android-1", token, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("device info status = %d: %s", rec.Code, rec.Body.String())
	}
	var payload struct {
		Stream mobileStreamInfo `json:"stream"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &payload); err != nil {
		t.Fatal(err)
	}
	defaults := payload.Stream.RemoteDefaults
	want := map[string]string{
		"protocol_transport": "webrtc",
		"video_codec":        "h264",
		"audio_codec":        "opus",
		"audio":              "true",
		"control":            "true",
		"video_quality":      "1080p",
		"max_fps":            "60",
		"video_bit_rate":     "8",
		"intra_refresh":      "true",
		"device_uuid":        "dev-android-1",
		"device_type":        "android",
		"device_ip":          "192.168.1.20",
		"device_port":        "5555",
	}
	for key, expected := range want {
		if defaults[key] != expected {
			t.Errorf("defaults[%q] = %q, want %q", key, defaults[key], expected)
		}
	}
	if payload.Stream.Join || payload.Stream.VideoCodec != "h264" {
		t.Fatalf("unexpected stream info: %+v", payload.Stream)
	}

	rec = mobileRequest(t, wm, http.MethodGet, "/api/mobile/device/missing", token, nil)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("missing device status = %d, want 404", rec.Code)
	}
}

func TestMobilePairCodeFlow(t *testing.T) {
	wm, token := newMobileTestWebMaster(t)
	if err := db.InsertDevice(consts.DB, db.DeviceInfo{
		DeviceUUID: "dev-android-2",
		DeviceType: consts.DEVICE_TYPE_ANDROID,
		DeviceID:   "192.168.1.21:5555",
	}); err != nil {
		t.Fatal(err)
	}

	rec := mobileRequest(t, wm, http.MethodPost, "/api/mobile/pair/code", token, map[string]any{})
	if rec.Code != http.StatusOK {
		t.Fatalf("pair code status = %d: %s", rec.Code, rec.Body.String())
	}
	var pair struct {
		Code      string `json:"code"`
		ServerURL string `json:"server_url"`
		QRPayload string `json:"qr_payload"`
		QRDataURL string `json:"qr_data_url"`
		ExpiresIn int64  `json:"expires_in"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &pair); err != nil {
		t.Fatal(err)
	}
	if len(pair.Code) != 8 || pair.ExpiresIn != int64(mobilePairTTL.Seconds()) {
		t.Fatalf("unexpected pairing code payload: %+v", pair)
	}
	if !strings.HasPrefix(pair.QRPayload, "scrmux://pair?") || !strings.Contains(pair.QRPayload, "code="+pair.Code) {
		t.Fatalf("unexpected QR payload: %q", pair.QRPayload)
	}
	if !strings.HasPrefix(pair.QRDataURL, "data:image/png;base64,") {
		t.Fatalf("unexpected QR data url prefix: %q", pair.QRDataURL[:min(len(pair.QRDataURL), 32)])
	}

	rec = mobileRequest(t, wm, http.MethodPost, "/api/mobile/pair/exchange", "", map[string]string{"code": pair.Code})
	if rec.Code != http.StatusOK {
		t.Fatalf("exchange status = %d: %s", rec.Code, rec.Body.String())
	}
	var authResp mobileAuthResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &authResp); err != nil {
		t.Fatal(err)
	}
	if authResp.Token == "" || authResp.User.Username != "admin" {
		t.Fatalf("unexpected exchange payload: %+v", authResp)
	}

	rec = mobileRequest(t, wm, http.MethodGet, "/api/mobile/device/dev-android-2", authResp.Token, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("paired token rejected: %d %s", rec.Code, rec.Body.String())
	}

	// 配对码一次性使用
	rec = mobileRequest(t, wm, http.MethodPost, "/api/mobile/pair/exchange", "", map[string]string{"code": pair.Code})
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("reused code status = %d, want 401", rec.Code)
	}
	rec = mobileRequest(t, wm, http.MethodPost, "/api/mobile/pair/exchange", "", map[string]string{"code": "NOTACODE"})
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("invalid code status = %d, want 401", rec.Code)
	}
}

func TestMobileViewerRoleIsolation(t *testing.T) {
	wm, _ := newMobileTestWebMaster(t)
	devices := []db.DeviceInfo{
		{DeviceUUID: "dev-visible", DeviceType: consts.DEVICE_TYPE_ANDROID, DeviceID: "192.168.1.30:5555", DeviceDisplayName: "Visible"},
		{DeviceUUID: "dev-hidden", DeviceType: consts.DEVICE_TYPE_ANDROID, DeviceID: "192.168.1.31:5555", DeviceDisplayName: "Hidden"},
	}
	for _, device := range devices {
		if err := db.InsertDevice(consts.DB, device); err != nil {
			t.Fatal(err)
		}
	}
	result, err := consts.DB.Exec(`INSERT INTO users (username, password_hash, role) VALUES ('viewer', 'unused-hash', 'viewer')`)
	if err != nil {
		t.Fatal(err)
	}
	viewerID, err := result.LastInsertId()
	if err != nil {
		t.Fatal(err)
	}
	if _, err := consts.DB.Exec(`INSERT INTO user_security (user_id, user_handle) VALUES (?, randomblob(32))`, viewerID); err != nil {
		t.Fatal(err)
	}
	if _, err := consts.DB.Exec(`INSERT INTO user_devices (user_id, device_uuid) VALUES (?, 'dev-visible')`, viewerID); err != nil {
		t.Fatal(err)
	}

	// 使用配对码流程验证普通用户保持 viewer 角色
	pair, _, err := wm.mobilePairs.create(int(viewerID), "viewer", mobilePairTTL)
	if err != nil {
		t.Fatal(err)
	}
	rec := mobileRequest(t, wm, http.MethodPost, "/api/mobile/pair/exchange", "", map[string]string{"code": pair})
	if rec.Code != http.StatusOK {
		t.Fatalf("viewer exchange status = %d: %s", rec.Code, rec.Body.String())
	}
	var authResp mobileAuthResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &authResp); err != nil {
		t.Fatal(err)
	}
	if authResp.User.Username != "viewer" || authResp.User.Role != "viewer" {
		t.Fatalf("unexpected viewer auth payload: %+v", authResp)
	}

	// bootstrap 只返回分配给该用户的设备
	rec = mobileRequest(t, wm, http.MethodGet, "/api/mobile/bootstrap", authResp.Token, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("viewer bootstrap status = %d: %s", rec.Code, rec.Body.String())
	}
	var bootstrap struct {
		User    mobileUserInfo `json:"user"`
		Devices []deviceView   `json:"devices"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &bootstrap); err != nil {
		t.Fatal(err)
	}
	if bootstrap.User.Role != "viewer" {
		t.Fatalf("bootstrap role = %q, want viewer", bootstrap.User.Role)
	}
	if len(bootstrap.Devices) != 1 || bootstrap.Devices[0].DeviceUUID != "dev-visible" {
		t.Fatalf("viewer devices = %+v, want only dev-visible", bootstrap.Devices)
	}

	// 未授权设备详情返回 403，已授权设备正常返回
	rec = mobileRequest(t, wm, http.MethodGet, "/api/mobile/device/dev-hidden", authResp.Token, nil)
	if rec.Code != http.StatusForbidden {
		t.Fatalf("viewer hidden device status = %d, want 403: %s", rec.Code, rec.Body.String())
	}
	rec = mobileRequest(t, wm, http.MethodGet, "/api/mobile/device/dev-visible", authResp.Token, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("viewer visible device status = %d: %s", rec.Code, rec.Body.String())
	}

	// 普通用户创建的配对码仍签发 viewer 令牌
	rec = mobileRequest(t, wm, http.MethodPost, "/api/mobile/pair/code", authResp.Token, map[string]any{})
	if rec.Code != http.StatusOK {
		t.Fatalf("viewer pair code status = %d: %s", rec.Code, rec.Body.String())
	}
}
