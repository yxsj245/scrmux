package webservice

import (
	"context"
	"database/sql"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"os"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"scrmux/consts"
	db "scrmux/database"
	"scrmux/sdriver/scrcpy"

	"github.com/gin-gonic/gin"
)

const localADBDialTimeout = 5 * time.Second

var (
	// 测试可调小；每台设备同时处于握手或转发中的连接数不超过该值。
	localADBMaxConnections   = 32
	localADBProxyHeaderLimit = 5 * time.Second
	localADBVerifyTimeout    = 5 * time.Second
	localADBListen           = func(addr netip.Addr, port int) (net.Listener, error) {
		return net.Listen("tcp", net.JoinHostPort(addr.String(), strconv.Itoa(port)))
	}
	localADBLocalIPs = func() ([]netip.Addr, error) {
		addrs, err := net.InterfaceAddrs()
		if err != nil {
			return nil, err
		}
		ips := make([]netip.Addr, 0, len(addrs))
		for _, entry := range addrs {
			var ip net.IP
			switch value := entry.(type) {
			case *net.IPNet:
				ip = value.IP
			case *net.IPAddr:
				ip = value.IP
			default:
				continue
			}
			if addr, ok := netip.AddrFromSlice(ip); ok {
				ips = append(ips, addr.Unmap())
			}
		}
		return ips, nil
	}
	errLocalADBTarget = errors.New("本机安卓设备未通过受管身份核对")
)

type localADBSession struct {
	uuid         string
	name         string
	port         int
	allowed      map[netip.Addr]struct{}
	ips          []netip.Addr
	trustedProxy netip.Addr
	listener     net.Listener
	reg          *localADBRegistry

	mu     sync.Mutex
	active bool
	conns  map[net.Conn]struct{}
	slots  chan struct{}
}

type localADBRegistry struct {
	ctl      sync.Mutex
	mu       sync.Mutex
	sessions map[string]*localADBSession
	verify   sync.Mutex
	closed   bool
}

type localADBStatus struct {
	Enabled bool     `json:"enabled"`
	IPs     []string `json:"ips"`
	Port    int      `json:"port"`
}

func localADBIPStrings(ips []netip.Addr) []string {
	result := make([]string, 0, len(ips))
	for _, ip := range ips {
		result = append(result, ip.String())
	}
	return result
}

func localADBUsableIP(addr netip.Addr) bool {
	if !addr.IsValid() || addr.Zone() != "" || addr.IsUnspecified() || addr.IsMulticast() {
		return false
	}
	return addr != netip.AddrFrom4([4]byte{255, 255, 255, 255})
}

func parseLocalADBWhitelist(raw []string) ([]netip.Addr, error) {
	if len(raw) == 0 {
		return nil, errors.New("来源 IP 白名单不能为空：开启时请至少提交一个精确 IP 地址")
	}
	seen := make(map[netip.Addr]struct{}, len(raw))
	ips := make([]netip.Addr, 0, len(raw))
	for _, entry := range raw {
		text := strings.TrimSpace(entry)
		addr, err := netip.ParseAddr(text)
		if err != nil {
			return nil, fmt.Errorf("来源 IP 白名单无效：%q 不是单个 IPv4 或 IPv6 地址（不支持网段、端口、主机名或通配地址）", entry)
		}
		addr = addr.Unmap()
		if !localADBUsableIP(addr) {
			return nil, fmt.Errorf("来源 IP 白名单无效：%q 不能是未指定、组播或广播地址", entry)
		}
		if _, duplicate := seen[addr]; duplicate {
			continue
		}
		seen[addr] = struct{}{}
		ips = append(ips, addr)
	}
	return ips, nil
}

