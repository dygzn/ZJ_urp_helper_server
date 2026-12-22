// URP-only service using the audited V5VPN protocol package at the revision in build.sh.
// The UI, password store, updater, general proxy and IPsec helpers are not linked.
package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"maps"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/hygkui/v5vpn-rea-client/internal/protocol"
)

const (
	gateway    = "223.112.21.198"
	campus     = "192.168.16.207"
	runtimeDir = "/run/urp-v5vpn"
)

type route struct {
	port        int
	id, session string
}
type table map[int]route

type mappings struct {
	routes table
	ctx    context.Context
	cancel context.CancelFunc
}

var active atomic.Pointer[mappings]

// A single supervisor owns publications. A change invalidates even established connections.
func replaceMappings(ctx context.Context, t table) {
	prev := active.Load()
	if prev != nil && maps.Equal(prev.routes, t) {
		return
	}
	var next *mappings
	if len(t) > 0 {
		lifetime, cancel := context.WithCancel(ctx)
		next = &mappings{t, lifetime, cancel}
	}
	if prev != nil {
		prev.cancel()
	}
	active.Store(next)
}

var capacity = make(chan struct{}, 64)

func permits(spec string, port int) bool {
	if port < 9001 || port > 9004 || len(spec) > 1024 {
		return false
	}
	for _, item := range strings.FieldsFunc(spec, func(r rune) bool { return r == ';' || r == ',' }) {
		a, b, ranged := strings.Cut(strings.TrimSpace(item), "-")
		if !ranged {
			b = a
		}
		start, e1 := strconv.Atoi(strings.TrimSpace(a))
		end, e2 := strconv.Atoi(strings.TrimSpace(b))
		if e1 == nil && e2 == nil && start > 0 && start <= port && port <= end && end <= 65535 {
			return true
		}
	}
	return false
}

func authorized(resources []protocol.TCPUDPResource, session string) table {
	result := table{}
	if session == "" || strings.ContainsAny(session, "\r\n;") {
		return result
	}
	for _, r := range resources {
		target := r.Addr == campus && len(r.IPConfigs) == 0
		if len(r.IPConfigs) == 1 {
			addr := r.IPConfigs[0].Addr
			target = (addr == campus || addr == campus+"-"+campus) && (r.Addr == "" || r.Addr == campus)
		}
		if !target || !strings.Contains(r.Name, "教务") || r.Status != "1" || r.IsTCP != "1" ||
			r.MapID == "" || strings.ContainsAny(r.MapID, "\r\n;") {
			continue
		}
		for p := 9001; p <= 9004; p++ {
			if permits(r.Port, p) {
				result[p] = route{p, r.MapID, session}
			}
		}
	}
	return result
}

func (r route) address() string { return net.JoinHostPort(campus, strconv.Itoa(r.port)) }

// Same CONNECT wire format as upstream internal/proxy/tunnel.go. Both endpoints
// are fixed here; callers cannot supply a target or access a general proxy.
func (r route) dial(ctx context.Context) (net.Conn, error) {
	d := tls.Dialer{NetDialer: &net.Dialer{Timeout: 6 * time.Second}, Config: protocol.GatewayTLSConfig()}
	c, err := d.DialContext(ctx, "tcp", gateway+":6443")
	if err != nil {
		return nil, err
	}
	success := false
	defer func() {
		if !success {
			c.Close()
		}
	}()
	c.SetDeadline(time.Now().Add(8 * time.Second))
	addr := r.address()
	_, err = fmt.Fprintf(c, "CONNECT %s HTTP/1.1\r\nHost: %s\r\nCookie: MapID=%s; VSG_SESSIONID=%s\r\nUser-Agent: LeadSec VPN Client\r\n\r\n", addr, addr, r.id, r.session)
	if err != nil {
		return nil, err
	}
	reader := bufio.NewReader(c)
	resp, err := http.ReadResponse(reader, nil)
	if err != nil || resp.StatusCode != http.StatusOK || reader.Buffered() != 0 {
		return nil, errors.New("tunnel unavailable")
	}
	success = true
	c.SetDeadline(time.Time{})
	return c, nil
}

