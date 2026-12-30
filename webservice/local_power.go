package webservice

import (
	"database/sql"
	"errors"
	"net"
	"net/http"
	"strconv"

	"scrmux/consts"
	db "scrmux/database"

	"github.com/gin-gonic/gin"
)

// localAndroidDevicePort 只接受面板真实登记的回环 ADB 地址，端口交由受管端重新核对。
func (wm *WebMaster) localAndroidDevicePort(c *gin.Context, uuid string) (int, bool) {
	device, err := db.QueryDeviceByUUID(consts.DB, uuid)
	if err != nil {
		if errors.Is(err, sql.ErrNoRows) {
			localAndroidError(c, http.StatusNotFound, "设备不存在，请刷新后重试")
		} else {
			localAndroidError(c, http.StatusInternalServerError, "读取设备信息失败，请稍后重试")
		}
		return 0, false
	}
	if device.DeviceType != consts.DEVICE_TYPE_ANDROID {
		localAndroidError(c, http.StatusBadRequest, "该设备不是安卓设备，不能执行本机电源操作")
		return 0, false
	}
	host, portText, err := net.SplitHostPort(device.DeviceID)
	if err != nil || host != "127.0.0.1" {
		localAndroidError(c, http.StatusBadRequest, "该设备不是已登记的本机安卓，不能执行本机电源操作")
		return 0, false
	}
	port, err := strconv.Atoi(portText)
	if err != nil || port < 1 || port > 65535 || strconv.Itoa(port) != portText {
		localAndroidError(c, http.StatusBadRequest, "本机安卓设备端口无效，请重新登记后重试")
		return 0, false
	}
	return port, true
}

// POST /api/device/local-android/:uuid/power
func (wm *WebMaster) handleLocalPower(c *gin.Context) {
	if !wm.localAndroidGuard(c) {
		return
	}
	uuid := c.Param("uuid")
	if !wm.requireDeviceAccess(c, uuid) || !requireSameOrigin(c) {
		return
	}
	var req struct {
		Action string `json:"action"`
	}
	if !decodeLocalAndroidBody(c, &req, "请求格式无效，请只提交电源操作") {
		return
	}
	if req.Action != "start" && req.Action != "stop" {
		localAndroidError(c, http.StatusBadRequest, "电源操作无效，请只选择 start 或 stop")
		return
	}
	port, ok := wm.localAndroidDevicePort(c, uuid)
	if !ok {
		return
	}
	var reply localAndroidOKReply
	request := localAndroidRequest{Action: "power", Port: port, Power: req.Action}
	if err := localAndroidExchangeTimeout(c.Request.Context(), request, &reply, localAndroidPowerTimeout); err != nil {
		localAndroidError(c, http.StatusBadGateway, err.Error())
		return
	}
	if reply.Error != "" {
		localAndroidError(c, http.StatusBadGateway, reply.Error)
		return
	}
	if !reply.OK {
		localAndroidError(c, http.StatusBadGateway, "本机安卓管理服务未确认电源操作，请检查服务版本后重试")
		return
	}
	c.JSON(http.StatusOK, gin.H{"ok": true})
}

// POST /api/device/local-android/:uuid/auto-shutdown
func (wm *WebMaster) handleLocalAutoShutdown(c *gin.Context) {
	if !wm.localAndroidGuard(c) {
		return
	}
	uuid := c.Param("uuid")
	if !wm.requireDeviceAccess(c, uuid) || !requireSameOrigin(c) {
		return
	}
	var req struct {
		Enabled *bool `json:"enabled"`
	}
	if !decodeLocalAndroidBody(c, &req, "请求格式无效，请只提交自动关机开关") {
		return
	}
	if req.Enabled == nil {
		localAndroidError(c, http.StatusBadRequest, "自动关机开关无效：请提交 enabled 布尔值")
		return
	}
	port, ok := wm.localAndroidDevicePort(c, uuid)
	if !ok {
		return
	}
	var reply localAndroidOKReply
	request := localAndroidRequest{Action: "auto_shutdown", Port: port, AutoShutdown: req.Enabled}
	if err := localAndroidExchange(c.Request.Context(), request, &reply); err != nil {
		localAndroidError(c, http.StatusBadGateway, err.Error())
		return
	}
	if reply.Error != "" {
		localAndroidError(c, http.StatusBadGateway, reply.Error)
		return
	}
	if !reply.OK {
		localAndroidError(c, http.StatusBadGateway, "本机安卓管理服务未确认自动关机设置，请检查服务版本后重试")
		return
	}
	c.JSON(http.StatusOK, gin.H{"ok": true, "enabled": *req.Enabled})
}