func localADBTrustedProxy() (netip.Addr, error) {
	raw := strings.TrimSpace(os.Getenv("ARK_ADB_TRUSTED_PROXY_IP"))
	if raw == "" {
		return netip.Addr{}, nil
	}
	proxy, err := netip.ParseAddr(raw)
	if err != nil {
		return netip.Addr{}, fmt.Errorf("ARK_ADB_TRUSTED_PROXY_IP 无效：%q 须为单个 IPv4 或 IPv6 地址（不支持网段、端口、主机名或通配地址）", raw)
	}
	proxy = proxy.Unmap()
	if !localADBUsableIP(proxy) {
		return netip.Addr{}, errors.New("ARK_ADB_TRUSTED_PROXY_IP 无效：不能是未指定、组播或广播地址")
	}
	return proxy, nil
}

// localADBListenConfig 解析面板 ADB 监听地址与可选的可信代理来源。
// 回环监听只允许在显式配置同机回环可信代理时启用；设备自身的
// 127.0.0.1:<端口> 已被占用，同机代理应改填专用回环地址（如 127.0.0.2）。
// 同机部署时受信 TCP 代理的公网入口必须拒绝客户端自带的 PROXY 头并强制生成
// PROXYv2，否则任何本机进程或远端客户端都能伪造白名单来源；面板无法验证代理配置。
// 普通 TCP 隧道不追加 PROXYv2 时会被拒绝，不回退到代理自身的 IP。
func localADBListenConfig() (netip.Addr, netip.Addr, error) {
	proxy, err := localADBTrustedProxy()
	if err != nil {
		return netip.Addr{}, netip.Addr{}, err
	}
	raw := strings.TrimSpace(os.Getenv("ARK_ADB_LISTEN_IP"))
	if raw == "" {
		return netip.Addr{}, netip.Addr{}, errors.New("未配置 ADB 监听地址，请将 ARK_ADB_LISTEN_IP 设为面板本机的一个 IP 地址")
	}
	listen, err := netip.ParseAddr(raw)
	if err != nil {
		return netip.Addr{}, netip.Addr{}, fmt.Errorf("ARK_ADB_LISTEN_IP 无效：%q 须为单个 IPv4 或 IPv6 地址（不支持通配、网段、端口或主机名）", raw)
	}
	listen = listen.Unmap()
	if !localADBUsableIP(listen) {
		return netip.Addr{}, netip.Addr{}, errors.New("ARK_ADB_LISTEN_IP 无效：不能是未指定、组播或广播地址")
	}
	if listen == netip.AddrFrom4([4]byte{127, 0, 0, 1}) {
		return netip.Addr{}, netip.Addr{}, errors.New("ARK_ADB_LISTEN_IP 不能占用设备自身的 127.0.0.1，请使用专用回环地址或本机内网地址")
	}
	if listen.IsLoopback() {
		if !proxy.IsValid() || !proxy.IsLoopback() {
			return netip.Addr{}, netip.Addr{}, errors.New("ARK_ADB_LISTEN_IP 不能使用回环地址，除非同时配置了同机回环的 ARK_ADB_TRUSTED_PROXY_IP")
		}
		return listen, proxy, nil
	}
	local, err := localADBLocalIPs()
	if err != nil {
		return netip.Addr{}, netip.Addr{}, fmt.Errorf("检查本机网络地址失败：%v；请稍后重试", err)
	}
	if !slices.Contains(local, listen) {
		return netip.Addr{}, netip.Addr{}, fmt.Errorf("ARK_ADB_LISTEN_IP=%s 不是本机接口地址，请检查面板网络配置", listen)
	}
	return listen, proxy, nil
}

