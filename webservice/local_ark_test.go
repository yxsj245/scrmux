package webservice

import (
	"bufio"
	"context"
	"database/sql"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"testing/fstest"
	"time"

	"scrmux/auth"
	"scrmux/config"
	"scrmux/consts"
	db "scrmux/database"

	"github.com/gin-gonic/gin"
)

type localAndroidStub struct {
	mu       sync.Mutex
	requests []string
	reply    func(string) string
	hold     bool
	done     chan struct{}
}

func startLocalAndroidStub(t *testing.T, reply func(string) string, hold bool) *localAndroidStub {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	stub := &localAndroidStub{reply: reply, hold: hold, done: make(chan struct{})}
	previousDial := localAndroidDial
	localAndroidDial = func(ctx context.Context, _ string) (net.Conn, error) {
		var dialer net.Dialer
		return dialer.DialContext(ctx, "tcp", listener.Addr().String())
	}
	t.Cleanup(func() {
		localAndroidDial = previousDial
		listener.Close()
		close(stub.done)
	})
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			go func() {
				defer conn.Close()
				line, err := bufio.NewReader(conn).ReadString('\n')
				if err != nil {
					return
				}
				stub.mu.Lock()
				stub.requests = append(stub.requests, line)
				reply := stub.reply
				hold := stub.hold
				stub.mu.Unlock()
				if hold {
					<-stub.done
					return
				}
				if reply != nil {
					_, _ = io.WriteString(conn, reply(line))
				}
			}()
		}
	}()
	t.Setenv("ARK_LOCAL_ANDROID", "test-local-android")
	return stub
}

func (s *localAndroidStub) received() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]string(nil), s.requests...)
}

func localAndroidTestRouter() *gin.Engine {
	gin.SetMode(gin.TestMode)
	router := gin.New()
	wm := &WebMaster{}
	router.GET("/api/device/local-android", wm.handleLocalAndroidList)
	router.POST("/api/device/local-android", wm.handleLocalAndroidAdd)
	return router
}

func localAndroidTestDB(t *testing.T) *sql.DB {
	t.Helper()
	database, err := db.InitDB(filepath.Join(t.TempDir(), "local-android.db"))
	if err != nil {
		t.Fatal(err)
	}
	previous := consts.DB
	consts.DB = database
	t.Cleanup(func() {
		consts.DB = previous
		database.Close()
	})
	return database
}

func callLocalAndroid(router http.Handler, method, body string) *httptest.ResponseRecorder {
	var request *http.Request
	if method == http.MethodGet {
		request = httptest.NewRequest(method, "/api/device/local-android", nil)
	} else {
		request = httptest.NewRequest(method, "/api/device/local-android", strings.NewReader(body))
		request.Header.Set("Content-Type", "application/json")
	}
	recorder := httptest.NewRecorder()
	router.ServeHTTP(recorder, request)
	return recorder
}

func localAndroidErrorMessage(t *testing.T, recorder *httptest.ResponseRecorder) string {
	t.Helper()
	var body struct {
		Error string `json:"error"`
	}
	if err := json.Unmarshal(recorder.Body.Bytes(), &body); err != nil {
		t.Fatalf("错误响应不是 JSON：%s", recorder.Body.String())
	}
	hasChinese := false
	for _, r := range body.Error {
		if r >= '\u4e00' && r <= '\u9fff' {
			hasChinese = true
			break
		}
	}
	if body.Error == "" || !hasChinese {
		t.Fatalf("错误响应应为中文 error：%s", recorder.Body.String())
	}
	return body.Error
}

