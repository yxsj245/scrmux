package webservice

import (
	"bufio"
	"bytes"
	"context"
	"database/sql"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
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

type localMosaicStub struct {
	mu       sync.Mutex
	requests []string
}

func (s *localMosaicStub) add(line string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.requests = append(s.requests, line)
}

func (s *localMosaicStub) received() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]string(nil), s.requests...)
}

func startLocalMosaicStub(t *testing.T, handler func(net.Conn, string)) *localMosaicStub {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	stub := &localMosaicStub{}
	previousDial := localMosaicDial
	localMosaicDial = func(ctx context.Context, _ string) (net.Conn, error) {
		var dialer net.Dialer
		return dialer.DialContext(ctx, "tcp", listener.Addr().String())
	}
	t.Cleanup(func() {
		localMosaicDial = previousDial
		listener.Close()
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
				stub.add(line)
				if handler != nil {
					handler(conn, line)
				}
			}()
		}
	}()
	t.Setenv("ARK_MOSAIC", "test-mosaic")
	return stub
}

func localMosaicTestRouter() *gin.Engine {
	gin.SetMode(gin.TestMode)
	router := gin.New()
	wm := &WebMaster{}
	router.POST("/api/device/local-android/mosaic", wm.handleLocalMosaic)
	return router
}

func callLocalMosaic(router http.Handler, body string) *httptest.ResponseRecorder {
	request := httptest.NewRequest(http.MethodPost, "/api/device/local-android/mosaic", strings.NewReader(body))
	request.Header.Set("Content-Type", "application/json")
	recorder := httptest.NewRecorder()
	router.ServeHTTP(recorder, request)
	return recorder
}

