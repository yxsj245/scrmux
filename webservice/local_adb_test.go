package webservice

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"scrmux/consts"
	db "scrmux/database"

	"github.com/gin-gonic/gin"
)

const adbTestListenIP = "192.0.2.10"

type adbTestUpstream struct {
	listener net.Listener
	port     int
	accepts  atomic.Int32
	active   atomic.Int32
}

func startADBTestUpstream(t *testing.T) *adbTestUpstream {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	upstream := &adbTestUpstream{listener: listener, port: listener.Addr().(*net.TCPAddr).Port}
	t.Cleanup(func() { _ = listener.Close() })
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			upstream.accepts.Add(1)
			upstream.active.Add(1)
			go func() {
				defer upstream.active.Add(-1)
				defer conn.Close()
				_, _ = io.Copy(conn, conn)
			}()
		}
	}()
	return upstream
}

type adbTestEnv struct {
	t        *testing.T
	wm       *WebMaster
	router   *gin.Engine
	device   db.DeviceInfo
	port     int
	upstream *adbTestUpstream
	stub     *localAndroidStub
}

func adbTestRuntimeReply(name string, port int, state string, registered bool, reason string) string {
	device := map[string]any{"name": name, "port": port, "state": state, "registered": registered}
	if reason != "" {
		device["reason"] = reason
	}
	body, _ := json.Marshal(map[string]any{"devices": []any{device}})
	return string(body) + "\n"
}

