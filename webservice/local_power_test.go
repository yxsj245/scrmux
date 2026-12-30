package webservice

import (
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"time"

	"scrmux/consts"
	db "scrmux/database"

	"github.com/gin-gonic/gin"
)

func localPowerTestRouter(role, userID string) *gin.Engine {
	gin.SetMode(gin.TestMode)
	router := gin.New()
	router.Use(func(c *gin.Context) {
		c.Set("role", role)
		c.Set("userid", userID)
		c.Next()
	})
	wm := &WebMaster{}
	router.POST("/api/device/local-android/:uuid/power", wm.handleLocalPower)
	router.POST("/api/device/local-android/:uuid/auto-shutdown", wm.handleLocalAutoShutdown)
	return router
}

func insertPowerDevice(t *testing.T, database *sql.DB, uuid, deviceID string) {
	t.Helper()
	if err := db.InsertDevice(database, db.DeviceInfo{
		DeviceUUID: uuid, DeviceType: consts.DEVICE_TYPE_ANDROID, DeviceID: deviceID,
		DeviceDisplayName: "box-Android12", DeviceIP: "127.0.0.1", DevicePort: 5557,
	}); err != nil {
		t.Fatal(err)
	}
}

func callLocalPower(router http.Handler, path, body string, origin bool) *httptest.ResponseRecorder {
	request := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	request.Header.Set("Content-Type", "application/json")
	if origin {
		request.Header.Set("Origin", "http://example.com")
	}
	recorder := httptest.NewRecorder()
	router.ServeHTTP(recorder, request)
	return recorder
}

func TestLocalPowerUsesDatabaseDeviceIDAndContainerAction(t *testing.T) {
	database := localAndroidTestDB(t)
	insertPowerDevice(t, database, "power-uuid", "127.0.0.1:5557")
	stub := startLocalAndroidStub(t, func(string) string { return `{"ok":true}` + "\n" }, false)
	router := localPowerTestRouter("admin", "admin")

	for _, action := range []string{"start", "stop"} {
		recorder := callLocalPower(router, "/api/device/local-android/power-uuid/power",
			`{"action":"`+action+`"}`, true)
		if recorder.Code != http.StatusOK || recorder.Body.String() != `{"ok":true}` {
			t.Fatalf("action %s status = %d body = %s", action, recorder.Code, recorder.Body.String())
		}
	}
	lines := stub.received()
	if len(lines) != 2 || lines[0] != "{\"action\":\"power\",\"port\":5557,\"power\":\"start\"}\n" ||
		lines[1] != "{\"action\":\"power\",\"port\":5557,\"power\":\"stop\"}\n" {
		t.Fatalf("power requests = %q", lines)
	}
}

func TestLocalPowerRejectsNonLocalDeviceID(t *testing.T) {
	database := localAndroidTestDB(t)
	insertPowerDevice(t, database, "remote-uuid", "192.168.1.20:5557")
	stub := startLocalAndroidStub(t, func(string) string { return `{"ok":true}` + "\n" }, false)
	recorder := callLocalPower(localPowerTestRouter("admin", "admin"),
		"/api/device/local-android/remote-uuid/power", `{"action":"stop"}`, true)
	if recorder.Code != http.StatusBadRequest {
		t.Fatalf("status = %d: %s", recorder.Code, recorder.Body.String())
	}
	if message := localAndroidErrorMessage(t, recorder); !strings.Contains(message, "本机安卓") {
		t.Fatalf("error = %q", message)
	}
	if received := stub.received(); len(received) != 0 {
		t.Fatalf("非本机设备不应发往管理服务：%q", received)
	}
	if err := db.InsertDevice(database, db.DeviceInfo{
		DeviceUUID: "vnc-uuid", DeviceType: "vnc", DeviceID: "127.0.0.1:5557",
		DeviceDisplayName: "vnc", DeviceIP: "127.0.0.1", DevicePort: 5557,
	}); err != nil {
		t.Fatal(err)
	}
	recorder = callLocalPower(localPowerTestRouter("admin", "admin"),
		"/api/device/local-android/vnc-uuid/power", `{"action":"stop"}`, true)
	if recorder.Code != http.StatusBadRequest {
		t.Fatalf("non-android status = %d: %s", recorder.Code, recorder.Body.String())
	}
	if message := localAndroidErrorMessage(t, recorder); !strings.Contains(message, "安卓") {
		t.Fatalf("error = %q", message)
	}
}