// localADBHostADBPorts 给出绝不能被本机安卓转发占用的系统 ADB 服务端口。
// 默认 5037 始终保留；配置了 ADB_SERVER_SOCKET 或 ANDROID_ADB_SERVER_PORT 时一并核对。
func localADBHostADBPorts() ([]int, error) {
	ports := []int{5037}
	if raw := strings.TrimSpace(os.Getenv("ADB_SERVER_SOCKET")); raw != "" {
		if !strings.HasPrefix(raw, "tcp:") {
			return nil, fmt.Errorf("无法识别 ADB_SERVER_SOCKET=%q；请检查面板的 ADB 配置后重试", raw)
		}
		rest := strings.TrimPrefix(raw, "tcp:")
		portText := rest
		if index := strings.LastIndex(rest, ":"); index >= 0 {
			portText = rest[index+1:]
		}
		port, err := strconv.Atoi(portText)
		if err != nil || port < 1 || port > 65535 {
			return nil, fmt.Errorf("无法识别 ADB_SERVER_SOCKET=%q 中的端口；请检查面板的 ADB 配置后重试", raw)
		}
		ports = append(ports, port)
	}
	if raw := strings.TrimSpace(os.Getenv("ANDROID_ADB_SERVER_PORT")); raw != "" {
		port, err := strconv.Atoi(raw)
		if err != nil || port < 1 || port > 65535 {
			return nil, errors.New("ANDROID_ADB_SERVER_PORT 无效：请检查面板的 ADB 配置后重试")
		}
		ports = append(ports, port)
	}
	return ports, nil
}

func localADBCheckHostADBPort(port int) error {
	ports, err := localADBHostADBPorts()
	if err != nil {
		return err
	}
	if slices.Contains(ports, port) {
		return fmt.Errorf("端口 %d 是系统 ADB 服务端口，不能用于本机安卓 ADB 转发；请调整面板的 ADB 服务端口或设备端口后重试", port)
	}
	return nil
}

func localADBLookup(uuid string) (db.DeviceInfo, bool, error) {
	if consts.DB == nil || uuid == "" {
		return db.DeviceInfo{}, false, nil
	}
	device, err := db.QueryDeviceByUUID(consts.DB, uuid)
	if errors.Is(err, sql.ErrNoRows) {
		return db.DeviceInfo{}, false, nil
	}
	if err != nil {
		return db.DeviceInfo{}, false, err
	}
	if device.DeviceType != consts.DEVICE_TYPE_ANDROID || device.DeviceIP != "127.0.0.1" {
		return device, false, nil
	}
	host, portText, err := net.SplitHostPort(device.DeviceID)
	if err != nil || host != "127.0.0.1" {
		return device, false, nil
	}
	port, err := strconv.Atoi(portText)
	if err != nil || port < 1 || port > 65535 || port != device.DevicePort || strconv.Itoa(port) != portText {
		return device, false, nil
	}
	return device, true, nil
}

// resolveTarget 核对并返回该端口当前绑定的实例身份：受管清单、实时运行时
// 清单、登记状态与 Reason。只有返回 nil error 时调用方才允许拨号到该设备的
// 127.0.0.1:<端口>。开启转发时允许合法停机实例；新建数据连接还要求 running。
// 运行时核对不排队：同一时刻只允许一个连接或配置请求核对，其余立即失败，
// 避免多个握手占住并发槽。
func (r *localADBRegistry) resolveTarget(ctx context.Context, device db.DeviceInfo, requireRunning bool) (localAndroidDevice, error) {
	if os.Getenv("ARK_LOCAL_DEVICES") == "" {
		return localAndroidDevice{}, fmt.Errorf("%w：未配置本机安卓受管清单，请检查面板的 ARK_LOCAL_DEVICES 环境变量", errLocalADBTarget)
	}
	if !slices.Contains(scrcpy.ArkManagedDevices(), device.DeviceID) {
		return localAndroidDevice{}, fmt.Errorf("%w：端口 %d 未在 ARK_LOCAL_DEVICES 受管清单中", errLocalADBTarget, device.DevicePort)
	}
	if !r.verify.TryLock() {
		return localAndroidDevice{}, errors.New("正在核对本机安卓设备身份，请稍后重试")
	}
	defer r.verify.Unlock()
	ctx, cancel := context.WithTimeout(ctx, localADBVerifyTimeout)
	defer cancel()
	var reply localAndroidListReply
	err := localAndroidExchange(ctx, localAndroidRequest{Action: "list"}, &reply)
	if err != nil {
		return localAndroidDevice{}, fmt.Errorf("核对本机安卓设备身份失败：%v；请检查本机安卓管理服务后重试", err)
	}
	if reply.Error != "" {
		return localAndroidDevice{}, fmt.Errorf("核对本机安卓设备身份失败：%s；请检查本机安卓管理服务后重试", reply.Error)
	}
	var matched *localAndroidDevice
	for i := range reply.Devices {
		d := &reply.Devices[i]
		if d.Port != device.DevicePort {
			continue
		}
		if matched != nil {
			return localAndroidDevice{}, fmt.Errorf("%w：运行时返回了多个同端口实例", errLocalADBTarget)
		}
		matched = d
	}
	if matched == nil || !matched.Registered || matched.Name == "" {
		return localAndroidDevice{}, fmt.Errorf("%w：端口 %d 未在运行时登记或当前未绑定实例", errLocalADBTarget, device.DevicePort)
	}
	if matched.Reason != "" {
		return localAndroidDevice{}, fmt.Errorf("%w：%s", errLocalADBTarget, matched.Reason)
	}
	if requireRunning && matched.State != "running" {
		return localAndroidDevice{}, fmt.Errorf("%w：实例当前状态为 %q，需要运行中（running）", errLocalADBTarget, matched.State)
	}
	return *matched, nil
}