func setupLocalMosaicDevices(t *testing.T, managedPorts, registeredPorts []int) *sql.DB {
	t.Helper()
	database := localAndroidTestDB(t)
	var manifest strings.Builder
	for i, port := range managedPorts {
		fmt.Fprintf(&manifest, "%d box-Android%d\n", port, i+12)
	}
	path := filepath.Join(t.TempDir(), "devices.list")
	if err := os.WriteFile(path, []byte(manifest.String()), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("ARK_LOCAL_DEVICES", path)
	for _, port := range registeredPorts {
		err := db.InsertDevice(database, db.DeviceInfo{
			DeviceUUID:        fmt.Sprintf("mosaic-uuid-%d", port),
			DeviceType:        consts.DEVICE_TYPE_ANDROID,
			DeviceID:          fmt.Sprintf("127.0.0.1:%d", port),
			DeviceDisplayName: fmt.Sprintf("本机安卓 %d", port),
			DeviceIP:          "127.0.0.1",
			DevicePort:        port,
		})
		if err != nil {
			t.Fatal(err)
		}
	}
	return database
}

func localMosaicFrame(payload []byte) []byte {
	frame := make([]byte, 4+len(payload))
	binary.BigEndian.PutUint32(frame[:4], uint32(len(payload)))
	copy(frame[4:], payload)
	return frame
}

func TestLocalMosaicRejectsInvalidRequest(t *testing.T) {
	stub := startLocalMosaicStub(t, nil)
	router := localMosaicTestRouter()
	tooMany := make([]int, 17)
	for i := range tooMany {
		tooMany[i] = 5557 + i
	}
	tooManyJSON, _ := json.Marshal(map[string]any{"ports": tooMany})
	for _, body := range []string{
		"",
		"{",
		"{}",
		`{"ports":[]}`,
		`{"ports":[5557]}`,
		string(tooManyJSON),
		`{"ports":[5557,5557]}`,
		`{"ports":[5557,"5558"]}`,
		`{"ports":[5557,5558.5]}`,
		`{"ports":[5557,null]}`,
		`{"ports":[0,5557]}`,
		`{"ports":[5557,65536]}`,
		`{"ports":null}`,
		`{"ports":[5557,5558],"action":"list"}`,
		`{"ports":[5557,5558]}{"ports":[5559,5560]}`,
		`{"ports":[5557,5558]`,
	} {
		recorder := callLocalMosaic(router, body)
		if recorder.Code != http.StatusBadRequest {
			t.Fatalf("body %q status = %d: %s", body, recorder.Code, recorder.Body.String())
		}
		localAndroidErrorMessage(t, recorder)
	}
	if received := stub.received(); len(received) != 0 {
		t.Fatalf("无效请求不应发往板端：%q", received)
	}
}

func TestLocalMosaicRequiresManagedAndRegistered(t *testing.T) {
	stub := startLocalMosaicStub(t, nil)
	router := localMosaicTestRouter()

	t.Run("未在受管清单", func(t *testing.T) {
		setupLocalMosaicDevices(t, []int{5557, 5558}, []int{5557, 5559})
		recorder := callLocalMosaic(router, `{"ports":[5557,5559]}`)
		if recorder.Code != http.StatusForbidden {
			t.Fatalf("status = %d: %s", recorder.Code, recorder.Body.String())
		}
		if message := localAndroidErrorMessage(t, recorder); !strings.Contains(message, "5559") || !strings.Contains(message, "受管清单") {
			t.Fatalf("error = %q", message)
		}
	})
	t.Run("未在面板登记", func(t *testing.T) {
		setupLocalMosaicDevices(t, []int{5557, 5558}, []int{5557})
		recorder := callLocalMosaic(router, `{"ports":[5557,5558]}`)
		if recorder.Code != http.StatusForbidden {
			t.Fatalf("status = %d: %s", recorder.Code, recorder.Body.String())
		}
		if message := localAndroidErrorMessage(t, recorder); !strings.Contains(message, "5558") || !strings.Contains(message, "登记") {
			t.Fatalf("error = %q", message)
		}
	})
	t.Run("地址端口相同但 DeviceID 不匹配", func(t *testing.T) {
		database := setupLocalMosaicDevices(t, []int{5557, 5558}, []int{5557})
		err := db.InsertDevice(database, db.DeviceInfo{
			DeviceUUID:        "mosaic-uuid-other-5558",
			DeviceType:        consts.DEVICE_TYPE_ANDROID,
			DeviceID:          "other:5558",
			DeviceDisplayName: "错误登记",
			DeviceIP:          "127.0.0.1",
			DevicePort:        5558,
		})
		if err != nil {
			t.Fatal(err)
		}
		recorder := callLocalMosaic(router, `{"ports":[5557,5558]}`)
		if recorder.Code != http.StatusForbidden {
			t.Fatalf("status = %d: %s", recorder.Code, recorder.Body.String())
		}
		if message := localAndroidErrorMessage(t, recorder); !strings.Contains(message, "5558") {
			t.Fatalf("error = %q", message)
		}
	})
	t.Run("未配置受管清单", func(t *testing.T) {
		localAndroidTestDB(t)
		t.Setenv("ARK_LOCAL_DEVICES", "")
		recorder := callLocalMosaic(router, `{"ports":[5557,5558]}`)
		if recorder.Code != http.StatusBadGateway {
			t.Fatalf("status = %d: %s", recorder.Code, recorder.Body.String())
		}
		if message := localAndroidErrorMessage(t, recorder); !strings.Contains(message, "ARK_LOCAL_DEVICES") {
			t.Fatalf("error = %q", message)
		}
	})
	t.Run("未配置拼屏接口", func(t *testing.T) {
		setupLocalMosaicDevices(t, []int{5557, 5558}, []int{5557, 5558})
		t.Setenv("ARK_MOSAIC", "")
		recorder := callLocalMosaic(router, `{"ports":[5557,5558]}`)
		if recorder.Code != http.StatusBadGateway {
			t.Fatalf("status = %d: %s", recorder.Code, recorder.Body.String())
		}
		if message := localAndroidErrorMessage(t, recorder); !strings.Contains(message, "ARK_MOSAIC") {
			t.Fatalf("error = %q", message)
		}
	})
	if received := stub.received(); len(received) != 0 {
		t.Fatalf("拒绝的请求不应发往板端：%q", received)
	}
}

func TestLocalMosaicStreamsFramesAndErrorTail(t *testing.T) {
	setupLocalMosaicDevices(t, []int{5557, 5558}, []int{5557, 5558})
	frame1 := localMosaicFrame([]byte{0, 0, 0, 1, 0x65, 1, 2, 3})
	frame2 := localMosaicFrame([]byte{0, 0, 1, 0x41, 9, 8, 7})
	errorTail := append(make([]byte, 4), []byte("采集器停止，请重试\n")...)
	expected := append(append(append([]byte(nil), frame1...), frame2...), errorTail...)
	stub := startLocalMosaicStub(t, func(conn net.Conn, _ string) {
		_, _ = conn.Write(append([]byte("OK\n"), expected...))
	})
	recorder := callLocalMosaic(localMosaicTestRouter(), `{"ports":[5557,5558]}`)
	if recorder.Code != http.StatusOK {
		t.Fatalf("status = %d: %s", recorder.Code, recorder.Body.String())
	}
	if got := recorder.Header().Get("Content-Type"); got != "application/octet-stream" {
		t.Fatalf("Content-Type = %q", got)
	}
	if got := recorder.Header().Get("Cache-Control"); !strings.Contains(got, "no-store") {
		t.Fatalf("Cache-Control = %q", got)
	}
	if got := recorder.Header().Get("X-Accel-Buffering"); got != "no" {
		t.Fatalf("X-Accel-Buffering = %q", got)
	}
	if got := recorder.Header().Get("Pragma"); got != "no-cache" {
		t.Fatalf("Pragma = %q", got)
	}
	if !recorder.Flushed {
		t.Fatal("流式响应应调用 flush")
	}
	if !bytes.Equal(recorder.Body.Bytes(), expected) {
		t.Fatalf("body = %x，want %x", recorder.Body.Bytes(), expected)
	}
	if received := stub.received(); len(received) != 1 || received[0] != "{\"ports\":[5557,5558]}\n" {
		t.Fatalf("板端请求 = %q", received)
	}
}

func TestLocalMosaicUpstreamErrors(t *testing.T) {
	setupLocalMosaicDevices(t, []int{5557, 5558}, []int{5557, 5558})
	for name, reply := range map[string]string{
		"板端错误":    "ERR 端口 5557 正在被其他拼屏占用\n",
		"响应过长":    strings.Repeat("x", 5000) + "\n",
		"响应无效":    "HELLO\n",
		"空响应":     "",
		"只有换行":    "\n",
		"错误行后无换行": "ERR 板端已停止",
	} {
		t.Run(name, func(t *testing.T) {
			startLocalMosaicStub(t, func(conn net.Conn, _ string) {
				if reply != "" {
					_, _ = io.WriteString(conn, reply)
				}
			})
			recorder := callLocalMosaic(localMosaicTestRouter(), `{"ports":[5557,5558]}`)
			if recorder.Code != http.StatusBadGateway {
				t.Fatalf("status = %d: %s", recorder.Code, recorder.Body.String())
			}
			message := localAndroidErrorMessage(t, recorder)
			if name == "板端错误" && message != "端口 5557 正在被其他拼屏占用" {
				t.Fatalf("error = %q", message)
			}
		})
	}
}

func TestLocalMosaicRequiresLoginAndHiddenInDemo(t *testing.T) {
	setupLocalMosaicDevices(t, []int{5557, 5558}, []int{5557, 5558})
	frame := localMosaicFrame([]byte{0, 0, 0, 1, 0x65, 4, 5, 6})
	startLocalMosaicStub(t, func(conn net.Conn, _ string) {
		_, _ = conn.Write(append([]byte("OK\n"), frame...))
	})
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
	previousDemo := consts.DEMO_MODE
	consts.DEMO_MODE = false
	defer func() { consts.DEMO_MODE = previousDemo }()
	staticFS := fstest.MapFS{"static/test.txt": &fstest.MapFile{Data: []byte("x")}}
	wm := New(store, staticFS)
	wm.setRouter()

	recorder := httptest.NewRecorder()
	wm.router.ServeHTTP(recorder, httptest.NewRequest(http.MethodPost, "/api/device/local-android/mosaic", strings.NewReader(`{"ports":[5557,5558]}`)))
	if recorder.Code != http.StatusUnauthorized {
		t.Fatalf("未登录 status = %d: %s", recorder.Code, recorder.Body.String())
	}
	request := httptest.NewRequest(http.MethodPost, "/api/device/local-android/mosaic", strings.NewReader(`{"ports":[5557,5558]}`))
	request.Header.Set("Content-Type", "application/json")
	request.AddCookie(&http.Cookie{Name: "auth_token", Value: token})
	recorder = httptest.NewRecorder()
	wm.router.ServeHTTP(recorder, request)
	if recorder.Code != http.StatusOK || !bytes.Equal(recorder.Body.Bytes(), frame) {
		t.Fatalf("已登录 status = %d body = %x", recorder.Code, recorder.Body.Bytes())
	}

	consts.DEMO_MODE = true
	wmDemo := New(store, staticFS)
	wmDemo.setRouter()
	recorder = httptest.NewRecorder()
	wmDemo.router.ServeHTTP(recorder, httptest.NewRequest(http.MethodPost, "/api/device/local-android/mosaic", strings.NewReader(`{"ports":[5557,5558]}`)))
	if recorder.Code != http.StatusNotFound {
		t.Fatalf("演示模式 status = %d: %s", recorder.Code, recorder.Body.String())
	}
}

func TestLocalMosaicClosesUpstreamOnClientCancel(t *testing.T) {
	setupLocalMosaicDevices(t, []int{5557, 5558}, []int{5557, 5558})
	okSent := make(chan struct{})
	upstreamClosed := make(chan struct{})
	startLocalMosaicStub(t, func(conn net.Conn, _ string) {
		_, _ = io.WriteString(conn, "OK\n")
		close(okSent)
		_, _ = conn.Read(make([]byte, 1))
		close(upstreamClosed)
	})
	ctx, cancel := context.WithCancel(context.Background())
	request := httptest.NewRequest(http.MethodPost, "/api/device/local-android/mosaic", strings.NewReader(`{"ports":[5557,5558]}`)).WithContext(ctx)
	request.Header.Set("Content-Type", "application/json")
	done := make(chan struct{})
	go func() {
		defer close(done)
		localMosaicTestRouter().ServeHTTP(httptest.NewRecorder(), request)
	}()
	select {
	case <-okSent:
	case <-time.After(3 * time.Second):
		t.Fatal("等待板端回包超时")
	}
	cancel()
	select {
	case <-done:
	case <-time.After(3 * time.Second):
		t.Fatal("客户端取消后处理函数未返回")
	}
	select {
	case <-upstreamClosed:
	case <-time.After(3 * time.Second):
		t.Fatal("客户端取消后未关闭板端连接")
	}
}

func TestLocalMosaicClosesUpstreamOnWriteFailure(t *testing.T) {
	setupLocalMosaicDevices(t, []int{5557, 5558}, []int{5557, 5558})
	upstreamClosed := make(chan struct{})
	startLocalMosaicStub(t, func(conn net.Conn, _ string) {
		_, _ = conn.Write(append([]byte("OK\n"), localMosaicFrame([]byte{1, 2, 3})...))
		_, _ = conn.Read(make([]byte, 1))
		close(upstreamClosed)
	})
	writer := &failingMosaicWriter{header: make(http.Header)}
	c, _ := gin.CreateTestContext(writer)
	c.Request = httptest.NewRequest(http.MethodPost, "/api/device/local-android/mosaic", strings.NewReader(`{"ports":[5557,5558]}`))
	(&WebMaster{}).handleLocalMosaic(c)
	select {
	case <-upstreamClosed:
	case <-time.After(3 * time.Second):
		t.Fatal("客户端写失败后未关闭板端连接")
	}
}

func TestLocalMosaicReadTimeoutClosesUpstream(t *testing.T) {
	setupLocalMosaicDevices(t, []int{5557, 5558}, []int{5557, 5558})
	previousTimeout := localMosaicFrameTimeout
	localMosaicFrameTimeout = 150 * time.Millisecond
	t.Cleanup(func() { localMosaicFrameTimeout = previousTimeout })
	upstreamClosed := make(chan struct{})
	startLocalMosaicStub(t, func(conn net.Conn, _ string) {
		_, _ = io.WriteString(conn, "OK\n")
		_, _ = conn.Read(make([]byte, 1))
		close(upstreamClosed)
	})
	start := time.Now()
	recorder := callLocalMosaic(localMosaicTestRouter(), `{"ports":[5557,5558]}`)
	if recorder.Code != http.StatusOK {
		t.Fatalf("status = %d: %s", recorder.Code, recorder.Body.String())
	}
	if elapsed := time.Since(start); elapsed > 3*time.Second {
		t.Fatalf("读取超时响应耗时过长：%v", elapsed)
	}
	select {
	case <-upstreamClosed:
	case <-time.After(3 * time.Second):
		t.Fatal("读取超时后未关闭板端连接")
	}
}

type failingMosaicWriter struct {
	header http.Header
	code   int
}

func (w *failingMosaicWriter) Header() http.Header  { return w.header }
func (w *failingMosaicWriter) WriteHeader(code int) { w.code = code }
func (w *failingMosaicWriter) Flush()               {}
func (w *failingMosaicWriter) Write([]byte) (int, error) {
	return 0, errors.New("客户端写入失败")
}
