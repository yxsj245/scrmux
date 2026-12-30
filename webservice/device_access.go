package webservice

import (
	"context"
	"net/http"
	"scrmux/consts"

	"github.com/gin-gonic/gin"
)

func assignedDevices(ctx context.Context, userID string) (map[string]bool, error) {
	rows, err := consts.DB.QueryContext(ctx, "SELECT device_uuid FROM user_devices WHERE user_id = ?", userID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	devices := make(map[string]bool)
	for rows.Next() {
		var uuid string
		if err := rows.Scan(&uuid); err != nil {
			return nil, err
		}
		devices[uuid] = true
	}
	return devices, rows.Err()
}

func (wm *WebMaster) requireDeviceAccess(c *gin.Context, uuid string) bool {
	allowed, err := deviceAccess(c.Request.Context(), c.GetString("role"), c.GetString("userid"), uuid)
	if err != nil {
		userManagementError(c, "核对设备授权", err)
		return false
	}
	if !allowed {
		c.JSON(http.StatusForbidden, gin.H{"error": "此设备未分配给当前账户"})
	}
	return allowed
}

func deviceAccess(ctx context.Context, role, userID, uuid string) (bool, error) {
	if role == "admin" {
		return true, nil
	}
	if role != "viewer" || userID == "" || uuid == "" {
		return false, nil
	}
	var allowed bool
	err := consts.DB.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM user_devices WHERE user_id = ? AND device_uuid = ?)`, userID, uuid).Scan(&allowed)
	return allowed, err
}