func newADBTestEnv(t *testing.T) *adbTestEnv {
	t.Helper()
	localAndroidTestDB(t)
	upstream := startADBTestUpstream(t)
	name := "box-Android12"
	port := upstream.port
	stub := startLocalAndroidStub(t, func(string) string {
		return adbTestRuntimeReply(name, port, "running", true, "")
	}, false)
	t.Setenv("ADB_SERVER_SOCKET", "")
	t.Setenv("ANDROID_ADB_SERVER_PORT", "")
	t.Setenv("ARK_ADB_LISTEN_IP", adbTestListenIP)
	t.Setenv("ARK_ADB_TRUSTED_PROXY_IP", "")
	listPath := filepath.Join(t.TempDir(), "devices.list")
	if err := os.WriteFile(listPath, []byte(fmt.Sprintf("%d %s\n", port, name)), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("ARK_LOCAL_DEVICES", listPath)

	previousLocalIPs := localADBLocalIPs
	localADBLocalIPs = func() ([]netip.Addr, error) {
		return []netip.Addr{netip.MustParseAddr(adbTestListenIP)}, nil
	}
	t.Cleanup(func() { localADBLocalIPs = previousLocalIPs })
	previousListen := localADBListen
	// 隔离测试只绑定回环随机端口，不接触真实网卡或公网。
	localADBListen = func(netip.Addr, int) (net.Listener, error) {
		return net.Listen("tcp", "127.0.0.1:0")
	}
	t.Cleanup(func() { localADBListen = previousListen })

	gin.SetMode(gin.TestMode)
	wm := &WebMaster{}
	router := gin.New()
	router.GET("/api/device/local-android/:uuid/adb", wm.handleLocalADBStatus)
	router.PUT("/api/device/local-android/:uuid/adb", wm.handleSetLocalADB)
	t.Cleanup(func() { wm.stopAllLocalADB() })

	device := db.DeviceInfo{
		DeviceUUID:        "local-adb-test-device",
		DeviceType:        consts.DEVICE_TYPE_ANDROID,
		DeviceID:          fmt.Sprintf("127.0.0.1:%d", port),
		DeviceDisplayName: name,
		DeviceIP:          "127.0.0.1",
		DevicePort:        port,
	}
	if err := db.InsertDevice(consts.DB, device); err != nil {
		t.Fatal(err)
	}
	return &adbTestEnv{t: t, wm: wm, router: router, device: device, port: port, upstream: upstream, stub: stub}
}

func (e *adbTestEnv) doFor(uuid, method, body string) *httptest.ResponseRecorder {
	e.t.Helper()
	var reader io.Reader
	if body != "" {
		reader = strings.NewReader(body)
	}
	req := httptest.NewRequest(method, "/api/device/local-android/"+uuid+"/adb", reader)
	if body != "" {
		req.Header.Set("Content-Type", "application/json")
	}
	rec := httptest.NewRecorder()
	e.router.ServeHTTP(rec, req)
	return rec
}

func (e *adbTestEnv) do(method, body string) *httptest.ResponseRecorder {
	return e.doFor(e.device.DeviceUUID, method, body)
}

func (e *adbTestEnv) enable(ips ...string) *httptest.ResponseRecorder {
	if ips == nil {
		ips = []string{}
	}
	body, err := json.Marshal(map[string]any{"enabled": true, "ips": ips})
	if err != nil {
		e.t.Fatal(err)
	}
	return e.do(http.MethodPut, string(body))
}

func (e *adbTestEnv) disable() *httptest.ResponseRecorder {
	return e.do(http.MethodPut, `{"enabled":false}`)
}

func adbTestStatus(t *testing.T, rec *httptest.ResponseRecorder) localADBStatus {
	t.Helper()
	if rec.Code != http.StatusOK {
		t.Fatalf("期望 200，实际 %d：%s", rec.Code, rec.Body.String())
	}
	var status localADBStatus
	if err := json.Unmarshal(rec.Body.Bytes(), &status); err != nil {
		t.Fatalf("响应不是有效 JSON：%v；%s", err, rec.Body.String())
	}
	return status
}

func (e *adbTestEnv) hasSession() bool {
	e.wm.localADB.mu.Lock()
	defer e.wm.localADB.mu.Unlock()
	_, ok := e.wm.localADB.sessions[e.device.DeviceUUID]
	return ok
}

func (e *adbTestEnv) listenAddr() string {
	e.t.Helper()
	e.wm.localADB.mu.Lock()
	session := e.wm.localADB.sessions[e.device.DeviceUUID]
	e.wm.localADB.mu.Unlock()
	if session == nil {
		e.t.Fatal("ADB 会话尚未建立")
	}
	return session.listener.Addr().String()
}

func (e *adbTestEnv) setRuntime(name, state string, registered bool, reason string) {
	e.stub.mu.Lock()
	e.stub.reply = func(string) string { return adbTestRuntimeReply(name, e.port, state, registered, reason) }
	e.stub.mu.Unlock()
}

func (e *adbTestEnv) setRuntimeError(message string) {
	e.stub.mu.Lock()
	e.stub.reply = func(string) string {
		body, _ := json.Marshal(map[string]string{"error": message})
		return string(body) + "\n"
	}
	e.stub.mu.Unlock()
}

func (e *adbTestEnv) dial(addr string) net.Conn {
	e.t.Helper()
	conn, err := net.DialTimeout("tcp", addr, 2*time.Second)
	if err != nil {
		e.t.Fatalf("连接测试监听 %s 失败：%v", addr, err)
	}
	return conn
}

func adbTestSend(t *testing.T, conn net.Conn, write, expect []byte) {
	t.Helper()
	if err := conn.SetDeadline(time.Now().Add(5 * time.Second)); err != nil {
		t.Fatal(err)
	}
	if _, err := conn.Write(write); err != nil {
		t.Fatalf("写入转发连接失败：%v", err)
	}
	reply := make([]byte, len(expect))
	if _, err := io.ReadFull(conn, reply); err != nil {
		t.Fatalf("读取转发回显失败：%v", err)
	}
	if !bytes.Equal(reply, expect) {
		t.Fatalf("转发回显 = %q，期望 %q", reply, expect)
	}
	if err := conn.SetDeadline(time.Time{}); err != nil {
		t.Fatal(err)
	}
}

func adbTestExpectClosed(t *testing.T, conn net.Conn) {
	t.Helper()
	if err := conn.SetReadDeadline(time.Now().Add(3 * time.Second)); err != nil {
		t.Fatal(err)
	}
	var buf [1]byte
	n, err := conn.Read(buf[:])
	if err == nil || n > 0 {
		t.Fatalf("连接仍可读取数据，期望已关闭")
	}
	var netErr net.Error
	if errors.As(err, &netErr) && netErr.Timeout() {
		t.Fatal("等待连接关闭超时")
	}
}

func adbTestWaitFor(t *testing.T, timeout time.Duration, condition func() bool, message string) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if condition() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal(message)
}

func adbTestProxyHeader(familyProtocol, command byte, src, dst netip.Addr, tlvs []byte) []byte {
	var body []byte
	if src.Is4() {
		src4, dst4 := src.As4(), dst.As4()
		body = append(body, src4[:]...)
		body = append(body, dst4[:]...)
	} else {
		src16, dst16 := src.As16(), dst.As16()
		body = append(body, src16[:]...)
		body = append(body, dst16[:]...)
	}
	body = binary.BigEndian.AppendUint16(body, 40000)
	body = binary.BigEndian.AppendUint16(body, 5555)
	body = append(body, tlvs...)
	head := make([]byte, 16)
	copy(head, "\r\n\r\n\x00\r\nQUIT\n")
	head[12] = command
	head[13] = familyProtocol
	binary.BigEndian.PutUint16(head[14:], uint16(len(body)))
	return append(head, body...)
}

func adbTestTLV(typ byte, value []byte) []byte {
	tlv := []byte{typ, 0, 0}
	binary.BigEndian.PutUint16(tlv[1:], uint16(len(value)))
	return append(tlv, value...)
}