func forward(ctx context.Context, local net.Conn, r route) {
	defer func() { local.Close(); <-capacity }()
	remote, err := r.dial(ctx)
	if err != nil {
		return
	}
	defer remote.Close()
	if ctx.Err() != nil {
		return
	}
	deadline := time.Now().Add(2 * time.Minute)
	local.SetDeadline(deadline)
	remote.SetDeadline(deadline)
	done := make(chan struct{}, 2)
	copyTo := func(dst, src net.Conn) { io.Copy(dst, src); done <- struct{}{} }
	go copyTo(remote, local)
	go copyTo(local, remote)
	select {
	case <-done:
	case <-ctx.Done():
	}
}

func listen(port int) net.Listener {
	path := fmt.Sprintf("%s/%d.sock", runtimeDir, port)
	if err := os.Remove(path); err != nil && !os.IsNotExist(err) {
		log.Fatal("cannot clear stale socket")
	}
	ln, err := net.Listen("unix", path)
	if err != nil || os.Chmod(path, 0660) != nil {
		log.Fatal("cannot open private socket")
	}
	go func() {
		for {
			c, err := ln.Accept()
			if errors.Is(err, net.ErrClosed) {
				return
			}
			if err != nil {
				time.Sleep(time.Second)
				continue
			}
			t := active.Load()
			if t != nil {
				if r, ok := t.routes[port]; ok {
					select {
					case capacity <- struct{}{}:
						go forward(t.ctx, c, r)
						continue
					default:
					}
				}
			}
			c.Close()
		}
	}()
	return ln
}

func probe(ctx context.Context, r route) (bool, string) {
	cl := http.Client{
		Timeout:       10 * time.Second,
		Transport:     &http.Transport{DisableKeepAlives: true, DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) { return r.dial(ctx) }},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	req, _ := http.NewRequestWithContext(ctx, "GET", "http://"+r.address()+"/", nil)
	resp, err := cl.Do(req)
	if err != nil {
		return false, "V5VPN 隧道连接失败"
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 300 && resp.StatusCode < 400 {
		return false, fmt.Sprintf("返回重定向（HTTP %d），未跟随", resp.StatusCode)
	}
	if resp.StatusCode != 200 {
		return false, fmt.Sprintf("上游返回 HTTP %d", resp.StatusCode)
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 512*1024))
	if err != nil {
		return false, "读取响应内容失败"
	}
	body = bytes.ToLower(body)
	if bytes.Contains(body, []byte("loginform")) && bytes.Contains(body, []byte("loginaction.do")) {
		return true, ""
	}
	return false, "响应内容不是教务登录页"
}

type portDetail struct {
	Status    string `json:"status"`
	LatencyMs *int64 `json:"latency_ms"`
	CheckedAt int64  `json:"checked_at"`
	Reason    string `json:"reason"`
}

func buildStatusPayload(ports []int, latency int64, details map[string]portDetail, checkedAt int64) []byte {
	if ports == nil {
		ports = []int{}
	}
	if details == nil {
		details = map[string]portDetail{}
	}
	b, _ := json.Marshal(map[string]any{
		"online":       len(ports) > 0,
		"ports":        ports,
		"latency_ms":   latency,
		"checked_at":   checkedAt,
		"port_details": details,
	})
	return b
}

func publish(ports []int, latency int64, details map[string]portDetail) {
	b := buildStatusPayload(ports, latency, details, time.Now().Unix())
	tmp := runtimeDir + "/status.new"
	if os.WriteFile(tmp, b, 0640) != nil || os.Rename(tmp, runtimeDir+"/status.json") != nil {
		log.Fatal("status unavailable")
	}
}

func health(ctx context.Context, t table) int {
	type result struct {
		port      int
		ok        bool
		ms        int64
		checkedAt int64
		reason    string
	}
	ch := make(chan result, len(t))
	for _, r := range t {
		r := r
		go func() {
			then := time.Now()
			ok, reason := probe(ctx, r)
			elapsed := time.Since(then).Milliseconds()
			ch <- result{
				port:      r.port,
				ok:        ok,
				ms:        elapsed,
				checkedAt: time.Now().Unix(),
				reason:    reason,
			}
		}()
	}
	var total int64
	var ports []int
	details := make(map[string]portDetail, len(t))
	for range t {
		item := <-ch
		key := strconv.Itoa(item.port)
		if item.ok {
			ports = append(ports, item.port)
			total += item.ms
			ms := item.ms
			details[key] = portDetail{
				Status:    "ok",
				LatencyMs: &ms,
				CheckedAt: item.checkedAt,
				Reason:    "",
			}
		} else {
			details[key] = portDetail{
				Status:    "failed",
				LatencyMs: nil,
				CheckedAt: item.checkedAt,
				Reason:    item.reason,
			}
		}
	}
	slices.Sort(ports)
	if len(ports) > 0 {
		total /= int64(len(ports))
	}
	publish(ports, total, details)
	return len(ports)
}

