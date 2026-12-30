package main

import (
	"context"
	"encoding/json"
	"log"
	"net/url"
	"os"
	"strings"
	"time"

	"github.com/hygkui/v5vpn-rea-client/internal/protocol"
)

const (
	labHost     = "192.168.16.235"
	labPort     = 80
	labAddress  = labHost + ":80"
	labLoginURL = "http://" + labHost + "/gzc_index/index.aspx"
)

func cookieValueOK(s string) bool {
	// The gateway uses comma-separated session IDs. Preserve their raw form
	// for CONNECT, as in the protocol package's cookie transport.
	if s == "" || strings.ContainsAny(s, "\";\\") {
		return false
	}
	for i := 0; i < len(s); i++ {
		if s[i] < 0x21 || s[i] > 0x7e {
			return false
		}
	}
	return true
}

func labTarget(addr string) bool {
	return addr == labHost || addr == labHost+"-"+labHost
}

// A web bookmark, an address range, or a grant for a different port is
// insufficient. Both address representations must agree when both are present.
func authorizedLab(resources []protocol.TCPUDPResource, session string) route {
	if !cookieValueOK(session) {
		return route{}
	}
	for _, r := range resources {
		if r.Status != "1" || r.IsTCP != "1" || !cookieValueOK(r.MapID) || !permits(r.Port, labPort) {
			continue
		}
		if !strings.Contains(r.Name, "实验") && !strings.Contains(r.Name, "实训") &&
			!strings.Contains(r.Name, "實驗") && !strings.Contains(asciiLowerString(r.Name), "lab") {
			continue
		}
		if (len(r.IPConfigs) == 0 && labTarget(r.Addr)) ||
			(len(r.IPConfigs) == 1 && labTarget(r.IPConfigs[0].Addr) && (r.Addr == "" || labTarget(r.Addr))) {
			return route{labPort, r.MapID, session}
		}
	}
	return route{}
}

func verifyLabLoginHTML(body []byte) bool {
	base, _ := url.Parse(labLoginURL)
	required := map[string]string{
		"UserName": "text", "PassWord": "password", "txtIdentifyingCode": "text",
		"__VIEWSTATE": "hidden", "btnLogin": "submit",
	}
	var seen map[string]bool
	return scanActiveTags(body, func(tag string, closing bool, raw string) bool {
		if tag == "form" {
			if closing {
				ok := len(seen) == len(required)
				seen = nil
				return ok
			}
			seen = nil
			attrs := parseHTMLTagAttrs(raw)
			action := strings.TrimSpace(attrs["action"])
			dest, err := base.Parse(action)
			if err == nil && action != "" && dest.String() == labLoginURL &&
				strings.EqualFold(attrs["method"], "post") {
				seen = make(map[string]bool)
			}
		} else if seen != nil && tag == "input" && !closing {
			attrs := parseHTMLTagAttrs(raw)
			if expected, ok := required[attrs["name"]]; ok && strings.EqualFold(attrs["type"], expected) {
				seen[attrs["name"]] = true
			}
		}
		return false
	})
}

type labStatus struct {
	Authorized      bool   `json:"authorized"`
	Online          bool   `json:"online"`
	CheckedAt       int64  `json:"checked_at"`
	LatencyMs       int64  `json:"latency_ms"`
	ValidationLevel string `json:"validation_level"`
	Reason          string `json:"reason"`
}

type labEndpoint struct {
	routeGroup
	statusPath string
	probe      func(context.Context, route) (bool, string)
}

func (lab *labEndpoint) publish(status labStatus) bool {
	status.CheckedAt = time.Now().Unix()
	status.ValidationLevel = validationLevelStrictForm
	b, _ := json.Marshal(status)
	tmp := lab.statusPath + ".new"
	if os.WriteFile(tmp, b, 0640) != nil || os.Rename(tmp, lab.statusPath) != nil {
		// Never terminate the academic worker on an isolated lab error.
		lab.paused.Store(true)
		// A previous successful probe must not outlive a publication failure.
		if err := os.Remove(lab.statusPath); err != nil && !os.IsNotExist(err) {
			log.Print("cannot clear previous lab status")
		}
		log.Print("lab status unavailable")
		return false
	}
	return true
}

// Withdraw changed grants before the probe starts. Never interrupt an existing
// transfer just because a refresh returned the same grant.
func (lab *labEndpoint) refresh(ctx context.Context, grant route) bool {
	if old := lab.Load(); old == nil || old.routes[labPort] != grant || ctx.Err() != nil {
		lab.paused.Store(true)
		lab.replace(ctx, nil)
		if grant.port != labPort || ctx.Err() != nil {
			lab.publish(labStatus{Reason: "实验站授权不可用"})
			return false
		}
		lab.publish(labStatus{Authorized: true, Reason: "等待实验站探活"})
	}
	start := time.Now()
	ok, reason := lab.probe(ctx, grant)
	if ctx.Err() != nil {
		lab.replace(ctx, nil)
		lab.publish(labStatus{Reason: "实验站授权不可用"})
		return false
	}
	if !ok {
		lab.paused.Store(true)
		lab.publish(labStatus{Authorized: true, Reason: reason})
		return false
	}
	lab.replace(ctx, table{labPort: grant})
	if !lab.publish(labStatus{Authorized: true, Online: true, LatencyMs: time.Since(start).Milliseconds()}) {
		return false
	}
	lab.paused.Store(false)
	return true
}