func TestLocalADBStatusDefaultsOff(t *testing.T) {
	env := newADBTestEnv(t)
	rec := env.do(http.MethodGet, "")
	status := adbTestStatus(t, rec)
	if status.Enabled || len(status.IPs) != 0 || status.IPs == nil || status.Port != env.port {
		t.Fatalf("默认状态 = %+v，期望关闭、空数组、端口 %d", status, env.port)
	}
	if env.hasSession() {
		t.Fatal("默认不应创建 ADB 监听")
	}
	if env.upstream.accepts.Load() != 0 {
		t.Fatal("默认不应连接设备")
	}
	if got := env.stub.received(); len(got) != 0 {
		t.Fatalf("状态查询不应访问运行时清单：%v", got)
	}
}

func TestLocalADBRequiresExactWhitelist(t *testing.T) {
	env := newADBTestEnv(t)
	cases := []string{
		`{"enabled":true,"ips":[]}`,
		`{"enabled":true}`,
		`{"enabled":true,"ips":[""]}`,
		`{"enabled":true,"ips":["198.51.100.0/24"]}`,
		`{"enabled":true,"ips":["198.51.100.7:5555"]}`,
		`{"enabled":true,"ips":["0.0.0.0"]}`,
		`{"enabled":true,"ips":["::"]}`,
		`{"enabled":true,"ips":["224.0.0.1"]}`,
		`{"enabled":true,"ips":["ff02::1"]}`,
		`{"enabled":true,"ips":["255.255.255.255"]}`,
		`{"enabled":true,"ips":["example.com"]}`,
		`{"enabled":true,"ips":["fe80::1%eth0"]}`,
		`{"enabled":true,"ips":["127.0.0.1"],"extra":1}`,
		`{"ips":["127.0.0.1"]}`,
	}
	for _, body := range cases {
		rec := env.do(http.MethodPut, body)
		if rec.Code != http.StatusBadRequest {
			t.Fatalf("请求 %s 期望 400，实际 %d：%s", body, rec.Code, rec.Body.String())
		}
		localAndroidErrorMessage(t, rec)
	}
	for _, body := range []string{`{`, `{"enabled":"yes"}`} {
		rec := env.do(http.MethodPut, body)
		if rec.Code != http.StatusBadRequest {
			t.Fatalf("畸形请求 %s 期望 400，实际 %d：%s", body, rec.Code, rec.Body.String())
		}
	}
	if env.hasSession() || env.upstream.accepts.Load() != 0 {
		t.Fatal("无效白名单不应创建监听或连接设备")
	}
}

func TestLocalADBNormalizesWhitelist(t *testing.T) {
	env := newADBTestEnv(t)
	rec := env.enable("198.51.100.7", "::ffff:198.51.100.7", " 198.51.100.7 ", "2001:db8::1", "2001:0db8:0:0:0:0:0:1")
	status := adbTestStatus(t, rec)
	if !status.Enabled || status.IPs == nil || len(status.IPs) != 2 ||
		status.IPs[0] != "198.51.100.7" || status.IPs[1] != "2001:db8::1" || status.Port != env.port {
		t.Fatalf("规范化状态 = %+v", status)
	}
	got := adbTestStatus(t, env.do(http.MethodGet, ""))
	if !got.Enabled || len(got.IPs) != 2 || got.IPs[0] != "198.51.100.7" || got.IPs[1] != "2001:db8::1" {
		t.Fatalf("GET 状态 = %+v", got)
	}
}

