package webservice

import (
	"maps"
	"scrmux/nexus"

	"github.com/gin-gonic/gin"
)

func (wm *WebMaster) handleDeviceStreamingStatus(ctx *gin.Context) {
	device_uuid := ctx.Query("device_uuid")
	if !wm.requireDeviceAccess(ctx, device_uuid) {
		return
	}
	isStreaming, remoteConfig := wm.Nexus.GetStreamingConfigByRemoteUUID(device_uuid)
	if isStreaming {
		ctx.JSON(200, gin.H{
			"device_streaming":     true,
			"device_stream_config": publicStreamConfig(remoteConfig),
		})
	} else {
		ctx.JSON(200, gin.H{
			"device_streaming": false,
		})
	}
}

func publicStreamConfig(config nexus.RemoteConfig) nexus.RemoteConfig {
	view := maps.Clone(config)
	delete(view, "vnc_password")
	return view
}
