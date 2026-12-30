package webservice

import (
	"database/sql"
	"log"
	"net/http"
	"strconv"
	"strings"
	"unicode"

	"scrmux/consts"

	"github.com/gin-gonic/gin"
	"golang.org/x/crypto/bcrypt"
)

type managedUser struct {
	ID          int      `json:"id"`
	Username    string   `json:"username"`
	DeviceUUIDs []string `json:"device_uuids"`
}

func requireAdmin(c *gin.Context) {
	if c.GetString("role") != "admin" {
		c.AbortWithStatusJSON(http.StatusForbidden, gin.H{"error": "此操作需要管理员权限"})
	}
}

func requireAccountAdmin(c *gin.Context) {
	method := c.GetString("login_method")
	id, err := strconv.Atoi(c.GetString("userid"))
	if c.GetString("role") != "admin" || (method != "password" && method != "passkey") || err != nil || id <= 0 {
		c.AbortWithStatusJSON(http.StatusForbidden, gin.H{"error": "请用管理员密码或通行密钥登录后重试"})
	}
}

func userManagementError(c *gin.Context, operation string, err error) {
	log.Printf("%s失败：%v", operation, err)
	c.JSON(http.StatusInternalServerError, gin.H{"error": operation + "失败，请检查面板日志后重试"})
}

func (wm *WebMaster) handleListUsers(c *gin.Context) {
	rows, err := consts.DB.Query(`SELECT u.id, u.username, a.device_uuid FROM users u
		LEFT JOIN user_devices a ON a.user_id = u.id WHERE u.role = 'viewer' ORDER BY u.id, a.device_uuid`)
	if err != nil {
		userManagementError(c, "读取用户列表", err)
		return
	}
	defer rows.Close()
	users := make([]managedUser, 0)
	for rows.Next() {
		var user managedUser
		var device sql.NullString
		if err := rows.Scan(&user.ID, &user.Username, &device); err != nil {
			userManagementError(c, "读取用户列表", err)
			return
		}
		if len(users) == 0 || users[len(users)-1].ID != user.ID {
			user.DeviceUUIDs = []string{}
			users = append(users, user)
		}
		if device.Valid {
			users[len(users)-1].DeviceUUIDs = append(users[len(users)-1].DeviceUUIDs, device.String)
		}
	}
	if err := rows.Err(); err != nil {
		userManagementError(c, "读取用户列表", err)
		return
	}
	c.JSON(http.StatusOK, gin.H{"users": users})
}

func (wm *WebMaster) handleCreateUser(c *gin.Context) {
	if !requireSameOrigin(c) {
		return
	}
	var req struct {
		Username string `json:"username"`
		Password string `json:"password"`
	}
	c.Request.Body = http.MaxBytesReader(c.Writer, c.Request.Body, 4096)
	if c.ShouldBindJSON(&req) != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "创建用户失败，请提交有效的用户名和密码"})
		return
	}
	username := strings.TrimSpace(req.Username)
	if len(username) == 0 || len(username) > 128 || strings.IndexFunc(username, unicode.IsControl) >= 0 || len(req.Password) < 8 || len(req.Password) > 72 {
		c.JSON(http.StatusBadRequest, gin.H{"error": "用户名不得为空、超过 128 字节或包含控制字符；密码须为 8 至 72 字节"})
		return
	}
	hash, err := bcrypt.GenerateFromPassword([]byte(req.Password), bcrypt.DefaultCost)
	if err != nil {
		userManagementError(c, "创建用户", err)
		return
	}
	tx, err := consts.DB.BeginTx(c.Request.Context(), nil)
	if err != nil {
		userManagementError(c, "创建用户", err)
		return
	}
	defer tx.Rollback()
	var id int
	err = tx.QueryRow(`INSERT INTO users (username, password_hash, role) VALUES (?, ?, 'viewer')
		ON CONFLICT(username) DO NOTHING RETURNING id`, username, string(hash)).Scan(&id)
	if err == sql.ErrNoRows {
		c.JSON(http.StatusConflict, gin.H{"error": "该用户名已存在，请更换用户名"})
		return
	}
	if err == nil {
		_, err = tx.Exec(`INSERT INTO user_security (user_id, user_handle) VALUES (?, randomblob(32))`, id)
	}
	if err == nil {
		err = tx.Commit()
	}
	if err != nil {
		userManagementError(c, "创建用户", err)
		return
	}
	c.JSON(http.StatusCreated, managedUser{ID: id, Username: username, DeviceUUIDs: []string{}})
}