func TestLocalADBRejectsOrdinaryAndUnmanagedDevices(t *testing.T) {
	env := newADBTestEnv(t)
	body := `{"enabled":true,"ips":["127.0.0.1"]}`
	t.Run("普通局域网安卓", func(t *testing.T) {
		other := db.DeviceInfo{DeviceUUID: "ordinary-android", DeviceType: consts.DEVICE_TYPE_ANDROID, DeviceID: "192.168.1.50:5555", DeviceIP: "192.168.1.50", DevicePort: 5555, DeviceDisplayName: "LAN Phone"}
		if err := db.InsertDevice(consts.DB, other); err != nil {
			t.Fatal(err)
		}
		if rec := env.doFor(other.DeviceUUID, http.MethodGet, ""); rec.Code != http.StatusNotFound {
			t.Fatalf("普通安卓 GET 期望 404，实际 %d：%s", rec.Code, rec.Body.String())
		}
		if rec := env.doFor(other.DeviceUUID, http.MethodPut, body); rec.Code != http.StatusNotFound {
			t.Fatalf("普通安卓 PUT 期望 404，实际 %d：%s", rec.Code, rec.Body.String())
		}
	})
	t.Run("非安卓设备", func(t *testing.T) {
		other := db.DeviceInfo{DeviceUUID: "linux-device", DeviceType: consts.DEVICE_TYPE_LINUX, DeviceID: "linux-device-id", DeviceIP: "192.168.1.51", DevicePort: 5900, DeviceDisplayName: "Linux"}
		if err := db.InsertDevice(consts.DB, other); err != nil {
			t.Fatal(err)
		}
		if rec := env.doFor(other.DeviceUUID, http.MethodPut, body); rec.Code != http.StatusNotFound {
			t.Fatalf("非安卓设备 PUT 期望 404，实际 %d：%s", rec.Code, rec.Body.String())
		}
	})
	t.Run("本机形状但未在受管清单", func(t *testing.T) {
		other := db.DeviceInfo{DeviceUUID: "unmanaged-local", DeviceType: consts.DEVICE_TYPE_ANDROID, DeviceID: "127.0.0.1:5599", DeviceIP: "127.0.0.1", DevicePort: 5599, DeviceDisplayName: "box-Android99"}
		if err := db.InsertDevice(consts.DB, other); err != nil {
			t.Fatal(err)
		}
		rec := env.doFor(other.DeviceUUID, http.MethodPut, body)
		if rec.Code != http.StatusForbidden {
			t.Fatalf("未受管设备 PUT 期望 403，实际 %d：%s", rec.Code, rec.Body.String())
		}
		if message := localAndroidErrorMessage(t, rec); !strings.Contains(message, "受管清单") {
			t.Fatalf("错误信息应说明受管清单：%s", message)
		}
	})
	t.Run("运行时未登记", func(t *testing.T) {
		e := newADBTestEnv(t)
		e.setRuntime("box-Android12", "running", false, "")
		rec := e.enable("127.0.0.1")
		if rec.Code != http.StatusForbidden {
			t.Fatalf("未登记设备 PUT 期望 403，实际 %d：%s", rec.Code, rec.Body.String())
		}
		if e.hasSession() {
			t.Fatal("核对失败不应留下监听")
		}
	})
	t.Run("运行时校验未通过", func(t *testing.T) {
		e := newADBTestEnv(t)
		e.setRuntime("box-Android12", "running", true, "运行时或数据挂载与实例配置不符")
		rec := e.enable("127.0.0.1")
		if rec.Code != http.StatusForbidden {
			t.Fatalf("Reason 非空 PUT 期望 403，实际 %d：%s", rec.Code, rec.Body.String())
		}
		if message := localAndroidErrorMessage(t, rec); !strings.Contains(message, "挂载") {
			t.Fatalf("错误信息应包含运行时 Reason：%s", message)
		}
		if e.hasSession() {
			t.Fatal("Reason 非空不应留下监听")
		}
	})
	t.Run("运行时服务错误", func(t *testing.T) {
		e := newADBTestEnv(t)
		e.setRuntimeError("正在核对其他实例，请稍后重试。")
		rec := e.enable("127.0.0.1")
		if rec.Code != http.StatusBadGateway {
			t.Fatalf("运行时错误 PUT 期望 502，实际 %d：%s", rec.Code, rec.Body.String())
		}
		if message := localAndroidErrorMessage(t, rec); !strings.Contains(message, "核对") {
			t.Fatalf("错误信息应说明核对失败：%s", message)
		}
	})
	if env.hasSession() || env.upstream.accepts.Load() != 0 {
		t.Fatal("普通设备测试不应创建监听或连接上游")
	}
}

func TestLocalADBDisplayRenameDoesNotAffectForwarding(t *testing.T) {
	env := newADBTestEnv(t)
	adbTestStatus(t, env.enable("127.0.0.1"))
	addr := env.listenAddr()
	existing := env.dial(addr)
	adbTestSend(t, existing, []byte("before-rename"), []byte("before-rename"))

	if err := db.UpdateDeviceDisplayNameByUUID(consts.DB, env.device.DeviceUUID, "renamed-in-panel"); err != nil {
		t.Fatal(err)
	}
	adbTestSend(t, existing, []byte("existing-after-rename"), []byte("existing-after-rename"))
	second := env.dial(addr)
	adbTestSend(t, second, []byte("new-after-rename"), []byte("new-after-rename"))

	status := adbTestStatus(t, env.enable("127.0.0.1", "198.51.100.7"))
	if !status.Enabled || len(status.IPs) != 2 {
		t.Fatalf("改名后二次保存状态 = %+v", status)
	}
	third := env.dial(env.listenAddr())
	adbTestSend(t, third, []byte("after-resave"), []byte("after-resave"))
	adbTestExpectClosed(t, second)
	if env.upstream.accepts.Load() != 3 {
		t.Fatalf("改名后上游接受次数 = %d，期望 3", env.upstream.accepts.Load())
	}
	_ = existing.Close()
	_ = second.Close()
	_ = third.Close()
}

