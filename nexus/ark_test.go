package nexus

import "testing"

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
