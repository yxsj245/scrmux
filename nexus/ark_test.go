package nexus

import "testing"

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