func TestLocalADBInstanceDriftRejectsResaveAndClosesOld(t *testing.T) {
	env := newADBTestEnv(t)
	adbTestStatus(t, env.enable("127.0.0.1"))
	conn := env.dial(env.listenAddr())
	adbTestSend(t, conn, []byte("old-instance"), []byte("old-instance"))

	env.setRuntime("box-Android99", "running", true, "")
	rec := env.enable("127.0.0.1")
	if rec.Code != http.StatusForbidden {
		t.Fatalf("实例名漂移二次保存期望 403，实际 %d：%s", rec.Code, rec.Body.String())
	}
	if message := localAndroidErrorMessage(t, rec); !strings.Contains(message, "旧转发已停止") {
		t.Fatalf("错误信息应说明旧转发已停止：%s", message)
	}
	adbTestExpectClosed(t, conn)
	_ = conn.Close()
	if env.hasSession() {
		t.Fatal("实例名漂移后不应保留会话")
	}
	adbTestWaitFor(t, 2*time.Second, func() bool { return env.upstream.active.Load() == 0 }, "实例名漂移后旧上游连接未终止")

	// 没有旧会话时重新开启，按当前实时实例名固定；DB 的旧显示名不影响。
	adbTestStatus(t, env.enable("127.0.0.1"))
	fresh := env.dial(env.listenAddr())
	adbTestSend(t, fresh, []byte("new-instance"), []byte("new-instance"))
	_ = fresh.Close()
}

func TestLocalADBReasonRejectsNewConnections(t *testing.T) {
	env := newADBTestEnv(t)
	adbTestStatus(t, env.enable("127.0.0.1"))
	addr := env.listenAddr()
	existing := env.dial(addr)
	adbTestSend(t, existing, []byte("before-reason"), []byte("before-reason"))

	env.setRuntime("box-Android12", "running", true, "运行时或数据挂载与实例配置不符")
	conn := env.dial(addr)
	_, _ = conn.Write([]byte("invalid-reason"))
	adbTestExpectClosed(t, conn)
	_ = conn.Close()
	if env.upstream.accepts.Load() != 1 {
		t.Fatalf("Reason 非空的实例不应被新连接拨号，接受次数 = %d", env.upstream.accepts.Load())
	}
	rec := env.enable("127.0.0.1")
	if rec.Code != http.StatusForbidden {
		t.Fatalf("Reason 非空二次保存期望 403，实际 %d：%s", rec.Code, rec.Body.String())
	}
	adbTestExpectClosed(t, existing)
	_ = existing.Close()
	if env.hasSession() {
		t.Fatal("Reason 非空二次保存后不应保留会话")
	}

	env.setRuntime("box-Android12", "running", true, "")
	adbTestStatus(t, env.enable("127.0.0.1"))
	conn = env.dial(env.listenAddr())
	adbTestSend(t, conn, []byte("valid-again"), []byte("valid-again"))
	_ = conn.Close()
}

func TestLocalADBStoppedInstanceAllowsEnableButNotConnect(t *testing.T) {
	env := newADBTestEnv(t)
	env.setRuntime("box-Android12", "exited", true, "")
	adbTestStatus(t, env.enable("127.0.0.1"))
	addr := env.listenAddr()

	conn := env.dial(addr)
	_, _ = conn.Write([]byte("stopped-instance"))
	adbTestExpectClosed(t, conn)
	_ = conn.Close()
	if env.upstream.accepts.Load() != 0 {
		t.Fatal("停机实例不应被拨号")
	}

	env.setRuntime("box-Android12", "running", true, "")
	conn = env.dial(addr)
	adbTestSend(t, conn, []byte("running-now"), []byte("running-now"))
	_ = conn.Close()
}

func TestLocalADBWhitelistEnforcedAndForwarding(t *testing.T) {
	env := newADBTestEnv(t)
	status := adbTestStatus(t, env.enable("198.51.100.7"))
	if !status.Enabled || status.Port != env.port {
		t.Fatalf("开启状态 = %+v", status)
	}
	addr := env.listenAddr()
	conn := env.dial(addr)
	_, _ = conn.Write([]byte("blocked-by-source"))
	adbTestExpectClosed(t, conn)
	_ = conn.Close()
	if env.upstream.accepts.Load() != 0 {
		t.Fatal("非白名单来源不应触达上游设备")
	}

	status = adbTestStatus(t, env.enable("127.0.0.1"))
	if !status.Enabled || len(status.IPs) != 1 || status.IPs[0] != "127.0.0.1" {
		t.Fatalf("白名单替换后状态 = %+v", status)
	}
	addr = env.listenAddr()
	conn = env.dial(addr)
	payload := []byte("CNXN\x00\x01adb-test-payload")
	adbTestSend(t, conn, payload, payload)
	if env.upstream.accepts.Load() != 1 {
		t.Fatalf("上游接受次数 = %d，期望 1", env.upstream.accepts.Load())
	}
	_ = conn.Close()
	adbTestWaitFor(t, 2*time.Second, func() bool { return env.upstream.active.Load() == 0 }, "上游连接未随客户端关闭")
}

