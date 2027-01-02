package auth

import (
	"database/sql"
	"errors"
	"fmt"
	"scrmux/consts"
	"time"

	"github.com/golang-jwt/jwt/v5"
	"golang.org/x/crypto/bcrypt"
)

type Service struct {
	jwtSecret []byte
}

func ResetPassword(database *sql.DB, username, password string) error {
	if len(password) < 8 || len(password) > 72 {
		return errors.New("password must be 8–72 bytes")
	}
	hash, err := bcrypt.GenerateFromPassword([]byte(password), bcrypt.DefaultCost)
	if err != nil {
		return err
	}
	tx, err := database.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	result, err := tx.Exec("UPDATE users SET password_hash = ? WHERE username = ?", string(hash), username)
	if err != nil {
		return err
	}
	count, err := result.RowsAffected()
	if err != nil {
		return err
	}
	if count != 1 {
		return fmt.Errorf("user %q not found", username)
	}
	_, err = tx.Exec(`INSERT INTO user_security (user_id, user_handle, password_enabled)
		SELECT id, randomblob(32), 1 FROM users WHERE username = ?
		ON CONFLICT(user_id) DO UPDATE SET password_enabled = 1`, username)
	if err != nil {
		return err
	}
	_, err = tx.Exec(`INSERT INTO auth_token_versions (user_id, version)
		SELECT id, 1 FROM users WHERE username = ?
		ON CONFLICT(user_id) DO UPDATE SET version = version + 1`, username)
	if err != nil {
		return err
	}
	return tx.Commit()
}

type Claims struct {
	ID           int    `json:"id"`
	Role         string `json:"role"`
	LoginMethod  string `json:"login_method,omitempty"`
	Username     string `json:"username,omitempty"`
	TokenVersion int64  `json:"token_version,omitempty"`
	jwt.RegisteredClaims
}

var ErrAlreadyInitialized = errors.New("System already initialized")
var ErrInvalidCredentials = errors.New("invalid username or password")

func NewService(secret string) *Service {
	return &Service{jwtSecret: []byte(secret)}
}

// HasAdmin 检查系统是否已完成首次初始化
func (s *Service) HasAdmin() (bool, error) {
	var count int
	err := consts.DB.QueryRow("SELECT COUNT(*) FROM users WHERE role = 'admin'").Scan(&count)
	return count > 0, err
}

// SetupAdmin 首次安装时创建唯一管理员
func (s *Service) SetupAdmin(username, password string) error {
	exists, err := s.HasAdmin()
	if err != nil {
		return err
	}
	if exists {
		return ErrAlreadyInitialized
	}
	hash, err := bcrypt.GenerateFromPassword([]byte(password), bcrypt.DefaultCost)
	if err != nil {
		return err
	}
	tx, err := consts.DB.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	_, err = tx.Exec(
		"INSERT INTO users (username, password_hash, role) VALUES (?, ?, 'admin')",
		username,
		string(hash),
	)
	if err != nil {
		return err
	}
	_, err = tx.Exec("INSERT INTO user_security (user_id, user_handle) SELECT id, randomblob(32) FROM users WHERE username = ?", username)
	if err != nil {
		return err
	}
	return tx.Commit()
}

// LoginWithUser 验证密码并返回令牌、账户 ID 与实际角色。
func (s *Service) LoginWithUser(username, password string) (string, int, string, error) {
	var hash, role string
	var id int
	var version int64
	err := consts.DB.QueryRow(`SELECT u.password_hash, u.id, u.role, COALESCE(v.version, 0)
		FROM users u JOIN user_security s ON s.user_id = u.id
		LEFT JOIN auth_token_versions v ON v.user_id = u.id
		WHERE u.username = ? AND u.role IN ('admin', 'viewer') AND s.password_enabled = 1`, username).Scan(&hash, &id, &role, &version)
	if err != nil {
		if errors.Is(err, sql.ErrNoRows) {
			return "", 0, "", ErrInvalidCredentials
		}
		return "", 0, "", err
	}
	if err := bcrypt.CompareHashAndPassword([]byte(hash), []byte(password)); err != nil {
		if errors.Is(err, bcrypt.ErrMismatchedHashAndPassword) {
			return "", 0, "", ErrInvalidCredentials
		}
		return "", 0, "", err
	}
	token, err := s.signJWT(id, role, username, "password", version, 7*24*time.Hour)
	if err != nil {
		return "", 0, "", err
	}
	return token, id, role, nil
}

// Login 验证密码并按账户角色签发令牌。
func (s *Service) Login(username, password string) (string, error) {
	token, _, _, err := s.LoginWithUser(username, password)
	return token, err
}

// IssueTokenForUser signs a 7-day JWT for an existing user without a password
// challenge. Used by trusted server-side flows such as mobile pairing.
func (s *Service) IssueTokenForUser(id int, username, loginMethod string) (string, int64, string, error) {
	var role string
	var version int64
	err := consts.DB.QueryRow(`SELECT u.role, COALESCE(v.version, 0) FROM users u
		LEFT JOIN auth_token_versions v ON v.user_id = u.id
		WHERE u.id = ? AND u.username = ? AND u.role IN ('admin', 'viewer')`, id, username).Scan(&role, &version)
	if err != nil {
		return "", 0, "", err
	}
	ttl := 7 * 24 * time.Hour
	token, err := s.signJWT(id, role, username, loginMethod, version, ttl)
	if err != nil {
		return "", 0, "", err
	}
	return token, int64(ttl / time.Second), role, nil
}

func (s *Service) LoginWithPasskey(id int, username string) (string, error) {
	var version int64
	err := consts.DB.QueryRow(`SELECT COALESCE(v.version, 0) FROM users u
		LEFT JOIN auth_token_versions v ON v.user_id = u.id
		WHERE u.id = ? AND u.username = ? AND u.role = 'admin'`, id, username).Scan(&version)
	if err != nil {
		return "", err
	}
	return s.signJWT(id, "admin", username, "passkey", version, 7*24*time.Hour)
}

// CreateShareLink 生成临时观看链接 Token
// func (s *Service) CreateShareLink(duration time.Duration) (string, error) {
// 	b := make([]byte, 16)
// 	rand.Read(b)
// 	token := hex.EncodeToString(b)
// 	expiresAt := time.Now().Add(duration)
// 	_, err := s.db.Exec("INSERT INTO share_links (token, expires_at) VALUES (?, ?)", token, expiresAt)
// 	return token, err
// }

func (s *Service) signJWT(ID int, role, username, loginMethod string, version int64, duration time.Duration) (string, error) {
	now := time.Now()

	claims := Claims{
		ID:           ID,
		Role:         role,
		Username:     username,
		LoginMethod:  loginMethod,
		TokenVersion: version,
		RegisteredClaims: jwt.RegisteredClaims{
			Issuer:    "scrmux",
			IssuedAt:  jwt.NewNumericDate(now),
			ExpiresAt: jwt.NewNumericDate(now.Add(duration)),
		},
	}

	token := jwt.NewWithClaims(jwt.SigningMethodHS256, claims)
	return token.SignedString(s.jwtSecret)
}