func (s *localADBSession) admit(conn net.Conn) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.active {
		return false
	}
	select {
	case s.slots <- struct{}{}:
	default:
		return false
	}
	s.conns[conn] = struct{}{}
	return true
}

func (s *localADBSession) track(conn net.Conn) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.active {
		return false
	}
	s.conns[conn] = struct{}{}
	return true
}

func (s *localADBSession) untrack(conn net.Conn) {
	s.mu.Lock()
	delete(s.conns, conn)
	s.mu.Unlock()
}

func (s *localADBSession) isActive() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.active
}

func (s *localADBSession) stop() {
	s.mu.Lock()
	if !s.active {
		s.mu.Unlock()
		return
	}
	s.active = false
	listener := s.listener
	conns := make([]net.Conn, 0, len(s.conns))
	for conn := range s.conns {
		conns = append(conns, conn)
	}
	s.mu.Unlock()
	if listener != nil {
		_ = listener.Close()
	}
	for _, conn := range conns {
		_ = conn.Close()
	}
}

func (s *localADBSession) serve() {
	for {
		conn, err := s.listener.Accept()
		if err != nil {
			return
		}
		if !s.admit(conn) {
			_ = conn.Close()
			continue
		}
		go s.handle(conn)
	}
}

func localADBConnSource(conn net.Conn) (netip.Addr, bool) {
	if tcp, ok := conn.RemoteAddr().(*net.TCPAddr); ok {
		addr, ok := netip.AddrFromSlice(tcp.IP)
		if !ok {
			return netip.Addr{}, false
		}
		addr = addr.Unmap()
		return addr, localADBUsableIP(addr)
	}
	host, _, err := net.SplitHostPort(conn.RemoteAddr().String())
	if err != nil {
		return netip.Addr{}, false
	}
	addr, err := netip.ParseAddr(host)
	if err != nil {
		return netip.Addr{}, false
	}
	addr = addr.Unmap()
	return addr, localADBUsableIP(addr)
}