func TestLocalAndroidListReturnsOriginalFields(t *testing.T) {
	stub := startLocalAndroidStub(t, func(string) string {
		return `{"devices":[{"name":"box-Android12","port":5557,"state":"running","registered":true},{"name":"box-Android13","port":5558,"state":"stopped","reason":"容器已停止","registered":false}]}` + "\n"
	}, false)
	router := localAndroidTestRouter()
	recorder := callLocalAndroid(router, http.MethodGet, "")
	if recorder.Code != http.StatusOK {
		t.Fatalf("GET status = %d: %s", recorder.Code, recorder.Body.String())
	}
	var body struct {
		Devices []map[string]any `json:"devices"`
	}
	if err := json.Unmarshal(recorder.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	if len(body.Devices) != 2 {
		t.Fatalf("devices = %s", recorder.Body.String())
	}
	first, second := body.Devices[0], body.Devices[1]
	if first["name"] != "box-Android12" || first["port"] != float64(5557) || first["state"] != "running" || first["registered"] != true {
		t.Fatalf("first device = %v", first)
	}
	if _, hasReason := first["reason"]; hasReason {
		t.Fatalf("空 reason 不应输出：%v", first)
	}
	if second["reason"] != "容器已停止" || second["registered"] != false || second["state"] != "stopped" {
		t.Fatalf("second device = %v", second)
	}
	if received := stub.received(); len(received) != 1 || received[0] != "{\"action\":\"list\"}\n" {
		t.Fatalf("list request = %q", received)
	}
}

func TestLocalAndroidAddRegistersManagedDevice(t *testing.T) {
	database := localAndroidTestDB(t)
	startLocalAndroidStub(t, func(line string) string {
		switch line {
		case "{\"action\":\"add\",\"name\":\"box-Android12\",\"port\":5557}\n":
			return `{"device":{"name":"box-Android12","port":5557,"state":"stopped","registered":true}}` + "\n"
		case "{\"action\":\"add\",\"name\":\"box-Android13\",\"port\":5558}\n":
			return `{"device":{"name":"box-Android13","port":5558,"state":"running","registered":true}}` + "\n"
		}
		return `{"error":"设备不存在，请重试"}` + "\n"
	}, false)
	router := localAndroidTestRouter()
	recorder := callLocalAndroid(router, http.MethodPost, `{"name":"box-Android12","port":5557}`)
	if recorder.Code != http.StatusOK || recorder.Body.String() != `{"device_id":"127.0.0.1:5557"}` {
		t.Fatalf("add status = %d body = %s", recorder.Code, recorder.Body.String())
	}
	records, err := db.QueryAllDevices(database)
	if err != nil || len(records) != 1 {
		t.Fatalf("records = %+v, error %v", records, err)
	}
	record := records[0]
	if record.DeviceType != consts.DEVICE_TYPE_ANDROID || record.DeviceID != "127.0.0.1:5557" ||
		record.DeviceDisplayName != "box-Android12" || record.DeviceIP != "127.0.0.1" || record.DevicePort != 5557 {
		t.Fatalf("registered record = %+v", record)
	}
	// 自定义名不能被后续添加覆盖；停机状态也照常登记，重复添加保持幂等。
	if err := db.UpdateDeviceDisplayNameByUUID(database, record.DeviceUUID, "我的安卓 12"); err != nil {
		t.Fatal(err)
	}
	recorder = callLocalAndroid(router, http.MethodPost, `{"name":"box-Android12","port":5557}`)
	if recorder.Code != http.StatusOK {
		t.Fatalf("repeat add status = %d body = %s", recorder.Code, recorder.Body.String())
	}
	recorder = callLocalAndroid(router, http.MethodPost, `{"name":"box-Android13","port":5558}`)
	if recorder.Code != http.StatusOK || recorder.Body.String() != `{"device_id":"127.0.0.1:5558"}` {
		t.Fatalf("second add status = %d body = %s", recorder.Code, recorder.Body.String())
	}
	records, err = db.QueryAllDevices(database)
	if err != nil || len(records) != 2 {
		t.Fatalf("records = %+v, error %v", records, err)
	}
	if records[0].DeviceUUID != record.DeviceUUID || records[0].DeviceDisplayName != "我的安卓 12" || records[0].DeviceID != "127.0.0.1:5557" {
		t.Fatalf("existing record changed: %+v", records[0])
	}
	if records[1].DeviceDisplayName != "box-Android13" || records[1].DeviceID != "127.0.0.1:5558" {
		t.Fatalf("new record = %+v", records[1])
	}
}

func TestLocalAndroidAddRejectsInvalidRequest(t *testing.T) {
	localAndroidTestDB(t)
	stub := startLocalAndroidStub(t, func(string) string {
		return `{"device":{"name":"ok-Android12","port":5557,"state":"running","registered":true}}` + "\n"
	}, false)
	router := localAndroidTestRouter()
	for _, body := range []string{
		"",
		"{",
		`{"name":"box-Android12"}`,
		`{"port":5557}`,
		`{"name":"","port":5557}`,
		`{"name":"bad name","port":5557}`,
		`{"name":"-bad","port":5557}`,
		`{"name":"a/b","port":5557}`,
		`{"name":"` + strings.Repeat("a", 65) + `","port":5557}`,
		`{"name":"ok","port":0}`,
		`{"name":"ok","port":-1}`,
		`{"name":"ok","port":65536}`,
		`{"name":"ok","port":"5557"}`,
		`{"name":"ok","port":5557.5}`,
		`{"name":"ok","port":5557,"action":"list"}`,
		`{"name":"ok","port":5557}{"name":"ok","port":5558}`,
	} {
		recorder := callLocalAndroid(router, http.MethodPost, body)
		if recorder.Code != http.StatusBadRequest {
			t.Fatalf("body %q status = %d: %s", body, recorder.Code, recorder.Body.String())
		}
		localAndroidErrorMessage(t, recorder)
	}
	if received := stub.received(); len(received) != 0 {
		t.Fatalf("无效请求不应发往管理服务：%q", received)
	}
}

func TestLocalAndroidAddRejectsMismatchedReply(t *testing.T) {
	database := localAndroidTestDB(t)
	startLocalAndroidStub(t, func(line string) string {
		var request struct {
			Name string `json:"name"`
			Port int    `json:"port"`
		}
		if err := json.Unmarshal([]byte(line), &request); err != nil {
			return `{"error":"请求无法解析"}`
		}
		switch request.Name {
		case "mismatch-name":
			return `{"device":{"name":"other","port":5557,"state":"running","registered":true}}` + "\n"
		case "mismatch-port":
			return `{"device":{"name":"mismatch-port","port":5559,"state":"running","registered":true}}` + "\n"
		case "not-registered":
			return `{"device":{"name":"not-registered","port":5557,"state":"running","registered":false}}` + "\n"
		case "no-device":
			return `{"device":null}` + "\n"
		case "upstream-error":
			return `{"error":"容器创建失败，请重试"}` + "\n"
		}
		return `{"device":{"name":"` + request.Name + `","port":5557,"state":"running","registered":true}}` + "\n"
	}, false)
	router := localAndroidTestRouter()
	cases := []struct {
		body, wantError string
	}{
		{`{"name":"mismatch-name","port":5557}`, "不一致"},
		{`{"name":"mismatch-port","port":5557}`, "不一致"},
		{`{"name":"not-registered","port":5557}`, "不一致"},
		{`{"name":"no-device","port":5557}`, "不一致"},
		{`{"name":"upstream-error","port":5557}`, "容器创建失败"},
	}
	for _, tc := range cases {
		recorder := callLocalAndroid(router, http.MethodPost, tc.body)
		if recorder.Code != http.StatusBadGateway {
			t.Fatalf("body %s status = %d: %s", tc.body, recorder.Code, recorder.Body.String())
		}
		if message := localAndroidErrorMessage(t, recorder); !strings.Contains(message, tc.wantError) {
			t.Fatalf("error = %q, want %q", message, tc.wantError)
		}
	}
	records, err := db.QueryAllDevices(database)
	if err != nil || len(records) != 0 {
		t.Fatalf("核对失败时不应登记设备：%+v, error %v", records, err)
	}
}

func TestLocalAndroidListErrors(t *testing.T) {
	t.Run("未配置", func(t *testing.T) {
		t.Setenv("ARK_LOCAL_ANDROID", "")
		recorder := callLocalAndroid(localAndroidTestRouter(), http.MethodGet, "")
		if recorder.Code != http.StatusBadGateway {
			t.Fatalf("status = %d: %s", recorder.Code, recorder.Body.String())
		}
		if message := localAndroidErrorMessage(t, recorder); !strings.Contains(message, "ARK_LOCAL_ANDROID") {
			t.Fatalf("error = %q", message)
		}
	})
	for name, reply := range map[string]string{
		"无效 JSON":    "not-json\n",
		"缺少 devices": "{}\n",
		"空响应":        "",
		"上游错误":       `{"error":"管理服务忙，请稍后重试"}` + "\n",
	} {
		t.Run(name, func(t *testing.T) {
			startLocalAndroidStub(t, func(string) string { return reply }, false)
			recorder := callLocalAndroid(localAndroidTestRouter(), http.MethodGet, "")
			if recorder.Code != http.StatusBadGateway {
				t.Fatalf("status = %d: %s", recorder.Code, recorder.Body.String())
			}
			localAndroidErrorMessage(t, recorder)
		})
	}
}

func TestLocalAndroidTimeout(t *testing.T) {
	startLocalAndroidStub(t, nil, true)
	ctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
	defer cancel()
	request := httptest.NewRequest(http.MethodGet, "/api/device/local-android", nil).WithContext(ctx)
	recorder := httptest.NewRecorder()
	start := time.Now()
	localAndroidTestRouter().ServeHTTP(recorder, request)
	if recorder.Code != http.StatusBadGateway {
		t.Fatalf("status = %d: %s", recorder.Code, recorder.Body.String())
	}
	if message := localAndroidErrorMessage(t, recorder); !strings.Contains(message, "超时") {
		t.Fatalf("error = %q", message)
	}
	if elapsed := time.Since(start); elapsed > 5*time.Second {
		t.Fatalf("超时响应耗时过长：%v", elapsed)
	}
}

func TestLocalAndroidRejectsOversizedReply(t *testing.T) {
	startLocalAndroidStub(t, func(string) string {
		return strings.Repeat("x", localAndroidMaxReply+1) + "\n"
	}, false)
	recorder := callLocalAndroid(localAndroidTestRouter(), http.MethodGet, "")
	if recorder.Code != http.StatusBadGateway {
		t.Fatalf("status = %d", recorder.Code)
	}
	if message := localAndroidErrorMessage(t, recorder); !strings.Contains(message, "过长") {
		t.Fatalf("error = %q", message)
	}
}

func TestLocalAndroidUnixSocket(t *testing.T) {
	socket := filepath.Join(t.TempDir(), "local.sock")
	listener, err := net.Listen("unix", socket)
	if err != nil {
		t.Skipf("当前环境不支持 Unix socket：%v", err)
	}
	t.Cleanup(func() { listener.Close() })
	requests := make(chan string, 1)
	go func() {
		conn, err := listener.Accept()
		if err != nil {
			return
		}
		defer conn.Close()
		line, err := bufio.NewReader(conn).ReadString('\n')
		if err != nil {
			return
		}
		requests <- line
		_, _ = io.WriteString(conn, `{"devices":[]}`+"\n")
	}()
	t.Setenv("ARK_LOCAL_ANDROID", socket)
	recorder := callLocalAndroid(localAndroidTestRouter(), http.MethodGet, "")
	if recorder.Code != http.StatusOK || recorder.Body.String() != `{"devices":[]}` {
		t.Fatalf("status = %d body = %s", recorder.Code, recorder.Body.String())
	}
	if line := <-requests; line != "{\"action\":\"list\"}\n" {
		t.Fatalf("unix socket request = %q", line)
	}
}

func TestLocalAndroidRequiresLoginAndHiddenInDemo(t *testing.T) {
	localAndroidTestDB(t)
	gin.SetMode(gin.TestMode)
	store := &config.Store{}
	store.Dummy(config.Config{DisableMCP: true, JWTSecret: "test-secret"})
	service := auth.NewService("test-secret")
	if err := service.SetupAdmin("admin", "old-password"); err != nil {
		t.Fatal(err)
	}
	token, err := service.Login("admin", "old-password")
	if err != nil {
		t.Fatal(err)
	}
	startLocalAndroidStub(t, func(string) string { return `{"devices":[]}` + "\n" }, false)

	previousDemo := consts.DEMO_MODE
	consts.DEMO_MODE = false
	defer func() { consts.DEMO_MODE = previousDemo }()
	staticFS := fstest.MapFS{"static/test.txt": &fstest.MapFile{Data: []byte("x")}}
	wm := New(store, staticFS)
	wm.setRouter()
	recorder := httptest.NewRecorder()
	wm.router.ServeHTTP(recorder, httptest.NewRequest(http.MethodGet, "/api/device/local-android", nil))
	if recorder.Code != http.StatusUnauthorized {
		t.Fatalf("未登录 status = %d: %s", recorder.Code, recorder.Body.String())
	}
	request := httptest.NewRequest(http.MethodGet, "/api/device/local-android", nil)
	request.AddCookie(&http.Cookie{Name: "auth_token", Value: token})
	recorder = httptest.NewRecorder()
	wm.router.ServeHTTP(recorder, request)
	if recorder.Code != http.StatusOK {
		t.Fatalf("已登录 status = %d: %s", recorder.Code, recorder.Body.String())
	}
	if recorder.Body.String() != `{"devices":[]}` {
		t.Fatalf("body = %s", recorder.Body.String())
	}

	consts.DEMO_MODE = true
	wmDemo := New(store, staticFS)
	wmDemo.setRouter()
	recorder = httptest.NewRecorder()
	wmDemo.router.ServeHTTP(recorder, httptest.NewRequest(http.MethodGet, "/api/device/local-android", nil))
	if recorder.Code != http.StatusNotFound {
		t.Fatalf("演示模式 status = %d: %s", recorder.Code, recorder.Body.String())
	}
	recorder = httptest.NewRecorder()
	wmDemo.router.ServeHTTP(recorder, httptest.NewRequest(http.MethodPost, "/api/device/local-android", strings.NewReader(`{"name":"box-Android12","port":5557}`)))
	if recorder.Code != http.StatusNotFound {
		t.Fatalf("演示模式 POST status = %d: %s", recorder.Code, recorder.Body.String())
	}
}
