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
	raw := buildStatusPayloadWithSession([]int{9001}, 18, map[string]portDetail{
		"9001": {Status: "ok", LatencyMs: &ms, CheckedAt: 1700000001, Reason: "", ValidationLevel: validationLevelStrictForm},
		"9002": {Status: "failed", LatencyMs: nil, CheckedAt: 1700000002, Reason: "上游返回 HTTP 503", ValidationLevel: validationLevelStrictForm},
	}, 1700000002, 1700000000)
	var parsed struct {
		Online           bool                  `json:"online"`
		Ports            []int                 `json:"ports"`
		LatencyMs        int64                 `json:"latency_ms"`
		CheckedAt        int64                 `json:"checked_at"`
		SessionStartedAt int64                 `json:"session_started_at"`
		ValidationLevel  string                `json:"validation_level"`
		PortDetails      map[string]portDetail `json:"port_details"`
	}
	if err := json.Unmarshal(raw, &parsed); err != nil {
		t.Fatalf("unmarshal failed: %v", err)
	}
	if !parsed.Online || len(parsed.Ports) != 1 || parsed.Ports[0] != 9001 || parsed.LatencyMs != 18 || parsed.CheckedAt != 1700000002 || parsed.SessionStartedAt != 1700000000 {
		t.Fatalf("unexpected aggregate fields: %+v", parsed)
	}
	if parsed.ValidationLevel != validationLevelStrictForm {
		t.Fatalf("expected strict validation level, got %q", parsed.ValidationLevel)
	}
	if parsed.PortDetails["9001"].Status != "ok" || parsed.PortDetails["9001"].LatencyMs == nil || *parsed.PortDetails["9001"].LatencyMs != 18 || parsed.PortDetails["9001"].ValidationLevel != validationLevelStrictForm {
		t.Fatalf("unexpected 9001 detail: %+v", parsed.PortDetails["9001"])
	}
	if parsed.PortDetails["9002"].Status != "failed" || parsed.PortDetails["9002"].LatencyMs != nil || parsed.PortDetails["9002"].Reason == "" {
		t.Fatalf("unexpected 9002 detail: %+v", parsed.PortDetails["9002"])
	}
}

func TestVerifyLoginPageHTMLStrictForm(t *testing.T) {
	target := "http://192.168.16.207:9001/"
	cases := []struct {
		name string
		body []byte
		want bool
	}{
		{"valid_relative", []byte(`<form name="loginForm" action="loginAction.do"></form>`), true},
		{"valid_path_query", []byte(`<FORM method="post" name="loginForm" action="/urp/loginAction.do?from=1"></FORM>`), true},
		{"valid_same_origin", []byte(`<form name='loginForm' action='http://192.168.16.207:9001/loginAction.do'></form>`), true},
		{"valid_gbk_chinese_prefix", append([]byte{0xd1, 0xa7, 0xc9, 0xfa, 0xb5, 0xc7, 0xc2, 0xbc}, []byte(`<title>`+string([]byte{0xbd, 0xcc, 0xce, 0xf1, 0xcf, 0xb5, 0xcd, 0xb3})+`</title><form name="loginForm" action="loginAction.do"></form>`)...), true},
		{"unicode_kelvin_no_panic_only_div", []byte("KKK<div>"), false},
		{"unicode_kelvin_no_panic_valid_form", []byte(`KKK<div><form name="loginForm" action="loginAction.do"></form></div>`), true},
		{"unicode_turkish_i_no_panic_valid_form", []byte(`İİİ<form name="loginForm" action="loginAction.do"></form>`), true},
		{"comment_spoof", []byte(`<html><!-- <form name="loginForm" action="loginAction.do"></form> --></html>`), false},
		{"comment_action_spoof", []byte(`<form name="loginForm" action="/maintenance.do"></form><!-- loginAction.do -->`), false},
		{"template_spoof", []byte(`<template><form name="loginForm" action="loginAction.do"></form></template>`), false},
		{"noscript_spoof", []byte(`<noscript><form name="loginForm" action="loginAction.do"></form></noscript>`), false},
		{"script_spoof", []byte(`<script>var x = '<form name="loginForm" action="loginAction.do"></form>';</script>`), false},
		{"case_mismatch_name", []byte(`<form name="loginform" action="loginAction.do"></form>`), false},
		{"padded_name", []byte(`<form name=" loginForm " action="loginAction.do"></form>`), false},
		{"cross_origin_action", []byte(`<form name="loginForm" action="https://other.invalid/loginAction.do"></form>`), false},
		{"cross_port_action", []byte(`<form name="loginForm" action="http://192.168.16.207:9002/loginAction.do"></form>`), false},
		{"invalid_action_path", []byte(`<form name="loginForm" action="/other.do"></form>`), false},
	}
	for _, tc := range cases {
		if got := verifyLoginPageHTML(tc.body, target); got != tc.want {
			t.Errorf("%s: verifyLoginPageHTML(%q) = %v, want %v", tc.name, tc.body, got, tc.want)
		}
	}
	for _, sample := range []string{"KKK<div>", "İİİ<FORM>", string([]byte{0xd1, 0xa7, 0xc9, 0xfa}) + "<FORM>"} {
		if got := asciiLowerString(sample); len(got) != len(sample) {
			t.Errorf("asciiLowerString changed byte length for %q: got %d want %d", sample, len(got), len(sample))
		}
	}
}
