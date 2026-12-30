package webservice

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"

	"scrmux/consts"
	db "scrmux/database"
	"scrmux/sdriver/scrcpy"

	"github.com/gin-gonic/gin"
)

var (
	localMosaicDialTimeout      = 5 * time.Second
	localMosaicHandshakeTimeout = 10 * time.Second
	localMosaicFrameTimeout     = 45 * time.Second
	localMosaicWriteTimeout     = 10 * time.Second
	localMosaicDial             = func(ctx context.Context, socket string) (net.Conn, error) {
		var dialer net.Dialer
		return dialer.DialContext(ctx, "unix", socket)
	}
)

type localMosaicRequest struct {
	Ports []int `json:"ports"`
}

// POST /api/device/local-android/mosaic
func (wm *WebMaster) handleLocalMosaic(c *gin.Context) {
	if !wm.localAndroidGuard(c) {
		return
	}
	ports, ok := parseLocalMosaicPorts(c)
	if !ok {
		return
	}
	devices, ok := checkLocalMosaicPorts(c, ports)
	if !ok {
		return
	}
	socket := os.Getenv("ARK_MOSAIC")
	if socket == "" {
		localAndroidError(c, http.StatusBadGateway, "未配置本机安卓拼屏接口，请检查面板的 ARK_MOSAIC 环境变量")
		return
	}
	payload, err := json.Marshal(localMosaicRequest{Ports: ports})
	if err != nil {
		localAndroidError(c, http.StatusInternalServerError, "生成本机安卓拼屏请求失败，请重试")
		return
	}
	dialCtx, cancel := context.WithTimeout(c.Request.Context(), localMosaicDialTimeout)
	conn, err := localMosaicDial(dialCtx, socket)
	cancel()
	if err != nil {
		localAndroidError(c, http.StatusBadGateway, fmt.Sprintf("无法连接本机安卓拼屏服务：%v；请检查服务状态后重试", err))
		return
	}
	defer conn.Close()
	stop := context.AfterFunc(c.Request.Context(), func() { _ = conn.Close() })
	defer stop()
	if c.GetString("role") == "viewer" {
		ctx, cancel := context.WithCancel(c.Request.Context())
		defer cancel()
		go watchMosaicAccess(ctx, conn, c.GetString("userid"), devices)
	}

	if err := conn.SetDeadline(time.Now().Add(localMosaicHandshakeTimeout)); err != nil {
		localAndroidError(c, http.StatusBadGateway, fmt.Sprintf("设置本机安卓拼屏接口超时失败：%v；请重试", err))
		return
	}
	if _, err := conn.Write(append(payload, '\n')); err != nil {
		localAndroidError(c, http.StatusBadGateway, fmt.Sprintf("发送本机安卓拼屏请求失败：%v；请重试", err))
		return
	}
	reader := bufio.NewReaderSize(conn, 32<<10)
	line, err := reader.ReadSlice('\n')
	if errors.Is(err, bufio.ErrBufferFull) {
		localAndroidError(c, http.StatusBadGateway, "本机安卓拼屏服务返回的响应过长，已拒绝")
		return
	}
	if err != nil && !(errors.Is(err, io.EOF) && len(line) > 0) {
		if isTimeoutError(err, c.Request.Context()) {
			localAndroidError(c, http.StatusBadGateway, "等待本机安卓拼屏服务响应超时，请稍后重试")
		} else {
			localAndroidError(c, http.StatusBadGateway, fmt.Sprintf("读取本机安卓拼屏服务响应失败：%v；请重试", err))
		}
		return
	}
	reply := strings.TrimRight(string(line), "\r\n")
	if reply != "OK" {
		if reply == "ERR" || strings.HasPrefix(reply, "ERR ") {
			message := strings.TrimSpace(strings.TrimPrefix(reply, "ERR"))
			if message == "" {
				message = "本机安卓拼屏服务返回错误，请稍后重试"
			}
			localAndroidError(c, http.StatusBadGateway, message)
		} else {
			localAndroidError(c, http.StatusBadGateway, "本机安卓拼屏服务返回的响应无效，请检查服务版本后重试")
		}
		return
	}
	if err := conn.SetDeadline(time.Time{}); err != nil {
		localAndroidError(c, http.StatusBadGateway, "清除本机安卓拼屏接口超时失败，请重试")
		return
	}

	c.Header("Content-Type", "application/octet-stream")
	c.Header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
	c.Header("Pragma", "no-cache")
	c.Header("Expires", "0")
	c.Header("X-Accel-Buffering", "no")
	c.Writer.WriteHeader(http.StatusOK)
	rc := http.NewResponseController(c.Writer)
	if err := rc.Flush(); err != nil && !errors.Is(err, http.ErrNotSupported) {
		return
	}
	buffer := make([]byte, 32<<10)
	for {
		if err := conn.SetReadDeadline(time.Now().Add(localMosaicFrameTimeout)); err != nil {
			return
		}
		n, err := reader.Read(buffer)
		if n > 0 {
			if err := flushLocalMosaic(c, rc, buffer[:n]); err != nil {
				return
			}
		}
		if err != nil {
			return
		}
	}
}

