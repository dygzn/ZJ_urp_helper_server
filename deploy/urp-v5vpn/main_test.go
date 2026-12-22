package main

import (
	"context"
	"encoding/json"
	"github.com/hygkui/v5vpn-rea-client/internal/protocol"
	"testing"
)

func TestAuthorized(t *testing.T) {
	r := protocol.TCPUDPResource{Name: "客户端教务", IsTCP: "1", Status: "1", MapID: "test", Port: "1-65535", Addr: campus}
	get := func(r protocol.TCPUDPResource) table { return authorized([]protocol.TCPUDPResource{r}, "session") }
	if len(get(r)) != 4 {
		t.Fatal("range not restricted to 4 endpoints")
	}
	for _, mutate := range []func(*protocol.TCPUDPResource){
		func(x *protocol.TCPUDPResource) { x.Status = "0" },
		func(x *protocol.TCPUDPResource) { x.IsTCP = "0" },
		func(x *protocol.TCPUDPResource) { x.MapID = "a\r\nb" },
		func(x *protocol.TCPUDPResource) { x.Port = "9000;9005" },
		func(x *protocol.TCPUDPResource) { x.Name = "unrelated" },
		func(x *protocol.TCPUDPResource) { x.Addr = "127.0.0.1" },
		func(x *protocol.TCPUDPResource) {
			x.IPConfigs = []protocol.TCPUDPIp{{Addr: campus + "-192.168.16.210"}}
		},
	} {
		bad := r
		mutate(&bad)
		if len(get(bad)) != 0 {
			t.Fatal("unauthorized mapping")
		}
	}
	r.Port = "9001;9003-9004"
	if len(get(r)) != 3 || get(r)[9002].id != "" {
		t.Fatal("individual port filter")
	}
}

func TestRevocation(t *testing.T) {
	ctx := context.Background()
	rules := table{9001: {9001, "id", "sess"}}
	replaceMappings(ctx, rules)
	old := active.Load()
	replaceMappings(ctx, table{9001: {9001, "id", "sess"}})
	if old.ctx.Err() != nil {
		t.Fatal("unchanged grant disconnected")
	}
	replaceMappings(ctx, table{9002: {9002, "id", "sess"}})
	if old.ctx.Err() == nil {
		t.Fatal("stale connection retained")
	}
	next := active.Load()
	replaceMappings(ctx, nil)
	if next.ctx.Err() == nil || active.Load() != nil {
		t.Fatal("logout retained grant")
	}
}

func TestBuildStatusPayloadIncludesPortDetails(t *testing.T) {
	ms := int64(18)
	raw := buildStatusPayload([]int{9001}, 18, map[string]portDetail{
		"9001": {Status: "ok", LatencyMs: &ms, CheckedAt: 1700000001, Reason: ""},
		"9002": {Status: "failed", LatencyMs: nil, CheckedAt: 1700000002, Reason: "上游返回 HTTP 503"},
	}, 1700000002)
	var parsed struct {
		Online      bool                  `json:"online"`
		Ports       []int                 `json:"ports"`
		LatencyMs   int64                 `json:"latency_ms"`
		CheckedAt   int64                 `json:"checked_at"`
		PortDetails map[string]portDetail `json:"port_details"`
	}
	if err := json.Unmarshal(raw, &parsed); err != nil {
		t.Fatalf("unmarshal failed: %v", err)
	}
	if !parsed.Online || len(parsed.Ports) != 1 || parsed.Ports[0] != 9001 || parsed.LatencyMs != 18 || parsed.CheckedAt != 1700000002 {
		t.Fatalf("unexpected aggregate fields: %+v", parsed)
	}
	if parsed.PortDetails["9001"].Status != "ok" || parsed.PortDetails["9001"].LatencyMs == nil || *parsed.PortDetails["9001"].LatencyMs != 18 {
		t.Fatalf("unexpected 9001 detail: %+v", parsed.PortDetails["9001"])
	}
	if parsed.PortDetails["9002"].Status != "failed" || parsed.PortDetails["9002"].LatencyMs != nil || parsed.PortDetails["9002"].Reason == "" {
		t.Fatalf("unexpected 9002 detail: %+v", parsed.PortDetails["9002"])
	}
}