func TestLocalADBDisableAndReplaceCloseConnections(t *testing.T) {
	env := newADBTestEnv(t)
	adbTestStatus(t, env.enable("127.0.0.1"))
	addr := env.listenAddr()
	first := env.dial(addr)
	adbTestSend(t, first, []byte("first-connection"), []byte("first-connection"))

	status := adbTestStatus(t, env.enable("127.0.0.1", "198.51.100.7"))
	if !status.Enabled || len(status.IPs) != 2 {
		t.Fatalf("替换白名单状态 = %+v", status)
	}
	adbTestExpectClosed(t, first)
	_ = first.Close()
	adbTestWaitFor(t, 2*time.Second, func() bool { return env.upstream.active.Load() == 0 }, "替换白名单后旧上游连接未终止")

	second := env.dial(env.listenAddr())
	adbTestSend(t, second, []byte("second-connection"), []byte("second-connection"))
	if env.upstream.accepts.Load() != 2 {
		t.Fatalf("上游接受次数 = %d，期望 2", env.upstream.accepts.Load())
	}

	status = adbTestStatus(t, env.disable())
	if status.Enabled || status.IPs == nil || len(status.IPs) != 0 || status.Port != env.port {
		t.Fatalf("关闭后状态 = %+v", status)
	}
	adbTestExpectClosed(t, second)
	_ = second.Close()
	adbTestWaitFor(t, 2*time.Second, func() bool { return env.upstream.active.Load() == 0 }, "关闭后旧上游连接未终止")
	if env.hasSession() {
		t.Fatal("关闭后仍保留会话")
	}
	if probe, err := net.DialTimeout("tcp", addr, 300*time.Millisecond); err == nil {
		_ = probe.Close()
		t.Fatal("关闭后监听端口仍可连接")
	}
	if status := adbTestStatus(t, env.do(http.MethodGet, "")); status.Enabled || len(status.IPs) != 0 {
		t.Fatalf("关闭后 GET 状态 = %+v", status)
	}
}

func TestLocalADBStopLocalADBOnRemoval(t *testing.T) {
	env := newADBTestEnv(t)
	adbTestStatus(t, env.enable("127.0.0.1"))
	addr := env.listenAddr()
	conn := env.dial(addr)
	adbTestSend(t, conn, []byte("removed-device"), []byte("removed-device"))
	if err := db.DeleteDeviceByUUID(consts.DB, env.device.DeviceUUID); err != nil {
		t.Fatal(err)
	}
	env.wm.stopLocalADB(env.device.DeviceUUID)
	adbTestExpectClosed(t, conn)
	_ = conn.Close()
	adbTestWaitFor(t, 2*time.Second, func() bool { return env.upstream.active.Load() == 0 }, "删除设备后上游连接未终止")
	if env.hasSession() {
		t.Fatal("删除设备后仍保留会话")
	}
	if probe, err := net.DialTimeout("tcp", addr, 300*time.Millisecond); err == nil {
		_ = probe.Close()
		t.Fatal("删除设备后监听端口仍可连接")
	}
	if rec := env.do(http.MethodGet, ""); rec.Code != http.StatusNotFound {
		t.Fatalf("删除设备后 GET 期望 404，实际 %d：%s", rec.Code, rec.Body.String())
	}
}

func TestLocalADBStopAllPreventsReopen(t *testing.T) {
	env := newADBTestEnv(t)
	adbTestStatus(t, env.enable("127.0.0.1"))
	conn := env.dial(env.listenAddr())
	adbTestSend(t, conn, []byte("stop-all"), []byte("stop-all"))
	env.wm.stopAllLocalADB()
	adbTestExpectClosed(t, conn)
	_ = conn.Close()
	if rec := env.enable("127.0.0.1"); rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("关闭后 PUT 期望 503，实际 %d：%s", rec.Code, rec.Body.String())
	}
	if env.hasSession() {
		t.Fatal("stopAll 后不应重新创建监听")
	}
}

func TestLocalADBConnectionLimit(t *testing.T) {
	previousLimit := localADBMaxConnections
	localADBMaxConnections = 2
	t.Cleanup(func() { localADBMaxConnections = previousLimit })
	env := newADBTestEnv(t)
	adbTestStatus(t, env.enable("127.0.0.1"))
	addr := env.listenAddr()
	first := env.dial(addr)
	adbTestSend(t, first, []byte("one"), []byte("one"))
	second := env.dial(addr)
	adbTestSend(t, second, []byte("two"), []byte("two"))
	third := env.dial(addr)
	adbTestExpectClosed(t, third)
	_ = third.Close()
	if env.upstream.accepts.Load() != 2 {
		t.Fatalf("超限连接不应触达上游，当前接受次数 = %d", env.upstream.accepts.Load())
	}
	_ = first.Close()
	_ = second.Close()
	adbTestWaitFor(t, 2*time.Second, func() bool { return env.upstream.active.Load() == 0 }, "关闭连接后上游未释放")
	fourth := env.dial(addr)
	adbTestSend(t, fourth, []byte("four"), []byte("four"))
	_ = fourth.Close()
}