func TestLocalAutoShutdownSetsPersistentSwitch(t *testing.T) {
	database := localAndroidTestDB(t)
	insertPowerDevice(t, database, "power-uuid", "127.0.0.1:5557")
	stub := startLocalAndroidStub(t, func(string) string { return `{"ok":true}` + "\n" }, false)
	router := localPowerTestRouter("admin", "admin")

	for _, enabled := range []bool{true, false} {
		body := `{"enabled":false}`
		if enabled {
			body = `{"enabled":true}`
		}
		recorder := callLocalPower(router, "/api/device/local-android/power-uuid/auto-shutdown", body, true)
		if recorder.Code != http.StatusOK {
			t.Fatalf("enabled %v status = %d: %s", enabled, recorder.Code, recorder.Body.String())
		}
		var reply map[string]any
		if err := json.Unmarshal(recorder.Body.Bytes(), &reply); err != nil {
			t.Fatal(err)
		}
		if reply["ok"] != true || reply["enabled"] != enabled {
			t.Fatalf("reply = %v", reply)
		}
	}
	lines := stub.received()
	if len(lines) != 2 || lines[0] != "{\"action\":\"auto_shutdown\",\"port\":5557,\"auto_shutdown\":true}\n" ||
		lines[1] != "{\"action\":\"auto_shutdown\",\"port\":5557,\"auto_shutdown\":false}\n" {
		t.Fatalf("auto shutdown requests = %q", lines)
	}
}

func TestLocalPowerRejectsInvalidInputs(t *testing.T) {
	database := localAndroidTestDB(t)
	insertPowerDevice(t, database, "power-uuid", "127.0.0.1:5557")
	stub := startLocalAndroidStub(t, func(string) string { return `{"ok":true}` + "\n" }, false)
	router := localPowerTestRouter("admin", "admin")

	for _, body := range []string{
		"", "{", "{}", `{"action":""}`, `{"action":"restart"}`, `{"action":"STOP"}`,
		`{"action":true}`, `{"action":"stop","extra":1}`, `{"action":"stop"}{"action":"start"}`,
		`{"action":"` + strings.Repeat("a", localAndroidMaxBody) + `"}`,
	} {
		recorder := callLocalPower(router, "/api/device/local-android/power-uuid/power", body, true)
		if recorder.Code != http.StatusBadRequest {
			t.Fatalf("body %q status = %d: %s", body, recorder.Code, recorder.Body.String())
		}
		localAndroidErrorMessage(t, recorder)
	}
	for _, body := range []string{
		"", "{", "{}", `{"enabled":null}`, `{"enabled":"true"}`, `{"enabled":1}`,
		`{"enabled":true,"extra":1}`, `{"enabled":true}{"enabled":false}`,
	} {
		recorder := callLocalPower(router, "/api/device/local-android/power-uuid/auto-shutdown", body, true)
		if recorder.Code != http.StatusBadRequest {
			t.Fatalf("body %q status = %d: %s", body, recorder.Code, recorder.Body.String())
		}
		localAndroidErrorMessage(t, recorder)
	}
	if received := stub.received(); len(received) != 0 {
		t.Fatalf("无效请求不应发往管理服务：%q", received)
	}
}

