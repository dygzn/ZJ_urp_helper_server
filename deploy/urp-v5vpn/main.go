// Fixed URP and lab service using the audited V5VPN protocol package at the revision in build.sh.
// The UI, password store, updater, general proxy and IPsec helpers are not linked.
package main

import (
	"bufio"
	"context"
	"crypto/tls"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"html"
	"io"
	"log"
	"maps"
	"net"
	"net/http"
	"net/url"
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
	gateway                   = "223.112.21.198"
	campus                    = "192.168.16.207"
	runtimeDir                = "/run/urp-v5vpn"
	validationLevelStrictForm = "strict_form"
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

// Each service owns its own grant lifetime and connection budget. Changing
// a lab grant must not disconnect academic traffic, or vice versa.
type routeGroup struct {
	atomic.Pointer[mappings]
	capacity chan struct{}
	paused   atomic.Bool
}

var active = routeGroup{capacity: make(chan struct{}, 64)}
var labActive = labEndpoint{
	routeGroup: routeGroup{capacity: make(chan struct{}, 8)},
	statusPath: runtimeDir + "/lab.json",
	probe:      probe,
}

// A single supervisor owns publications. A change invalidates even established connections.
func (group *routeGroup) replace(ctx context.Context, t table) {
	prev := group.Load()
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
	group.Store(next)
}

// The admission gate is independent of grant lifetime. Pausing new requests
// must not cancel an upload that may already have reached the lab.
func (group *routeGroup) accepting() *mappings {
	t := group.Load()
	if t == nil || group.paused.Load() || t.ctx.Err() != nil {
		return nil
	}
	return t
}

func permits(spec string, port int) bool {
	if (port != labPort && (port < 9001 || port > 9004)) || len(spec) > 1024 {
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

func (r route) address() string {
	if r.port == labPort {
		return labAddress
	}
	return net.JoinHostPort(campus, strconv.Itoa(r.port))
}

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

func (group *routeGroup) forward(ctx context.Context, local net.Conn, r route) {
	defer func() { local.Close(); <-group.capacity }()
	remote, err := r.dial(ctx)
	if err != nil {
		return
	}
	defer remote.Close()
	if ctx.Err() != nil {
		return
	}
	deadline := time.Now().Add(2 * time.Minute)
	if r.port == labPort {
		// Large uploads need time to send the body before the 120s read budget.
		deadline = time.Now().Add(10 * time.Minute)
	}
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

func (group *routeGroup) listen(port int, path string) (net.Listener, error) {
	if err := os.Remove(path); err != nil && !os.IsNotExist(err) {
		return nil, err
	}
	ln, err := net.Listen("unix", path)
	if err != nil {
		return nil, err
	}
	if err := os.Chmod(path, 0660); err != nil {
		ln.Close()
		return nil, err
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
			t := group.accepting()
			if t != nil {
				if r, ok := t.routes[port]; ok {
					select {
					case group.capacity <- struct{}{}:
						go group.forward(t.ctx, c, r)
						continue
					default:
					}
				}
			}
			c.Close()
		}
	}()
	return ln, nil
}

func normalizedOrigin(rawURL string) (string, string, int, bool) {
	parsed, err := url.Parse(strings.TrimSpace(rawURL))
	if err != nil {
		return "", "", 0, false
	}
	scheme := strings.ToLower(parsed.Scheme)
	if scheme != "http" && scheme != "https" {
		return "", "", 0, false
	}
	host := strings.ToLower(parsed.Hostname())
	if host == "" {
		return "", "", 0, false
	}
	port := 80
	if scheme == "https" {
		port = 443
	}
	if p := parsed.Port(); p != "" {
		n, convErr := strconv.Atoi(p)
		if convErr != nil || n <= 0 || n > 65535 {
			return "", "", 0, false
		}
		port = n
	}
	return scheme, host, port, true
}

func isValidLoginAction(action, targetURL string) bool {
	cleaned := strings.TrimSpace(action)
	if cleaned == "" {
		return false
	}
	parsed, err := url.Parse(cleaned)
	if err != nil {
		return false
	}
	if parsed.Scheme != "" || parsed.Host != "" {
		scheme := strings.ToLower(parsed.Scheme)
		if scheme != "http" && scheme != "https" {
			return false
		}
		ts, th, tp, tok := normalizedOrigin(targetURL)
		as, ah, ap, aok := normalizedOrigin(cleaned)
		if !tok || !aok || ts != as || th != ah || tp != ap {
			return false
		}
	}
	p := strings.ToLower(strings.TrimSpace(parsed.Path))
	if p == "" {
		return false
	}
	return p == "loginaction.do" || strings.HasSuffix(p, "/loginaction.do")
}

func isHTMLSpace(b byte) bool {
	return b == ' ' || b == '\t' || b == '\n' || b == '\r' || b == '\f'
}

// asciiLowerString folds only ASCII 'A'-'Z' to 'a'-'z', guaranteeing 1:1 byte
// length with the input for arbitrary UTF-8 (e.g. U+212A Kelvin sign) and GBK bytes.
func asciiLowerString(s string) string {
	out := make([]byte, len(s))
	for i := 0; i < len(s); i++ {
		b := s[i]
		if b >= 'A' && b <= 'Z' {
			b += 'a' - 'A'
		}
		out[i] = b
	}
	return string(out)
}

func parseHTMLTagAttrs(tagBody string) map[string]string {
	attrs := make(map[string]string)
	i, n := 0, len(tagBody)
	for i < n {
		for i < n && (isHTMLSpace(tagBody[i]) || tagBody[i] == '/') {
			i++
		}
		if i >= n {
			break
		}
		nameStart := i
		for i < n && !isHTMLSpace(tagBody[i]) && tagBody[i] != '=' && tagBody[i] != '/' && tagBody[i] != '>' {
			i++
		}
		name := asciiLowerString(tagBody[nameStart:i])
		for i < n && isHTMLSpace(tagBody[i]) {
			i++
		}
		val := ""
		if i < n && tagBody[i] == '=' {
			i++
			for i < n && isHTMLSpace(tagBody[i]) {
				i++
			}
			if i < n && (tagBody[i] == '"' || tagBody[i] == '\'') {
				quote := tagBody[i]
				i++
				valStart := i
				for i < n && tagBody[i] != quote {
					i++
				}
				val = tagBody[valStart:i]
				if i < n {
					i++
				}
			} else {
				valStart := i
				for i < n && !isHTMLSpace(tagBody[i]) && tagBody[i] != '>' {
					i++
				}
				val = tagBody[valStart:i]
			}
		}
		if name != "" {
			if _, exists := attrs[name]; !exists {
				attrs[name] = html.UnescapeString(val)
			}
		}
	}
	return attrs
}

func findTagEnd(s string, start int) int {
	var quote byte
	for i := start; i < len(s); i++ {
		c := s[i]
		if quote != 0 {
			if c == quote {
				quote = 0
			}
			continue
		}
		if c == '"' || c == '\'' {
			quote = c
			continue
		}
		if c == '>' {
			return i
		}
	}
	return -1
}

func findClosingRawTag(lower string, from int, tagName string) int {
	if from >= len(lower) {
		return len(lower)
	}
	needle := "</" + tagName
	pos := from
	for pos < len(lower) {
		idx := strings.Index(lower[pos:], needle)
		if idx < 0 {
			return len(lower)
		}
		abs := pos + idx
		after := abs + len(needle)
		if after >= len(lower) || isHTMLSpace(lower[after]) || lower[after] == '>' || lower[after] == '/' {
			end := strings.IndexByte(lower[after:], '>')
			if end < 0 {
				return len(lower)
			}
			return after + end + 1
		}
		pos = after
	}
	return len(lower)
}

// verifyLoginPageHTML strictly verifies an active (non-commented, non-script/style,
// non-template/noscript) <form name="loginForm" action="...loginAction.do"> matching targetURL origin.
func verifyLoginPageHTML(body []byte, targetURL string) bool {
	return scanActiveTags(body, func(name string, closing bool, raw string) bool {
		if closing || name != "form" {
			return false
		}
		attrs := parseHTMLTagAttrs(raw)
		return attrs["name"] == "loginForm" && isValidLoginAction(attrs["action"], targetURL)
	})
}

// Visit active markup only, without decoding or storing page contents.
func scanActiveTags(body []byte, match func(string, bool, string) bool) bool {
	s := string(body)
	lower := asciiLowerString(s)
	inertDepth := 0
	i, n := 0, len(s)
	for i < n {
		lt := strings.IndexByte(s[i:], '<')
		if lt < 0 {
			break
		}
		i += lt
		if strings.HasPrefix(s[i:], "<!--") {
			end := strings.Index(s[i+4:], "-->")
			if end < 0 {
				break
			}
			i += 4 + end + 3
			continue
		}
		if i+1 >= n {
			break
		}
		if s[i+1] == '!' || s[i+1] == '?' {
			end := strings.IndexByte(s[i+2:], '>')
			if end < 0 {
				break
			}
			i += 2 + end + 1
			continue
		}
		closing := false
		j := i + 1
		if s[j] == '/' {
			closing = true
			j++
		}
		nameStart := j
		for j < n && ((lower[j] >= 'a' && lower[j] <= 'z') || (lower[j] >= '0' && lower[j] <= '9') || lower[j] == '-' || lower[j] == ':') {
			j++
		}
		if j == nameStart {
			i++
			continue
		}
		tagName := lower[nameStart:j]
		tagEnd := findTagEnd(s, j)
		if tagEnd < 0 {
			break
		}
		if !closing && (tagName == "script" || tagName == "style" || tagName == "textarea" || tagName == "title") {
			i = findClosingRawTag(lower, tagEnd+1, tagName)
			continue
		}
		if tagName == "template" || tagName == "noscript" {
			if closing {
				if inertDepth > 0 {
					inertDepth--
				}
			} else {
				inertDepth++
			}
			i = tagEnd + 1
			continue
		}
		if inertDepth == 0 && match(tagName, closing, s[j:tagEnd]) {
			return true
		}
		i = tagEnd + 1
	}
	return false
}

func probe(ctx context.Context, r route) (bool, string) {
	return probeOver(ctx, r, r.dial)
}

func probeOver(ctx context.Context, r route, dial func(context.Context) (net.Conn, error)) (bool, string) {
	cl := http.Client{
		Timeout:       10 * time.Second,
		Transport:     &http.Transport{DisableKeepAlives: true, DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) { return dial(ctx) }},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	targetURL := "http://" + r.address() + "/"
	if r.port == labPort {
		targetURL = labLoginURL
	}
	req, _ := http.NewRequestWithContext(ctx, "GET", targetURL, nil)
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
	if r.port == labPort {
		if !verifyLabLoginHTML(body) {
			return false, "响应内容不是实验站登录页"
		}
		return true, ""
	}
	if verifyLoginPageHTML(body, targetURL) {
		return true, ""
	}
	return false, "响应内容不是教务登录页"
}

type portDetail struct {
	Status          string `json:"status"`
	LatencyMs       *int64 `json:"latency_ms"`
	CheckedAt       int64  `json:"checked_at"`
	Reason          string `json:"reason"`
	ValidationLevel string `json:"validation_level,omitempty"`
}

func buildStatusPayload(ports []int, latency int64, details map[string]portDetail, checkedAt int64) []byte {
	return buildStatusPayloadWithSession(ports, latency, details, checkedAt, 0)
}

func buildStatusPayloadWithSession(ports []int, latency int64, details map[string]portDetail, checkedAt, sessionStartedAt int64) []byte {
	if ports == nil {
		ports = []int{}
	}
	if details == nil {
		details = map[string]portDetail{}
	}
	payload := map[string]any{
		"online":           len(ports) > 0,
		"ports":            ports,
		"latency_ms":       latency,
		"checked_at":       checkedAt,
		"validation_level": validationLevelStrictForm,
		"port_details":     details,
	}
	if sessionStartedAt > 0 {
		payload["session_started_at"] = sessionStartedAt
	}
	b, _ := json.Marshal(payload)
	return b
}

func publish(ports []int, latency int64, details map[string]portDetail, sessionStartedAt int64) {
	b := buildStatusPayloadWithSession(ports, latency, details, time.Now().Unix(), sessionStartedAt)
	tmp := runtimeDir + "/status.new"
	if os.WriteFile(tmp, b, 0640) != nil || os.Rename(tmp, runtimeDir+"/status.json") != nil {
		log.Fatal("status unavailable")
	}
}

func health(ctx context.Context, t table, sessionStartedAt int64) int {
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
				Status:          "ok",
				LatencyMs:       &ms,
				CheckedAt:       item.checkedAt,
				Reason:          "",
				ValidationLevel: validationLevelStrictForm,
			}
		} else {
			details[key] = portDetail{
				Status:          "failed",
				LatencyMs:       nil,
				CheckedAt:       item.checkedAt,
				Reason:          item.reason,
				ValidationLevel: validationLevelStrictForm,
			}
		}
	}
	slices.Sort(ports)
	if len(ports) > 0 {
		total /= int64(len(ports))
	}
	publish(ports, total, details, sessionStartedAt)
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

// One session serves two distinct, independently probed and published grants.
type grants struct {
	academic table
	lab      route
}

func sessionGrants(resources []protocol.TCPUDPResource, session string, labEnabled bool) grants {
	g := grants{academic: authorized(resources, session)}
	if labEnabled {
		g.lab = authorizedLab(resources, session)
	}
	return g
}

func (g grants) empty() bool {
	return len(g.academic) == 0 && g.lab.port == 0
}

func (g grants) refresh(ctx context.Context, sessionStartedAt int64) bool {
	active.replace(ctx, g.academic)
	labReady := make(chan bool, 1)
	go func() { labReady <- labActive.refresh(ctx, g.lab) }()
	n := health(ctx, g.academic, sessionStartedAt)
	return <-labReady || n != 0
}

func clearGrants(ctx context.Context) {
	active.replace(ctx, nil)
	labActive.refresh(ctx, route{})
	publish(nil, 0, nil, 0)
}

func run(ctx context.Context, user, pass string, labEnabled bool) (time.Duration, bool) {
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
	defer clearGrants(ctx)
	t := sessionGrants(info.ResourceList.TCPUDPResources, client.SessionID, labEnabled)
	if t.empty() {
		log.Print("no eligible resources")
		return 0, true
	}
	start := time.Now()
	sessionStartedAt := start.Unix()
	failures, stale := 0, 0
	for {
		if !t.refresh(ctx, sessionStartedAt) {
			failures++
		} else {
			failures = 0
		}
		if failures >= 2 {
			log.Print("all service probes failed twice; renewing session")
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
			next := sessionGrants(refreshed.ResourceList.TCPUDPResources, client.SessionID, labEnabled)
			if next.empty() {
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
	clearGrants(ctx)
	for port := 9001; port <= 9004; port++ {
		ln, err := active.listen(port, fmt.Sprintf("%s/%d.sock", runtimeDir, port))
		if err != nil {
			log.Fatal("cannot open private academic socket")
		}
		defer ln.Close()
	}
	labListener, err := labActive.listen(labPort, runtimeDir+"/lab.sock")
	if err != nil {
		log.Print("lab socket unavailable")
	} else {
		defer labListener.Close()
	}
	delay := 30 * time.Second
	for ctx.Err() == nil {
		lifetime, stop := run(ctx, user, pass, labListener != nil)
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
