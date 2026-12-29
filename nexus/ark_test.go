package nexus

import (
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

func TestArkResizeSignaling(t *testing.T) {
	for _, protocol := range []string{"websocket", "webrtc"} {
		t.Run(protocol, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				conn, err := (&websocket.Upgrader{}).Upgrade(w, r, nil)
				if err != nil {
					t.Error(err)
					return
				}
				defer conn.Close()
				v := &ViewSession{ConnectionConfig: ConnectionConfig{Protocol: protocol, WSConn: conn}}
				v.readWebSocketControlMessages(&Nexus{})
			}))
			defer server.Close()
			client, _, err := websocket.DefaultDialer.Dial("ws"+server.URL[4:], nil)
			if err != nil {
				t.Fatal(err)
			}
			defer client.Close()
			client.SetReadDeadline(time.Now().Add(3 * time.Second))
			if err := client.WriteMessage(websocket.TextMessage, []byte("ark-size:2320x1080")); err != nil {
				t.Fatal(err)
			}
			var reply map[string]string
			if err := client.ReadJSON(&reply); err != nil || reply["status"] != "error" || reply["message"] != "仅主会话可修改物理显示尺寸" {
				t.Fatal("信令未拒绝未绑定会话的尺寸请求", err, reply)
			}
		})
	}
}

func TestArkResizeRejectViewer(t *testing.T) {
	v := &ViewSession{SessionID: "guest", Permission: 7}
	b := &remoteBinding{masterSessionID: "host", viewers: map[string]*ViewSession{"guest": v}}
	n := &Nexus{bindings: map[string]*remoteBinding{"device": b}, sessionToRemote: map[string]string{"guest": "device"}}
	if err := n.resizeArk(v, "2320x1080"); err == nil || err.Error() != "仅主会话可修改物理显示尺寸" {
		t.Fatal("非主会话未被拦截", err)
	}
}

func TestConcurrentPreparation(t *testing.T) {
	n := &Nexus{bindings: map[string]*remoteBinding{"other": {}}}
	n.starting.Store("phone", struct{}{})
	if first, err := n.ConnectToRemote("phone", nil); first || err == nil {
		t.Fatal("重复的开机请求未被拦截")
	}
	for range 2 {
		if first, err := n.ConnectToRemote("other", nil); first || err != nil {
			t.Fatal("加入其它现有串流不应受开机影响", err)
		}
	}
}
