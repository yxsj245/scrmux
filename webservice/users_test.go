package webservice

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"testing/fstest"

	"scrmux/config"
	"scrmux/nexus"

	"github.com/gin-gonic/gin"
	"github.com/gorilla/websocket"
)

func TestUserDeviceAssignments(t *testing.T) {
	database := setupLocalMosaicDevices(t, []int{5557, 5558}, []int{5557, 5558})
	gin.SetMode(gin.TestMode)
	store := &config.Store{}
	store.Dummy(config.Config{DisableMCP: true, JWTSecret: "test-secret"})
	wm := New(store, fstest.MapFS{
		"static/test.txt": {Data: []byte("test")},
		"screen.html":     {Data: []byte("<head></head>")},
	})
	t.Cleanup(wm.Close)
	wm.setRouter()
	if err := wm.authService.SetupAdmin("admin", "admin-password"); err != nil {
		t.Fatal(err)
	}
	admin, err := wm.authService.Login("admin", "admin-password")
	if err != nil {
		t.Fatal(err)
	}
	pin, err := wm.GenerateTokenForPIN()
	if err != nil {
		t.Fatal(err)
	}
	call := func(method, path, token, body string, status int) []byte {
		t.Helper()
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Origin", "http://example.com")
		if token != "" {
			req.AddCookie(&http.Cookie{Name: "auth_token", Value: token})
		}
		res := httptest.NewRecorder()
		wm.router.ServeHTTP(res, req)
		if res.Code != status {
			t.Fatalf("%s %s = %d，要 %d：%s", method, path, res.Code, status, res.Body)
		}
		return res.Body.Bytes()
	}
	call("GET", "/api/users", "", "", 401)
	call("GET", "/api/users", pin, "", 403)
	call("POST", "/api/users", admin, `{"username":"admin","password":"test-password"}`, 409)
	created := call("POST", "/api/users", admin, `{"username":"operator","password":"test-password","role":"admin"}`, 201)
	var user managedUser
	if err := json.Unmarshal(created, &user); err != nil || user.ID <= 1 || user.Username != "operator" || user.DeviceUUIDs == nil || len(user.DeviceUUIDs) != 0 {
		t.Fatalf("创建普通用户回包不正确：%s", created)
	}
	login := call("POST", "/api/login", "", `{"username":"operator","password":"test-password"}`, 200)
	var session struct{ Token string }
	if err := json.Unmarshal(login, &session); err != nil || session.Token == "" {
		t.Fatalf("普通用户没有收到令牌：%s", login)
	}
	viewer := session.Token
	if bootstrap := call("GET", "/api/console/bootstrap", viewer, "", 200); !strings.Contains(string(bootstrap), `"role":"viewer"`) {
		t.Fatalf("普通用户权限不正确：%s", bootstrap)
	}
	if account := call("GET", "/api/account", viewer, "", 200); !strings.Contains(string(account), `"username":"operator"`) {
		t.Fatalf("未返回当前账号：%s", account)
	}
	for _, route := range []struct{ method, path string }{
		{"GET", "/api/users"}, {"POST", "/api/config"}, {"GET", "/api/device/local-android"},
		{"GET", "/api/device/local-android/mosaic-uuid-5557/adb"},
		{"POST", "/api/device/local-android/mosaic-uuid-5557/auto-shutdown"},
		{"POST", "/api/device/remove"}, {"POST", "/api/android/connect"},
		{"POST", "/screen/generate-share"}, {"GET", "/api/mcp"},
	} {
		call(route.method, route.path, viewer, "", 403)
	}
	checkList := func(want ...string) {
		t.Helper()
		var result struct{ Devices []deviceView }
		if err := json.Unmarshal(call("GET", "/api/device/list", viewer, "", 200), &result); err != nil {
			t.Fatal(err)
		}
		if len(result.Devices) != len(want) {
			t.Fatalf("授权后设备列表 = %+v，要 %v", result.Devices, want)
		}
		for i, uuid := range want {
			if result.Devices[i].DeviceUUID != uuid {
				t.Fatalf("设备 %d = %q，要 %q", i, result.Devices[i].DeviceUUID, uuid)
			}
		}
	}
	checkList()
	userPath := "/api/users/" + strconv.Itoa(user.ID)
	assign := userPath + "/devices"
	const first = "mosaic-uuid-5557"
	const second = "mosaic-uuid-5558"
	call("PUT", assign, admin, `{"device_uuids":["`+first+`"]}`, 204)
	checkList(first)
	call("PUT", assign, admin, `{"device_uuids":["`+second+`","missing"]}`, 400)
	checkList(first)
	call("PUT", assign, admin, `{}`, 400)
	call("GET", "/screen/"+first, viewer, "", 200)
	call("GET", "/screen/"+second, viewer, "", 403)
	call("GET", "/api/device/streaming/status?device_uuid="+second, viewer, "", 403)
	call("POST", "/api/device/local-android/"+second+"/power", viewer, `{"action":"start"}`, 403)
	stub := startLocalMosaicStub(t, nil)
	call("POST", "/api/device/local-android/mosaic", viewer, `{"ports":[5557,5558]}`, 403)
	if len(stub.received()) != 0 {
		t.Fatal("含未授权设备的拼屏请求不应到达板端")
	}

	server := httptest.NewServer(wm.router)
	defer server.Close()
	headers := http.Header{"Cookie": {"auth_token=" + viewer}}
	conn, res, err := websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(server.URL, "http")+"/screen/ws", headers)
	if err != nil {
		if res != nil && res.Body != nil {
			res.Body.Close()
		}
		t.Fatal(err)
	}
	defer conn.Close()
	if err := conn.WriteJSON(nexus.ConnectionConfig{RemoteUUID: second}); err != nil {
		t.Fatal(err)
	}
	var signal map[string]any
	if err := conn.ReadJSON(&signal); err != nil || signal["status"] != "error" {
		t.Fatalf("WebSocket 未拒绝未分配的设备：%v，%v", signal, err)
	}

	call("PUT", assign, admin, `{"device_uuids":[]}`, 204)
	checkList()
	call("DELETE", "/api/users/1", admin, "", 404)
	call("DELETE", userPath, admin, "", 204)
	call("GET", "/api/console/bootstrap", viewer, "", 401)
	var count int
	if err := database.QueryRow("SELECT count(*) FROM users WHERE role = 'admin'").Scan(&count); err != nil || count != 1 {
		t.Fatalf("管理员账户被改动：%d, %v", count, err)
	}
}

func TestViewerStreamOptionsKeepRecordedTargetAuthoritative(t *testing.T) {
	filtered := viewerStreamConfig(nexus.RemoteConfig{
		"device_id": "another-phone", "device_ip": "another-host", "device_port": "5555",
		"device": "/dev/video1", "vnc_password": "secret", "new_display_resolution": "720x1280",
		"video_bit_rate": "12", "audio": "true", "video_codec": "other-codec", "video_encoder": "invalid",
	})
	if len(filtered) != 3 || filtered["new_display_resolution"] != "720x1280" || filtered["video_bit_rate"] != "12" || filtered["audio"] != "true" {
		t.Fatalf("普通账户串流配置不正确：%v", filtered)
	}
	if publicStreamConfig(nexus.RemoteConfig{"vnc_password": "secret"})["vnc_password"] != "" {
		t.Fatal("浏览器响应不应包含 VNC 凭据")
	}
}