func TestLocalPowerRequiresSameOriginAndDeviceAccess(t *testing.T) {
	database := localAndroidTestDB(t)
	insertPowerDevice(t, database, "power-uuid", "127.0.0.1:5557")
	stub := startLocalAndroidStub(t, func(string) string { return `{"ok":true}` + "\n" }, false)

	for _, path := range []string{
		"/api/device/local-android/power-uuid/power",
		"/api/device/local-android/power-uuid/auto-shutdown",
	} {
		body := `{"action":"stop"}`
		if strings.HasSuffix(path, "auto-shutdown") {
			body = `{"enabled":true}`
		}
		recorder := callLocalPower(localPowerTestRouter("admin", "admin"), path, body, false)
		if recorder.Code != http.StatusForbidden {
			t.Fatalf("path %s without origin status = %d: %s", path, recorder.Code, recorder.Body.String())
		}
	}
	// viewer 未分配该设备时不能操作；分配后可以。
	result, err := database.Exec(`INSERT INTO users (username, password_hash, role) VALUES ('viewer-1', 'x', 'viewer')`)
	if err != nil {
		t.Fatal(err)
	}
	viewerID, err := result.LastInsertId()
	if err != nil {
		t.Fatal(err)
	}
	viewer := localPowerTestRouter("viewer", strconv.FormatInt(viewerID, 10))
	recorder := callLocalPower(viewer, "/api/device/local-android/power-uuid/power", `{"action":"stop"}`, true)
	if recorder.Code != http.StatusForbidden {
		t.Fatalf("unassigned viewer status = %d: %s", recorder.Code, recorder.Body.String())
	}
	if _, err := database.Exec(`INSERT INTO user_devices (user_id, device_uuid) VALUES (?, ?)`, viewerID, "power-uuid"); err != nil {
		t.Fatal(err)
	}
	recorder = callLocalPower(viewer, "/api/device/local-android/power-uuid/power", `{"action":"stop"}`, true)
	if recorder.Code != http.StatusOK {
		t.Fatalf("assigned viewer status = %d: %s", recorder.Code, recorder.Body.String())
	}
	if received := stub.received(); len(received) != 1 {
		t.Fatalf("请求记录 = %q", received)
	}
}

func TestLocalPowerMissingDeviceAndUpstreamErrors(t *testing.T) {
	database := localAndroidTestDB(t)
	insertPowerDevice(t, database, "power-uuid", "127.0.0.1:5557")
	stub := startLocalAndroidStub(t, func(line string) string {
		switch {
		case strings.Contains(line, `"power":"stop"`):
			return `{"error":"实例正在串流或维护，请先退出串流后重试。"}` + "\n"
		default:
			return `{}` + "\n"
		}
	}, false)
	router := localPowerTestRouter("admin", "admin")
	recorder := callLocalPower(router, "/api/device/local-android/missing/power", `{"action":"stop"}`, true)
	if recorder.Code != http.StatusNotFound {
		t.Fatalf("missing device status = %d: %s", recorder.Code, recorder.Body.String())
	}
	recorder = callLocalPower(router, "/api/device/local-android/power-uuid/power", `{"action":"stop"}`, true)
	if recorder.Code != http.StatusBadGateway {
		t.Fatalf("upstream error status = %d: %s", recorder.Code, recorder.Body.String())
	}
	if message := localAndroidErrorMessage(t, recorder); !strings.Contains(message, "正在串流") {
		t.Fatalf("error = %q", message)
	}
	recorder = callLocalPower(router, "/api/device/local-android/power-uuid/auto-shutdown", `{"enabled":true}`, true)
	if recorder.Code != http.StatusBadGateway {
		t.Fatalf("unconfirmed status = %d: %s", recorder.Code, recorder.Body.String())
	}
	if message := localAndroidErrorMessage(t, recorder); !strings.Contains(message, "未确认") {
		t.Fatalf("error = %q", message)
	}
	if received := stub.received(); len(received) != 2 {
		t.Fatalf("请求记录 = %q", received)
	}
}

func TestLocalPowerRespectsRequestDeadline(t *testing.T) {
	database := localAndroidTestDB(t)
	insertPowerDevice(t, database, "power-uuid", "127.0.0.1:5557")
	startLocalAndroidStub(t, nil, true)
	router := localPowerTestRouter("admin", "admin")
	ctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
	defer cancel()
	request := httptest.NewRequest(http.MethodPost, "/api/device/local-android/power-uuid/power",
		strings.NewReader(`{"action":"start"}`)).WithContext(ctx)
	request.Header.Set("Origin", "http://example.com")
	recorder := httptest.NewRecorder()
	router.ServeHTTP(recorder, request)
	if recorder.Code != http.StatusBadGateway {
		t.Fatalf("status = %d: %s", recorder.Code, recorder.Body.String())
	}
	if message := localAndroidErrorMessage(t, recorder); !strings.Contains(message, "超时") {
		t.Fatalf("error = %q", message)
	}
}
