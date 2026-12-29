package webservice

import (
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"testing/fstest"

	"github.com/gin-gonic/gin"
)

func TestArkScreen(t *testing.T) {
	wm := &WebMaster{staticFS: fstest.MapFS{"screen.html": {Data: []byte("<head></head>")}}}
	r := gin.New()
	r.GET("/screen/:remoteuuid", wm.serveScreen)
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