func managedUserID(c *gin.Context) (int, bool) {
	id, err := strconv.Atoi(c.Param("id"))
	if err != nil || id <= 0 {
		c.JSON(http.StatusBadRequest, gin.H{"error": "用户编号无效，请刷新列表后重试"})
		return 0, false
	}
	return id, true
}

func (wm *WebMaster) handleAssignDevices(c *gin.Context) {
	if !requireSameOrigin(c) {
		return
	}
	id, ok := managedUserID(c)
	if !ok {
		return
	}
	var req struct {
		DeviceUUIDs []string `json:"device_uuids"`
	}
	c.Request.Body = http.MaxBytesReader(c.Writer, c.Request.Body, 1<<20)
	if c.ShouldBindJSON(&req) != nil || req.DeviceUUIDs == nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "请提交设备列表；清空授权请提交空数组"})
		return
	}
	keep := make(map[string]bool, len(req.DeviceUUIDs))
	for _, uuid := range req.DeviceUUIDs {
		if uuid == "" || keep[uuid] {
			c.JSON(http.StatusBadRequest, gin.H{"error": "设备列表含空编号或重复项，请刷新后重试"})
			return
		}
		keep[uuid] = true
	}
	tx, err := consts.DB.BeginTx(c.Request.Context(), nil)
	if err != nil {
		userManagementError(c, "保存设备分配", err)
		return
	}
	defer tx.Rollback()
	var exists bool
	if err := tx.QueryRow("SELECT EXISTS(SELECT 1 FROM users WHERE id = ? AND role = 'viewer')", id).Scan(&exists); err != nil {
		userManagementError(c, "保存设备分配", err)
		return
	}
	if !exists {
		c.JSON(http.StatusNotFound, gin.H{"error": "普通用户不存在，请刷新用户列表"})
		return
	}
	if _, err := tx.Exec("DELETE FROM user_devices WHERE user_id = ?", id); err != nil {
		userManagementError(c, "保存设备分配", err)
		return
	}
	for _, uuid := range req.DeviceUUIDs {
		result, err := tx.Exec(`INSERT INTO user_devices(user_id, device_uuid)
			SELECT ?, device_uuid FROM devices WHERE device_uuid = ?`, id, uuid)
		if err != nil {
			userManagementError(c, "保存设备分配", err)
			return
		}
		if affected, err := result.RowsAffected(); err != nil {
			userManagementError(c, "保存设备分配", err)
			return
		} else if affected != 1 {
			c.JSON(http.StatusBadRequest, gin.H{"error": "选中的设备已不存在，授权未修改，请刷新设备列表"})
			return
		}
	}
	if err := tx.Commit(); err != nil {
		userManagementError(c, "保存设备分配", err)
		return
	}
	wm.Nexus.CloseUserStreams(strconv.Itoa(id), keep)
	c.Status(http.StatusNoContent)
}

func (wm *WebMaster) handleDeleteUser(c *gin.Context) {
	if !requireSameOrigin(c) {
		return
	}
	id, ok := managedUserID(c)
	if !ok {
		return
	}
	result, err := consts.DB.ExecContext(c.Request.Context(), "DELETE FROM users WHERE id = ? AND role = 'viewer'", id)
	if err != nil {
		userManagementError(c, "删除用户", err)
		return
	}
	affected, err := result.RowsAffected()
	if err != nil {
		userManagementError(c, "删除用户", err)
		return
	}
	if affected != 1 {
		c.JSON(http.StatusNotFound, gin.H{"error": "普通用户不存在，请刷新用户列表"})
		return
	}
	wm.Nexus.CloseUserStreams(strconv.Itoa(id), nil)
	c.Status(http.StatusNoContent)
}
