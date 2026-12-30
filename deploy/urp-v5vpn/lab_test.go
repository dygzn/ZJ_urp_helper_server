package main

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/hygkui/v5vpn-rea-client/internal/protocol"
)

func TestLabGrantIsExactAndSeparate(t *testing.T) {
	lab := protocol.TCPUDPResource{Name: "实验教学", IsTCP: "1", Status: "1", MapID: "lab-id", Port: "80", Addr: labHost}
	urp := protocol.TCPUDPResource{Name: "教务", IsTCP: "1", Status: "1", MapID: "urp-id", Port: "1-65535", Addr: campus}
	const session = "synthetic,comma,session"
	g := sessionGrants([]protocol.TCPUDPResource{lab, urp}, session, true)
	if g.empty() || len(g.academic) != 4 || g.academic[labPort].id != "" || g.lab.id != "lab-id" ||
		g.lab.session != session || g.academic[9002].session != session ||
		g.lab.address() != "192.168.16.235:80" || g.academic[9002].address() != "192.168.16.207:9002" {
		t.Fatal("unexpected split of authorized services")
	}
	if !sessionGrants([]protocol.TCPUDPResource{lab}, "session", false).empty() {
		t.Fatal("lab grant accepted without a listener")
	}
	for _, name := range []string{"实验管理", "实训", "實驗", "LAB System"} {
		r := lab
		r.Name, r.Addr, r.Port = name, "", "79-81;9001"
		r.IPConfigs = []protocol.TCPUDPIp{{Addr: labHost + "-" + labHost}}
		single := sessionGrants([]protocol.TCPUDPResource{r}, "test", true)
		if single.empty() || len(single.academic) != 0 || single.lab.port != labPort {
			t.Fatalf("failed lab-only grant for %s", name)
		}
	}
	for _, mutate := range []func(*protocol.TCPUDPResource){
		func(r *protocol.TCPUDPResource) { r.IsTCP = "0" },
		func(r *protocol.TCPUDPResource) { r.Status = "0" },
		func(r *protocol.TCPUDPResource) { r.MapID = "" },
		func(r *protocol.TCPUDPResource) { r.MapID = "invalid\r\nheader" },
		func(r *protocol.TCPUDPResource) { r.Name = "教务" },
		func(r *protocol.TCPUDPResource) { r.Port = "8080;9001-9004" },
		func(r *protocol.TCPUDPResource) { r.Addr = labHost + "-192.168.16.236" },
		func(r *protocol.TCPUDPResource) { r.Addr = campus },
		func(r *protocol.TCPUDPResource) { r.IPConfigs = []protocol.TCPUDPIp{{Addr: campus}} },
		func(r *protocol.TCPUDPResource) { r.IPConfigs = []protocol.TCPUDPIp{{Addr: labHost}, {Addr: campus}} },
		func(r *protocol.TCPUDPResource) { r.IPConfigs = []protocol.TCPUDPIp{{Addr: labHost}}; r.Addr = campus },
	} {
		bad := lab
		mutate(&bad)
		if authorizedLab([]protocol.TCPUDPResource{bad}, "session").port != 0 {
			t.Fatal("accepted an unauthorized lab target")
		}
	}
	for _, session := range []string{"", "\r\n", "a;b", "session id", "foo\x00bar"} {
		if authorizedLab([]protocol.TCPUDPResource{lab}, session).port != 0 {
			t.Fatal("invalid session granted access")
		}
	}
}

const validLabForm = `<form method="post" action="./index.aspx">
	<input type='hidden' name='__VIEWSTATE'>
	<input name="UserName" type="text">
	<input NAME="PassWord" TYPE="password">
	<input name="txtIdentifyingCode" type="text">
	<input type="submit" name="btnLogin">
</form>`

func TestLabLoginRequiresOneActiveForm(t *testing.T) {
	if !verifyLabLoginHTML([]byte(validLabForm)) || !verifyLabLoginHTML([]byte(strings.Replace(validLabForm, "./index.aspx", labLoginURL, 1))) {
		t.Fatal("valid lab form failed")
	}
	for _, bad := range []string{
		"<script>" + validLabForm + "</script>", "<!--" + validLabForm + "-->", "<template>" + validLabForm + "</template>",
		"<textarea>" + validLabForm + "</textarea>", "<noscript>" + validLabForm + "</noscript>",
		strings.Replace(validLabForm, "./index.aspx", "http://other.invalid/gzc_index/index.aspx", 1),
		strings.Replace(validLabForm, "./index.aspx", "./other.aspx", 1),
		strings.Replace(validLabForm, "post", "get", 1),
		strings.Replace(validLabForm, "password", "text", 1),
		strings.Replace(validLabForm, "__VIEWSTATE", "other", 1),
		strings.Replace(validLabForm, "txtIdentifyingCode", "other", 1),
		strings.Replace(validLabForm, "<input type=\"submit\"", "</form><form method=post action=./index.aspx><input type=\"submit\"", 1),
		strings.Replace(validLabForm, "</form>", "", 1),
		`<form name="loginForm" action="loginAction.do"></form>`,
	} {
		if verifyLabLoginHTML([]byte(bad)) {
			t.Errorf("invalid form accepted: %q", bad)
		}
	}
}