// localADBReadProxyHeader 读取且仅读取一条 PROXY Protocol v2 TCP4/TCP6 PROXY
// 首部。长度字段最多 64 KiB，TLV 逐项校验后丢弃；首部之后的字节留给 ADB。
func localADBReadProxyHeader(conn net.Conn) (netip.Addr, error) {
	if err := conn.SetReadDeadline(time.Now().Add(localADBProxyHeaderLimit)); err != nil {
		return netip.Addr{}, err
	}
	defer conn.SetReadDeadline(time.Time{})
	var head [16]byte
	if _, err := io.ReadFull(conn, head[:]); err != nil {
		return netip.Addr{}, err
	}
	if string(head[:12]) != "\r\n\r\n\x00\r\nQUIT\n" {
		return netip.Addr{}, errors.New("PROXY 首部签名无效")
	}
	if head[12]>>4 != 2 || head[12]&0x0F != 1 {
		return netip.Addr{}, errors.New("PROXY 首部必须为版本 2 的 PROXY 命令")
	}
	family, transport := head[13]>>4, head[13]&0x0F
	addressLen := 0
	switch {
	case family == 1 && transport == 1:
		addressLen = 4
	case family == 2 && transport == 1:
		addressLen = 16
	default:
		return netip.Addr{}, errors.New("PROXY 首部仅支持 TCP4 或 TCP6")
	}
	bodyLen := int(binary.BigEndian.Uint16(head[14:16]))
	addrBlockLen := 2*addressLen + 4 // 源/目的地址 + 源/目的端口
	if bodyLen < addrBlockLen {
		return netip.Addr{}, errors.New("PROXY 首部地址块长度无效")
	}
	body := make([]byte, bodyLen)
	if _, err := io.ReadFull(conn, body); err != nil {
		return netip.Addr{}, err
	}
	for rest := body[addrBlockLen:]; len(rest) > 0; {
		if len(rest) < 3 {
			return netip.Addr{}, errors.New("PROXY TLV 被截断")
		}
		length := int(binary.BigEndian.Uint16(rest[1:3]))
		if len(rest)-3 < length {
			return netip.Addr{}, errors.New("PROXY TLV 长度无效")
		}
		rest = rest[3+length:]
	}
	var addr netip.Addr
	if family == 1 {
		addr = netip.AddrFrom4([4]byte(body[:4]))
	} else {
		addr = netip.AddrFrom16([16]byte(body[:16]))
	}
	addr = addr.Unmap()
	if !localADBUsableIP(addr) {
		return netip.Addr{}, errors.New("PROXY 首部来源地址无效")
	}
	return addr, nil
}

func localADBProxy(client, upstream net.Conn) {
	done := make(chan struct{}, 2)
	go func() {
		_, _ = io.Copy(upstream, client)
		done <- struct{}{}
	}()
	go func() {
		_, _ = io.Copy(client, upstream)
		done <- struct{}{}
	}()
	<-done
	_ = client.Close()
	_ = upstream.Close()
	<-done
}

func (s *localADBSession) handle(client net.Conn) {
	defer func() {
		s.untrack(client)
		<-s.slots
	}()
	defer client.Close()

	remote, ok := localADBConnSource(client)
	if !ok {
		return
	}
	source := remote
	if s.trustedProxy.IsValid() {
		if remote != s.trustedProxy {
			return
		}
		parsed, err := localADBReadProxyHeader(client)
		if err != nil {
			return
		}
		source = parsed
	}
	if _, allowed := s.allowed[source]; !allowed {
		return
	}
	if !s.isActive() {
		return
	}
	device, ok, err := localADBLookup(s.uuid)
	if err != nil || !ok || device.DevicePort != s.port {
		return
	}
	target, err := s.reg.resolveTarget(context.Background(), device, true)
	if err != nil || target.Name != s.name {
		return
	}
	if !s.isActive() {
		return
	}
	dialer := net.Dialer{Timeout: localADBDialTimeout}
	upstream, err := dialer.Dial("tcp", net.JoinHostPort("127.0.0.1", strconv.Itoa(s.port)))
	if err != nil {
		return
	}
	if !s.track(upstream) {
		_ = upstream.Close()
		return
	}
	defer func() {
		s.untrack(upstream)
		_ = upstream.Close()
	}()
	localADBProxy(client, upstream)
}