func parseLocalMosaicPorts(c *gin.Context) ([]int, bool) {
	var req localMosaicRequest
	c.Request.Body = http.MaxBytesReader(c.Writer, c.Request.Body, localAndroidMaxBody)
	decoder := json.NewDecoder(c.Request.Body)
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&req); err != nil {
		localAndroidError(c, http.StatusBadRequest, "请求格式无效，请只提交端口数组 ports")
		return nil, false
	}
	if err := decoder.Decode(&struct{}{}); !errors.Is(err, io.EOF) {
		localAndroidError(c, http.StatusBadRequest, "请求格式无效，请只提交端口数组 ports")
		return nil, false
	}
	if len(req.Ports) < 2 || len(req.Ports) > 16 {
		localAndroidError(c, http.StatusBadRequest, "拼屏端口数量无效：须为 2 至 16 个互异的本机安卓端口")
		return nil, false
	}
	seen := make(map[int]struct{}, len(req.Ports))
	for _, port := range req.Ports {
		if port < 1 || port > 65535 {
			localAndroidError(c, http.StatusBadRequest, "拼屏端口无效：每个端口须为 1 至 65535 的整数")
			return nil, false
		}
		if _, exists := seen[port]; exists {
			localAndroidError(c, http.StatusBadRequest, fmt.Sprintf("拼屏端口重复：%d，请为每台设备只提交一次", port))
			return nil, false
		}
		seen[port] = struct{}{}
	}
	return req.Ports, true
}

func checkLocalMosaicPorts(c *gin.Context, ports []int) ([]string, bool) {
	if os.Getenv("ARK_LOCAL_DEVICES") == "" {
		localAndroidError(c, http.StatusBadGateway, "未配置本机安卓受管清单，请检查面板的 ARK_LOCAL_DEVICES 环境变量")
		return nil, false
	}
	managed := make(map[int]bool)
	for _, address := range scrcpy.ArkManagedDevices() {
		host, portText, err := net.SplitHostPort(address)
		if err != nil || host != "127.0.0.1" {
			continue
		}
		if port, err := strconv.Atoi(portText); err == nil {
			managed[port] = true
		}
	}
	if consts.DB == nil {
		localAndroidError(c, http.StatusInternalServerError, "读取设备数据库失败，请检查面板数据库后重试")
		return nil, false
	}
	records, err := db.QueryAllDevices(consts.DB)
	if err != nil {
		localAndroidError(c, http.StatusInternalServerError, "读取设备数据库失败，请检查面板数据库后重试")
		return nil, false
	}
	registered := make(map[int]string)
	var allowed map[string]bool
	viewer := c.GetString("role") == "viewer"
	if viewer {
		allowed, err = assignedDevices(c.Request.Context(), c.GetString("userid"))
		if err != nil {
			userManagementError(c, "核对拼屏设备授权", err)
			return nil, false
		}
	}
	for _, record := range records {
		if record.DeviceType != consts.DEVICE_TYPE_ANDROID || (viewer && !allowed[record.DeviceUUID]) {
			continue
		}
		for _, port := range ports {
			if record.DeviceID == fmt.Sprintf("127.0.0.1:%d", port) {
				registered[port] = record.DeviceUUID
			}
		}
	}
	devices := make([]string, 0, len(ports))
	for _, port := range ports {
		if !managed[port] {
			localAndroidError(c, http.StatusForbidden, fmt.Sprintf("本机安卓端口 %d 未在受管清单中，请先在面板添加本机安卓后重试", port))
			return nil, false
		}
		if registered[port] == "" {
			localAndroidError(c, http.StatusForbidden, fmt.Sprintf("本机安卓端口 %d 尚未在面板登记或没有访问权限，请先在面板添加并确认设备后再试", port))
			return nil, false
		}
		devices = append(devices, registered[port])
	}
	return devices, true
}

func watchMosaicAccess(ctx context.Context, conn net.Conn, userID string, devices []string) {
	ticker := time.NewTicker(2 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			allowed, err := assignedDevices(ctx, userID)
			for _, uuid := range devices {
				if err != nil || !allowed[uuid] {
					_ = conn.Close()
					return
				}
			}
		}
	}
}

func flushLocalMosaic(c *gin.Context, rc *http.ResponseController, data []byte) error {
	if err := rc.SetWriteDeadline(time.Now().Add(localMosaicWriteTimeout)); err != nil && !errors.Is(err, http.ErrNotSupported) {
		return err
	}
	if _, err := c.Writer.Write(data); err != nil {
		return err
	}
	if err := rc.Flush(); err != nil && !errors.Is(err, http.ErrNotSupported) {
		return err
	}
	return nil
}

func isTimeoutError(err error, ctx context.Context) bool {
	if ctx.Err() == context.DeadlineExceeded || errors.Is(err, os.ErrDeadlineExceeded) {
		return true
	}
	var netErr net.Error
	return errors.As(err, &netErr) && netErr.Timeout()
}