func wait(ctx context.Context, d time.Duration) bool {
	select {
	case <-ctx.Done():
		return false
	case <-time.After(d):
		return true
	}
}

func run(ctx context.Context, user, pass string) (time.Duration, bool) {
	client := protocol.NewClient(gateway, 6443, 0, nil)
	client.HTTPClient.Timeout = 12 * time.Second
	client.HTTPClient.CheckRedirect = func(req *http.Request, via []*http.Request) error {
		if len(via) > 3 || req.Method != "GET" || req.URL.Scheme != "https" || req.URL.Host != gateway+":6443" || req.URL.User != nil {
			return http.ErrUseLastResponse
		}
		return nil
	}
	if _, err := client.Handshake(); err != nil {
		log.Print("gateway unavailable")
		return 0, false
	}
	info, err := client.Login(user, pass, "")
	if client.IsLoggedIn() {
		defer client.Logout()
	}
	if err != nil {
		var rejected *protocol.AuthError
		if errors.As(err, &rejected) {
			log.Print("authentication needs attention; automatic attempts suspended")
			return 0, true
		}
		log.Print("could not establish VPN session")
		return 0, false
	}
	defer func() { replaceMappings(ctx, nil); publish(nil, 0, nil) }()
	t := authorized(info.ResourceList.TCPUDPResources, client.SessionID)
	if len(t) == 0 {
		log.Print("no eligible academic resources")
		return 0, true
	}
	start := time.Now()
	failures, stale := 0, 0
	for {
		replaceMappings(ctx, t)
		count := health(ctx, t)
		if count == 0 {
			failures++
		} else {
			failures = 0
		}
		if failures >= 2 {
			log.Print("all academic probes failed twice; renewing session")
			break
		}
		if !wait(ctx, 60*time.Second) {
			break
		}
		// Re-evaluate permissions rather than keeping stale mappings indefinitely.
		refreshed, e := client.FetchIntegration()
		if e != nil {
			stale++
			if stale >= 2 {
				log.Print("authorization refresh failed twice; removing mappings")
				break
			}
		} else {
			stale = 0
			next := authorized(refreshed.ResourceList.TCPUDPResources, client.SessionID)
			if len(next) == 0 {
				log.Print("no authorized endpoints")
				return 0, true
			}
			t = next
		}
	}
	return time.Since(start), false
}

func main() {
	log.SetFlags(0)
	for _, key := range []string{"HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"} {
		os.Unsetenv(key)
	}
	data, err := os.ReadFile(filepath.Join(os.Getenv("CREDENTIALS_DIRECTORY"), "vpn"))
	if err != nil {
		log.Print("credential unavailable")
		os.Exit(78)
	}
	var user, pass string
	for _, line := range strings.Split(string(data), "\n") {
		name, v, ok := strings.Cut(strings.TrimPrefix(line, "env = "), "=")
		if !ok {
			continue
		}
		switch name {
		case "VPN_AUTH_USERNAME":
			user = v
		case "VPN_AUTH_PASSWORD":
			pass = v
		case "VPN_CERT_SHA256":
			pin, err := hex.DecodeString(strings.ReplaceAll(v, ":", ""))
			if err == nil && len(pin) == 32 {
				copy(protocol.Pin[:], pin)
			}
		}
	}
	if user == "" || pass == "" || protocol.Pin == [32]byte{} {
		log.Print("incomplete configuration")
		os.Exit(78)
	}
	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer cancel()
	publish(nil, 0, nil)
	for port := 9001; port <= 9004; port++ {
		defer listen(port).Close()
	}
	delay := 30 * time.Second
	for ctx.Err() == nil {
		lifetime, stop := run(ctx, user, pass)
		if stop {
			os.Exit(78)
		}
		if lifetime > 5*time.Minute {
			delay = 30 * time.Second
		}
		if !wait(ctx, delay) {
			return
		}
		delay = min(10*time.Minute, 2*delay)
	}
}
