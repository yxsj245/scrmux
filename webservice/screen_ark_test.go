package webservice

import (
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"testing/fstest"

	"github.com/gin-gonic/gin"
)

func TestArkScreen(t *testing.T) {
	wm := &WebMaster{staticFS: fstest.MapFS{"screen.html": {Data: []byte("<head></head>")}}}
	r := gin.New()
	r.GET("/screen/:remoteuuid", wm.serveScreen)
	t.Setenv("ARK_LOCAL_DEVICES", "")
	for _, test := range []struct {
		device, query, edge string
		want                bool
	}{
		{"", "", "2560", false},
		{"phone", "other", "2560", false},
		{"phone", "phone", "", true},
		{"phone", "phone", "2560", true},
		{"</script>", "</script>", "2560", true},
	} {
		t.Setenv("ARK_STRETCH_DEVICE", test.device)
		t.Setenv("ARK_LONG_EDGE", test.edge)
		w := httptest.NewRecorder()
		r.ServeHTTP(w, httptest.NewRequest("GET", "/screen/test?device_id="+url.QueryEscape(test.query), nil))
		body := w.Body.String()
		if w.Code != 200 || strings.Contains(body, `window.__SCRMUX_STRETCH__`) != test.want || strings.Contains(body, "long_edge") || strings.Count(body, "</script>") > 1 {
			t.Fatalf("投屏配置错误：%+v，响应 %d %s", test, w.Code, body)
		}
	}
}

func TestArkScreenManagedDevices(t *testing.T) {
	listPath := filepath.Join(t.TempDir(), "devices.list")
	if err := os.WriteFile(listPath, []byte("# 本机受管设备\n5557 box-Android12\n5558 box-Android13 # 行内注释\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("ARK_LOCAL_DEVICES", listPath)
	t.Setenv("ARK_STRETCH_DEVICE", "phone")
	wm := &WebMaster{staticFS: fstest.MapFS{"screen.html": {Data: []byte("<head></head>")}}}
	r := gin.New()
	r.GET("/screen/:remoteuuid", wm.serveScreen)
	for _, test := range []struct {
		query string
		want  bool
	}{
		{"", false},
		{"phone", false},
		{"127.0.0.1:5557", true},
		{"127.0.0.1:5558", true},
		{"127.0.0.1:5559", false},
		{"192.168.1.10:5557", false},
	} {
		w := httptest.NewRecorder()
		r.ServeHTTP(w, httptest.NewRequest("GET", "/screen/test?device_id="+url.QueryEscape(test.query), nil))
		body := w.Body.String()
		if w.Code != 200 || strings.Contains(body, `window.__SCRMUX_STRETCH__`) != test.want {
			t.Fatalf("新清单投屏配置错误：%+v，响应 %d %s", test, w.Code, body)
		}
	}
}
