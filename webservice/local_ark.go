package webservice

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"regexp"
	"time"

	"scrmux/consts"
	db "scrmux/database"

	"github.com/gin-gonic/gin"
)

const (
	localAndroidTimeout      = 20 * time.Second
	localAndroidPowerTimeout = 120 * time.Second
	localAndroidMaxReply     = 1 << 20
	localAndroidMaxBody      = 4 << 10
)

var (
	localAndroidNamePattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$`)
	errLocalAndroidNotSet   = errors.New("未配置本机安卓管理接口，请检查面板的 ARK_LOCAL_ANDROID 环境变量")
	localAndroidDial        = func(ctx context.Context, socket string) (net.Conn, error) {
		var dialer net.Dialer
		return dialer.DialContext(ctx, "unix", socket)
	}
)

type localAndroidDevice struct {
	Name         string `json:"name"`
	Port         int    `json:"port"`
	State        string `json:"state"`
	Reason       string `json:"reason,omitempty"`
	Registered   bool   `json:"registered"`
	AutoShutdown bool   `json:"auto_shutdown"`
}

type localAndroidRequest struct {
	Action       string `json:"action"`
	Name         string `json:"name,omitempty"`
	Port         int    `json:"port,omitempty"`
	Power        string `json:"power,omitempty"`
	AutoShutdown *bool  `json:"auto_shutdown,omitempty"`
}

type localAndroidListReply struct {
	Devices []localAndroidDevice `json:"devices"`
	Error   string               `json:"error"`
}

type localAndroidAddReply struct {
	Device *localAndroidDevice `json:"device"`
	Error  string              `json:"error"`
}

type localAndroidOKReply struct {
	OK    bool   `json:"ok"`
	Error string `json:"error"`
}

func localAndroidExchange(ctx context.Context, request, reply any) error {
	return localAndroidExchangeTimeout(ctx, request, reply, localAndroidTimeout)
}

// localAndroidExchangeTimeout 通过受管 Unix socket 收发单行 JSON，读写均受给定超时
// 与 1MiB 回包上限约束。
func localAndroidExchangeTimeout(ctx context.Context, request, reply any, timeout time.Duration) error {
	socket := os.Getenv("ARK_LOCAL_ANDROID")
	if socket == "" {
		return errLocalAndroidNotSet
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	conn, err := localAndroidDial(ctx, socket)
	if err != nil {
		return fmt.Errorf("无法连接本机安卓管理服务：%v；请检查服务状态后重试", err)
	}
	defer conn.Close()
	deadline, ok := ctx.Deadline()
	if !ok {
		deadline = time.Now().Add(timeout)
	}
	if err := conn.SetDeadline(deadline); err != nil {
		return fmt.Errorf("设置本机安卓管理接口超时失败：%v；请重试", err)
	}
	payload, err := json.Marshal(request)
	if err != nil {
		return fmt.Errorf("生成本机安卓管理请求失败：%v", err)
	}
	if _, err := conn.Write(append(payload, '\n')); err != nil {
		return fmt.Errorf("发送本机安卓管理请求失败：%v；请重试", err)
	}
	reader := bufio.NewReaderSize(io.LimitReader(conn, localAndroidMaxReply+1), 4096)
	data, err := reader.ReadBytes('\n')
	if len(data) > localAndroidMaxReply {
		return errors.New("本机安卓管理服务回包过长，已拒绝")
	}
	if err != nil && !(errors.Is(err, io.EOF) && len(data) > 0) {
		if ctx.Err() == context.DeadlineExceeded || errors.Is(err, os.ErrDeadlineExceeded) {
			return errors.New("等待本机安卓管理服务响应超时，请稍后重试")
		}
		return fmt.Errorf("读取本机安卓管理服务回包失败：%v；请重试", err)
	}
	data = bytes.TrimSpace(data)
	if len(data) == 0 {
		return errors.New("本机安卓管理服务未返回内容，请检查服务状态后重试")
	}
	if err := json.Unmarshal(data, reply); err != nil {
		return errors.New("本机安卓管理服务返回的数据格式无效，请检查服务版本后重试")
	}
	return nil
}

func localAndroidError(c *gin.Context, status int, message string) {
	c.JSON(status, gin.H{"error": message})
}

func (wm *WebMaster) localAndroidGuard(c *gin.Context) bool {
	if consts.DEMO_MODE {
		localAndroidError(c, http.StatusForbidden, "演示模式禁止访问本机安卓设备")
		return false
	}
	return true
}

func decodeLocalAndroidBody(c *gin.Context, value any, message string) bool {
	c.Request.Body = http.MaxBytesReader(c.Writer, c.Request.Body, localAndroidMaxBody)
	decoder := json.NewDecoder(c.Request.Body)
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(value); err != nil {
		localAndroidError(c, http.StatusBadRequest, message)
		return false
	}
	if err := decoder.Decode(&struct{}{}); !errors.Is(err, io.EOF) {
		localAndroidError(c, http.StatusBadRequest, message)
		return false
	}
	return true
}

// GET /api/device/local-android
func (wm *WebMaster) handleLocalAndroidList(c *gin.Context) {
	if !wm.localAndroidGuard(c) {
		return
	}
	var reply localAndroidListReply
	if err := localAndroidExchange(c.Request.Context(), localAndroidRequest{Action: "list"}, &reply); err != nil {
		localAndroidError(c, http.StatusBadGateway, err.Error())
		return
	}
	if reply.Error != "" {
		localAndroidError(c, http.StatusBadGateway, reply.Error)
		return
	}
	if reply.Devices == nil {
		localAndroidError(c, http.StatusBadGateway, "本机安卓管理服务返回的设备清单无效，请检查服务版本后重试")
		return
	}
	c.JSON(http.StatusOK, gin.H{"devices": reply.Devices})
}

// POST /api/device/local-android
func (wm *WebMaster) handleLocalAndroidAdd(c *gin.Context) {
	if !wm.localAndroidGuard(c) {
		return
	}
	var req struct {
		Name string `json:"name"`
		Port int    `json:"port"`
	}
	if !decodeLocalAndroidBody(c, &req, "请求格式无效，请只提交设备名称和端口") {
		return
	}
	if !localAndroidNamePattern.MatchString(req.Name) {
		localAndroidError(c, http.StatusBadRequest, "设备名称无效：须为 1 至 64 位字母、数字、点、下划线或连字符，且以字母或数字开头")
		return
	}
	if req.Port < 1 || req.Port > 65535 {
		localAndroidError(c, http.StatusBadRequest, "设备端口无效：须为 1 至 65535 的整数")
		return
	}
	var reply localAndroidAddReply
	request := localAndroidRequest{Action: "add", Name: req.Name, Port: req.Port}
	if err := localAndroidExchange(c.Request.Context(), request, &reply); err != nil {
		localAndroidError(c, http.StatusBadGateway, err.Error())
		return
	}
	if reply.Error != "" {
		localAndroidError(c, http.StatusBadGateway, reply.Error)
		return
	}
	if reply.Device == nil || reply.Device.Name != req.Name || reply.Device.Port != req.Port || !reply.Device.Registered {
		localAndroidError(c, http.StatusBadGateway, "本机安卓管理服务返回的设备信息与请求不一致，请重试")
		return
	}
	deviceID := fmt.Sprintf("127.0.0.1:%d", req.Port)
	wm.devicesDiscoveredMu.Lock()
	err := wm.registerDevice(db.DeviceInfo{
		DeviceType:        consts.DEVICE_TYPE_ANDROID,
		DeviceID:          deviceID,
		DeviceDisplayName: req.Name,
		DeviceIP:          "127.0.0.1",
		DevicePort:        req.Port,
	})
	wm.devicesDiscoveredMu.Unlock()
	if err != nil {
		log.Printf("[local-android] 登记本机安卓设备失败：%v", err)
		localAndroidError(c, http.StatusInternalServerError, "登记本机安卓设备失败，请重试")
		return
	}
	c.JSON(http.StatusOK, gin.H{"device_id": deviceID})
}