func newLocalADBSession(reg *localADBRegistry, device db.DeviceInfo, instance string, listener net.Listener, proxy netip.Addr, ips []netip.Addr) *localADBSession {
	allowed := make(map[netip.Addr]struct{}, len(ips))
	for _, ip := range ips {
		allowed[ip] = struct{}{}
	}
	return &localADBSession{
		uuid:         device.DeviceUUID,
		name:         instance,
		port:         device.DevicePort,
		allowed:      allowed,
		ips:          ips,
		trustedProxy: proxy,
		listener:     listener,
		reg:          reg,
		active:       true,
		conns:        make(map[net.Conn]struct{}),
		slots:        make(chan struct{}, localADBMaxConnections),
	}
}

func (r *localADBRegistry) status(uuid string) (bool, []string) {
	r.mu.Lock()
	session := r.sessions[uuid]
	r.mu.Unlock()
	if session == nil {
		return false, []string{}
	}
	return true, localADBIPStrings(session.ips)
}

// detach 仅在该设备已被串行变更锁保护时调用；返回已关闭的旧会话。
func (r *localADBRegistry) detach(uuid string) {
	r.mu.Lock()
	session := r.sessions[uuid]
	delete(r.sessions, uuid)
	r.mu.Unlock()
	if session != nil {
		session.stop()
	}
}

// stopLocalADB 关闭某台本机安卓设备的 ADB 转发，并立即终止它的全部旧连接。
func (wm *WebMaster) stopLocalADB(uuid string) {
	reg := &wm.localADB
	reg.ctl.Lock()
	defer reg.ctl.Unlock()
	reg.detach(uuid)
}

// stopAllLocalADB 关闭本进程创建的全部 ADB 转发监听与连接。
func (wm *WebMaster) stopAllLocalADB() {
	reg := &wm.localADB
	reg.ctl.Lock()
	defer reg.ctl.Unlock()
	reg.closed = true
	reg.mu.Lock()
	sessions := reg.sessions
	reg.sessions = nil
	reg.mu.Unlock()
	for _, session := range sessions {
		session.stop()
	}
}

func (wm *WebMaster) enableLocalADB(ctx context.Context, uuid string, listen, proxy netip.Addr, ips []netip.Addr) (localADBStatus, int, error) {
	reg := &wm.localADB
	reg.ctl.Lock()
	defer reg.ctl.Unlock()
	if reg.closed {
		return localADBStatus{}, http.StatusServiceUnavailable, errors.New("服务正在关闭，无法开启 ADB 转发")
	}
	device, ok, err := localADBLookup(uuid)
	if err != nil {
		return localADBStatus{}, http.StatusInternalServerError, errors.New("读取设备数据库失败，请检查面板数据库后重试")
	}
	if !ok {
		reg.detach(uuid)
		return localADBStatus{}, http.StatusNotFound, errors.New("未找到可转发 ADB 的本机安卓设备，请先在面板添加本机安卓")
	}
	if err := localADBCheckHostADBPort(device.DevicePort); err != nil {
		reg.detach(uuid)
		return localADBStatus{}, http.StatusConflict, err
	}
	target, err := reg.resolveTarget(ctx, device, false)
	if err != nil {
		reg.detach(uuid)
		if errors.Is(err, errLocalADBTarget) {
			return localADBStatus{}, http.StatusForbidden, err
		}
		return localADBStatus{}, http.StatusBadGateway, err
	}
	// 已有会话的实例名是首次开启时从实时清单固定的；同名才允许替换白名单，
	// 漂移则关闭旧会话并要求重新开启，避免把白名单续到另一个实例上。
	reg.mu.Lock()
	existing := reg.sessions[uuid]
	reg.mu.Unlock()
	if existing != nil && existing.name != target.Name {
		reg.detach(uuid)
		return localADBStatus{}, http.StatusForbidden, fmt.Errorf("%w：端口 %d 绑定的实例已由 %q 变为 %q，旧转发已停止；请重新确认后开启 ADB 转发", errLocalADBTarget, device.DevicePort, existing.name, target.Name)
	}
	// 先关闭旧监听与旧连接，再按新白名单重新监听，避免旧连接残留。
	reg.detach(uuid)
	listener, err := localADBListen(listen, device.DevicePort)
	if err != nil {
		return localADBStatus{}, http.StatusInternalServerError, fmt.Errorf("无法在 %s 上监听 ADB 端口 %d：%v；请检查端口占用和 ARK_ADB_LISTEN_IP 配置后重试", listen, device.DevicePort, err)
	}
	session := newLocalADBSession(reg, device, target.Name, listener, proxy, ips)
	reg.mu.Lock()
	if reg.sessions == nil {
		reg.sessions = make(map[string]*localADBSession)
	}
	reg.sessions[uuid] = session
	reg.mu.Unlock()
	go session.serve()
	return localADBStatus{Enabled: true, IPs: localADBIPStrings(ips), Port: device.DevicePort}, http.StatusOK, nil
}