func TestLabProbeUsesOnlyFixedLoginGET(t *testing.T) {
	for _, tc := range []struct {
		code int
		body string
		want bool
	}{
		{200, validLabForm, true}, {200, "maintenance", false}, {302, validLabForm, false}, {503, validLabForm, false},
	} {
		client, server := net.Pipe()
		done := make(chan struct{})
		go func() {
			defer close(done)
			defer server.Close()
			request, err := http.ReadRequest(bufio.NewReader(server))
			if err != nil {
				t.Error(err)
				return
			}
			if request.Method != "GET" || request.Host != labHost || request.RequestURI != "/gzc_index/index.aspx" || request.Header.Get("Cookie") != "" {
				t.Error("lab probe sent incorrect request")
			}
			fmt.Fprintf(server, "HTTP/1.1 %d %s\r\nLocation: http://other.invalid/\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s", tc.code, http.StatusText(tc.code), len(tc.body), tc.body)
		}()
		ok, reason := probeOver(context.Background(), route{labPort, "sample-id", "sample-session"}, func(context.Context) (net.Conn, error) { return client, nil })
		client.Close()
		<-done
		if ok != tc.want || (reason == "") != tc.want {
			t.Fatalf("HTTP %d: unexpected probe result %v %q", tc.code, ok, reason)
		}
	}
}

func TestLabRefreshSeparatesHealthAndRevocation(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	academic := new(routeGroup)
	academic.replace(ctx, table{9001: {9001, "academic-id", "session"}})
	academicGrant := academic.Load()
	lab := &labEndpoint{statusPath: filepath.Join(t.TempDir(), "lab.json")}
	r := route{labPort, "lab-test-id", "sample-session"}
	calls := 0
	healthy := true
	lab.probe = func(_ context.Context, actual route) (bool, string) {
		calls++
		if actual != r {
			t.Fatal("wrong probe target")
		}
		if !healthy {
			return false, "实验站探活失败"
		}
		return true, ""
	}
	check := func(grant route, authorized, online bool) {
		t.Helper()
		if lab.refresh(ctx, grant) != online || (lab.accepting() != nil) != online {
			t.Fatal("incorrect active grant")
		}
		raw, err := os.ReadFile(lab.statusPath)
		if err != nil {
			t.Fatal(err)
		}
		var status labStatus
		if json.Unmarshal(raw, &status) != nil || status.Online != online || status.Authorized != authorized ||
			status.ValidationLevel != "strict_form" || status.CheckedAt < time.Now().Unix()-5 || (status.Reason == "") != online {
			t.Fatal("unexpected lab status")
		}
		if strings.Contains(string(raw), r.session) || strings.Contains(string(raw), r.id) {
			t.Fatal("status leaked grant")
		}
		if _, err := os.Stat(lab.statusPath + ".new"); !os.IsNotExist(err) {
			t.Fatal("incomplete publication")
		}
	}
	check(route{}, false, false)
	if calls != 0 {
		t.Fatal("attempted to probe an unauthorised resource")
	}
	check(r, true, true)
	first := lab.Load()
	check(r, true, true)
	if first.ctx.Err() != nil {
		t.Fatal("stable grant disconnected")
	}
	r.id = "updated-lab-id"
	check(r, true, true)
	if first.ctx.Err() == nil {
		t.Fatal("replaced grant retained")
	}
	second := lab.Load()
	healthy = false
	check(r, true, false)
	if second.ctx.Err() != nil || academicGrant.ctx.Err() != nil {
		t.Fatal("lab probe failure terminated a valid transfer")
	}
	healthy = true
	check(r, true, true)
	if lab.accepting() != second || second.ctx.Err() != nil {
		t.Fatal("unchanged grant did not resume in place")
	}
	academic.replace(ctx, nil)
	if second.ctx.Err() != nil {
		t.Fatal("academic revocation disconnected lab")
	}
	healthy = false
	check(r, true, false)
	check(route{}, false, false)
	if second.ctx.Err() == nil || lab.Load() != nil {
		t.Fatal("revoked lab grant still connected")
	}
	healthy = true
	check(r, true, true)
	latest := lab.Load()
	cancel()
	check(r, false, false)
	if latest.ctx.Err() == nil || lab.Load() != nil {
		t.Fatal("cancelled session retained lab grant")
	}
}

func TestLabPublicationFailurePausesWithoutCancellingUpload(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	lab := &labEndpoint{
		statusPath: filepath.Join(t.TempDir(), "lab.json"),
		probe:      func(context.Context, route) (bool, string) { return true, "" },
	}
	r := route{labPort, "map", "session"}
	if !lab.refresh(ctx, r) {
		t.Fatal("expected first publication to succeed")
	}
	inFlight := lab.accepting()
	// Fail the atomic write without relying on Unix permissions or user ID.
	if err := os.Mkdir(lab.statusPath+".new", 0700); err != nil {
		t.Fatal(err)
	}
	if lab.refresh(ctx, r) || lab.accepting() != nil || inFlight.ctx.Err() != nil {
		t.Fatal("publication failure should only stop new connections")
	}
	if _, err := os.Stat(lab.statusPath); !os.IsNotExist(err) {
		t.Fatal("stale successful status survived a failed write")
	}
	if err := os.Remove(lab.statusPath + ".new"); err != nil {
		t.Fatal(err)
	}
	if !lab.refresh(ctx, r) || lab.accepting() != inFlight || inFlight.ctx.Err() != nil {
		t.Fatal("healthy publication did not resume admission")
	}
}