func TestLocalADBProxyProtocol(t *testing.T) {
	env := newADBTestEnv(t)
	t.Setenv("ARK_ADB_TRUSTED_PROXY_IP", "127.0.0.1")
	adbTestStatus(t, env.enable("198.51.100.7", "2001:db8::7", "127.0.0.1"))
	addr := env.listenAddr()
	dst4 := netip.MustParseAddr("192.0.2.10")
	dst6 := netip.MustParseAddr("2001:db8::10")
	src4 := netip.MustParseAddr("198.51.100.7")

	tlvs := append(adbTestTLV(0x01, []byte("h2")), adbTestTLV(0x04, nil)...)
	head4 := adbTestProxyHeader(0x11, 0x21, src4, dst4, tlvs)
	conn := env.dial(addr)
	payload := []byte("CNXN\x00\x00\x00\x01")
	adbTestSend(t, conn, append(head4, payload...), payload)
	adbTestSend(t, conn, []byte("after-tlvs"), []byte("after-tlvs"))
	_ = conn.Close()
	if env.upstream.accepts.Load() != 1 {
		t.Fatalf("TCP4 代理连接上游接受次数 = %d", env.upstream.accepts.Load())
	}

	head6 := adbTestProxyHeader(0x21, 0x21, netip.MustParseAddr("2001:db8::7"), dst6, nil)
	conn = env.dial(addr)
	adbTestSend(t, conn, append(head6, []byte("ipv6-source")...), []byte("ipv6-source"))
	_ = conn.Close()

	mapped := netip.MustParseAddr("::ffff:198.51.100.7")
	headMapped := adbTestProxyHeader(0x21, 0x21, mapped, dst6, nil)
	conn = env.dial(addr)
	adbTestSend(t, conn, append(headMapped, []byte("mapped-source")...), []byte("mapped-source"))
	_ = conn.Close()
	if env.upstream.accepts.Load() != 3 {
		t.Fatalf("三条合法代理连接上游接受次数 = %d，期望 3", env.upstream.accepts.Load())
	}

	rejects := []struct {
		name string
		send []byte
	}{
		{"非白名单来源", append(adbTestProxyHeader(0x11, 0x21, netip.MustParseAddr("198.51.100.8"), dst4, nil), []byte("x")...)},
		{"代理本身在白名单，但未附 PROXY 头", []byte("CNXN\x00\x00\x00\x01direct-payload")},
		{"LOCAL 命令", append(adbTestProxyHeader(0x11, 0x20, src4, dst4, nil), []byte("x")...)},
		{"UDP 传输", append(adbTestProxyHeader(0x22, 0x21, netip.MustParseAddr("2001:db8::7"), dst6, nil), []byte("x")...)},
		{"畸形 TLV", append(adbTestProxyHeader(0x11, 0x21, src4, dst4, []byte{0x01, 0x00, 0x20, 'a', 'b'}), []byte("x")...)},
	}
	for _, tc := range rejects {
		before := env.upstream.accepts.Load()
		conn = env.dial(addr)
		_, _ = conn.Write(tc.send)
		adbTestExpectClosed(t, conn)
		_ = conn.Close()
		if got := env.upstream.accepts.Load(); got != before {
			t.Fatalf("%s：被拒连接不应触达上游（%d → %d）", tc.name, before, got)
		}
	}

	conn = env.dial(addr)
	_, _ = conn.Write([]byte("\r\n\r\n\x00\r\n"))
	if tcp, ok := conn.(*net.TCPConn); ok {
		_ = tcp.CloseWrite()
	}
	adbTestExpectClosed(t, conn)
	_ = conn.Close()

	previousProxyLimit := localADBProxyHeaderLimit
	localADBProxyHeaderLimit = 150 * time.Millisecond
	t.Cleanup(func() { localADBProxyHeaderLimit = previousProxyLimit })
	conn = env.dial(addr)
	_, _ = conn.Write([]byte("\r\n\r\n"))
	adbTestExpectClosed(t, conn)
	_ = conn.Close()
	localADBProxyHeaderLimit = previousProxyLimit
}

func TestLocalADBDirectConnectionWithTrustedProxyConfigured(t *testing.T) {
	env := newADBTestEnv(t)
	t.Setenv("ARK_ADB_TRUSTED_PROXY_IP", "203.0.113.5")
	adbTestStatus(t, env.enable("127.0.0.1", "198.51.100.7"))
	payload := []byte("CNXN\x00\x00\x00\x01direct-payload")
	conn := env.dial(env.listenAddr())
	adbTestSend(t, conn, payload, payload)
	_ = conn.Close()

	head := adbTestProxyHeader(0x11, 0x21, netip.MustParseAddr("198.51.100.7"), netip.MustParseAddr(adbTestListenIP), nil)
	adbTestStatus(t, env.enable("198.51.100.7"))
	before := env.upstream.accepts.Load()
	conn = env.dial(env.listenAddr())
	_, _ = conn.Write(append(head, payload...))
	adbTestExpectClosed(t, conn)
	_ = conn.Close()
	if got := env.upstream.accepts.Load(); got != before {
		t.Fatalf("不在白名单的直连来源不能通过 PROXY 头触达上游（%d → %d）", before, got)
	}
}