// GET /api/device/local-android/:uuid/adb
func (wm *WebMaster) handleLocalADBStatus(c *gin.Context) {
	if !wm.localAndroidGuard(c) {
		return
	}
	uuid := c.Param("uuid")
	device, ok, err := localADBLookup(uuid)
	if err != nil {
		localAndroidError(c, http.StatusInternalServerError, "读取设备数据库失败，请检查面板数据库后重试")
		return
	}
	if !ok {
		wm.stopLocalADB(uuid)
		localAndroidError(c, http.StatusNotFound, "未找到可转发 ADB 的本机安卓设备，请先在面板添加本机安卓")
		return
	}
	enabled, ips := wm.localADB.status(uuid)
	c.JSON(http.StatusOK, localADBStatus{Enabled: enabled, IPs: ips, Port: device.DevicePort})
}

// PUT /api/device/local-android/:uuid/adb
func (wm *WebMaster) handleSetLocalADB(c *gin.Context) {
	if !wm.localAndroidGuard(c) {
		return
	}
	var req struct {
		Enabled *bool    `json:"enabled"`
		IPs     []string `json:"ips"`
	}
	c.Request.Body = http.MaxBytesReader(c.Writer, c.Request.Body, localAndroidMaxBody)
	decoder := json.NewDecoder(c.Request.Body)
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&req); err != nil {
		localAndroidError(c, http.StatusBadRequest, "请求格式无效，请只提交 enabled 和 ips")
		return
	}
	if err := decoder.Decode(&struct{}{}); !errors.Is(err, io.EOF) {
		localAndroidError(c, http.StatusBadRequest, "请求格式无效，请只提交 enabled 和 ips")
		return
	}
	if req.Enabled == nil {
		localAndroidError(c, http.StatusBadRequest, "请求格式无效：缺少 enabled 字段，请提交 enabled 和 ips")
		return
	}
	uuid := c.Param("uuid")
	if !*req.Enabled {
		wm.stopLocalADB(uuid)
		device, ok, err := localADBLookup(uuid)
		if err != nil {
			localAndroidError(c, http.StatusInternalServerError, "读取设备数据库失败，请检查面板数据库后重试")
			return
		}
		if !ok {
			localAndroidError(c, http.StatusNotFound, "未找到可转发 ADB 的本机安卓设备，请先在面板添加本机安卓")
			return
		}
		c.JSON(http.StatusOK, localADBStatus{Enabled: false, IPs: []string{}, Port: device.DevicePort})
		return
	}
	ips, err := parseLocalADBWhitelist(req.IPs)
	if err != nil {
		localAndroidError(c, http.StatusBadRequest, err.Error())
		return
	}
	listen, proxy, err := localADBListenConfig()
	if err != nil {
		localAndroidError(c, http.StatusInternalServerError, err.Error())
		return
	}
	status, code, err := wm.enableLocalADB(c.Request.Context(), uuid, listen, proxy, ips)
	if err != nil {
		localAndroidError(c, code, err.Error())
		return
	}
	c.JSON(code, status)
}