func TestLocalADBWithoutTrustedProxyIgnoresProxyHeader(t *testing.T) {
	env := newADBTestEnv(t)
	adbTestStatus(t, env.enable("127.0.0.1"))
	addr := env.listenAddr()
	head := adbTestProxyHeader(0x11, 0x21, netip.MustParseAddr("198.51.100.7"), netip.MustParseAddr("192.0.2.10"), nil)
	payload := []byte("direct-payload")
	data := append(append([]byte{}, head...), payload...)
	conn := env.dial(addr)
	adbTestSend(t, conn, data, data)
	_ = conn.Close()

	adbTestStatus(t, env.enable("198.51.100.7"))
	addr = env.listenAddr()
	conn = env.dial(addr)
	_, _ = conn.Write(append(append([]byte{}, head...), payload...))
	adbTestExpectClosed(t, conn)
	_ = conn.Close()
}

func TestLocalADBListenConfigValidation(t *testing.T) {
	cases := []struct {
		name     string
		listen   string
		proxy    string
		contains string
	}{
		{"空监听", "", "", "ARK_ADB_LISTEN_IP"},
		{"通配 IPv4", "0.0.0.0", "", "未指定"},
		{"通配 IPv6", "::", "", "未指定"},
		{"网段", "192.0.2.0/24", "", "无效"},
		{"主机名", "localhost", "", "无效"},
		{"非本机地址", "192.0.2.99", "", "不是本机接口地址"},
		{"可信代理网段", adbTestListenIP, "198.51.100.0/24", "ARK_ADB_TRUSTED_PROXY_IP"},
		{"可信代理通配", adbTestListenIP, "0.0.0.0", "ARK_ADB_TRUSTED_PROXY_IP"},
		{"回环监听无代理", "127.0.0.2", "", "回环"},
		{"转发不得占用设备 ADB 地址", "127.0.0.1", "127.0.0.1", "设备自身"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			env := newADBTestEnv(t)
			t.Setenv("ARK_ADB_LISTEN_IP", tc.listen)
			t.Setenv("ARK_ADB_TRUSTED_PROXY_IP", tc.proxy)
			rec := env.enable("127.0.0.1")
			if rec.Code == http.StatusOK {
				t.Fatalf("配置不应通过：%s", rec.Body.String())
			}
			if message := localAndroidErrorMessage(t, rec); !strings.Contains(message, tc.contains) {
				t.Fatalf("错误 %q 应包含 %q", message, tc.contains)
			}
			if env.hasSession() {
				t.Fatal("失败时不应创建监听")
			}
		})
	}
	t.Run("回环监听配合同机代理", func(t *testing.T) {
		env := newADBTestEnv(t)
		t.Setenv("ARK_ADB_LISTEN_IP", "127.0.0.2")
		t.Setenv("ARK_ADB_TRUSTED_PROXY_IP", "127.0.0.1")
		adbTestStatus(t, env.enable("127.0.0.1"))
		if !env.hasSession() {
			t.Fatal("同机回环代理配置应创建监听")
		}
		adbTestStatus(t, env.disable())
	})
}

func TestLocalADBRejectsSystemADBPort(t *testing.T) {
	env := newADBTestEnv(t)
	portText := strconv.Itoa(env.port)
	t.Setenv("ANDROID_ADB_SERVER_PORT", portText)
	rec := env.enable("127.0.0.1")
	if rec.Code != http.StatusConflict {
		t.Fatalf("系统 ADB 端口 PUT 期望 409，实际 %d：%s", rec.Code, rec.Body.String())
	}
	if message := localAndroidErrorMessage(t, rec); !strings.Contains(message, "系统 ADB") {
		t.Fatalf("错误信息应说明系统 ADB 端口：%s", message)
	}
	if env.hasSession() {
		t.Fatal("系统 ADB 端口不应创建监听")
	}
	t.Setenv("ANDROID_ADB_SERVER_PORT", "")
	t.Setenv("ADB_SERVER_SOCKET", "tcp:127.0.0.1:"+portText)
	rec = env.enable("127.0.0.1")
	if rec.Code != http.StatusConflict {
		t.Fatalf("ADB_SERVER_SOCKET 端口 PUT 期望 409，实际 %d：%s", rec.Code, rec.Body.String())
	}
	if env.hasSession() {
		t.Fatal("ADB_SERVER_SOCKET 端口不应创建监听")
	}
}
