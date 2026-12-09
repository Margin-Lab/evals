package gatekeeper

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

type fakeResolver map[string][]string

func (f fakeResolver) LookupIPAddr(_ context.Context, host string) ([]net.IPAddr, error) {
	raw, ok := f[host]
	if !ok {
		return nil, fmt.Errorf("no such host %q", host)
	}
	addrs := make([]net.IPAddr, 0, len(raw))
	for _, value := range raw {
		addrs = append(addrs, net.IPAddr{IP: net.ParseIP(value)})
	}
	return addrs, nil
}

// recordingDialer records every address the gatekeeper asks for and, when a
// target is set, connects there instead so tests never leave the machine.
type recordingDialer struct {
	mu     sync.Mutex
	target string
	dialed []string
}

func (d *recordingDialer) dial(ctx context.Context, network, address string) (net.Conn, error) {
	d.mu.Lock()
	d.dialed = append(d.dialed, address)
	d.mu.Unlock()
	if d.target == "" {
		return nil, fmt.Errorf("unexpected dial to %s", address)
	}
	var dialer net.Dialer
	return dialer.DialContext(ctx, network, d.target)
}

func (d *recordingDialer) addresses() []string {
	d.mu.Lock()
	defer d.mu.Unlock()
	return append([]string(nil), d.dialed...)
}

func startTestProxy(t *testing.T, allow string, res resolver, dialer *recordingDialer) (*http.Client, *url.URL, string) {
	t.Helper()
	auditPath := filepath.Join(t.TempDir(), "egress_audit.jsonl")
	auditFile, err := os.OpenFile(auditPath, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o644)
	if err != nil {
		t.Fatalf("open audit log: %v", err)
	}
	t.Cleanup(func() { _ = auditFile.Close() })
	proxy := httptest.NewServer(newGatekeeper(parseAllowHosts(allow), res, dialer.dial, auditFile))
	t.Cleanup(proxy.Close)
	proxyURL, err := url.Parse(proxy.URL)
	if err != nil {
		t.Fatalf("parse proxy url: %v", err)
	}
	client := &http.Client{Transport: &http.Transport{Proxy: http.ProxyURL(proxyURL)}}
	return client, proxyURL, auditPath
}

func readAudit(t *testing.T, path string) []auditEntry {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read audit log: %v", err)
	}
	var entries []auditEntry
	for _, line := range strings.Split(strings.TrimSpace(string(raw)), "\n") {
		if strings.TrimSpace(line) == "" {
			continue
		}
		var entry auditEntry
		if err := json.Unmarshal([]byte(line), &entry); err != nil {
			t.Fatalf("audit line %q is not JSON: %v", line, err)
		}
		entries = append(entries, entry)
	}
	return entries
}

func connectStatus(t *testing.T, proxyURL *url.URL, target string) string {
	t.Helper()
	conn, err := net.Dial("tcp", proxyURL.Host)
	if err != nil {
		t.Fatalf("dial proxy: %v", err)
	}
	defer conn.Close()
	if _, err := fmt.Fprintf(conn, "CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n", target, target); err != nil {
		t.Fatalf("write CONNECT: %v", err)
	}
	status, err := bufio.NewReader(conn).ReadString('\n')
	if err != nil {
		t.Fatalf("read CONNECT response: %v", err)
	}
	return strings.TrimSpace(status)
}

func TestAllowlistMatching(t *testing.T) {
	g := newGatekeeper(parseAllowHosts(" API.Anthropic.com ,chatgpt.com,,203.0.113.7"), fakeResolver{}, nil, io.Discard)
	cases := []struct {
		host string
		want bool
	}{
		{host: "api.anthropic.com", want: true},
		{host: normalizeHost("API.ANTHROPIC.COM"), want: true},
		{host: "chatgpt.com", want: true},
		{host: "203.0.113.7", want: true},
		{host: "evil.api.anthropic.com", want: false},
		{host: "anthropic.com", want: false},
		{host: "api.anthropic.com.evil.example", want: false},
		{host: "8.8.8.8", want: false},
		{host: "", want: false},
	}
	for _, tc := range cases {
		if got, reason := g.checkAllowlist(tc.host); got != tc.want {
			t.Errorf("checkAllowlist(%q) = %t (%s), want %t", tc.host, got, reason, tc.want)
		}
	}

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = io.WriteString(w, "ok")
	}))
	defer upstream.Close()
	dialer := &recordingDialer{target: upstream.Listener.Addr().String()}
	client, _, auditPath := startTestProxy(t, "api.anthropic.com", fakeResolver{"api.anthropic.com": {"93.184.216.34"}}, dialer)

	resp, err := client.Get("http://API.Anthropic.com/v1/ping")
	if err != nil {
		t.Fatalf("allowed request failed: %v", err)
	}
	body, _ := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK || string(body) != "ok" {
		t.Fatalf("allowed request = %d %q, want 200 \"ok\"", resp.StatusCode, body)
	}
	if got := dialer.addresses(); len(got) != 1 || got[0] != "93.184.216.34:80" {
		t.Fatalf("dialed %v, want the validated address [93.184.216.34:80]", got)
	}
	entries := readAudit(t, auditPath)
	if len(entries) != 1 {
		t.Fatalf("audit entries = %d, want 1", len(entries))
	}
	if e := entries[0]; !e.Allowed || e.Method != http.MethodGet || e.Host != "api.anthropic.com" || e.Port != "80" || e.TS == "" {
		t.Fatalf("unexpected audit entry %+v", e)
	}
}

func TestBlockedHostReturns403AndAuditLogEntry(t *testing.T) {
	dialer := &recordingDialer{}
	client, proxyURL, auditPath := startTestProxy(t, "api.anthropic.com", fakeResolver{"blocked.example": {"93.184.216.34"}}, dialer)

	resp, err := client.Get("http://blocked.example/steal")
	if err != nil {
		t.Fatalf("blocked request transport error: %v", err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("blocked request status = %d, want 403", resp.StatusCode)
	}
	if status := connectStatus(t, proxyURL, "blocked.example:443"); !strings.HasPrefix(status, "HTTP/1.1 403") {
		t.Fatalf("blocked CONNECT status = %q, want 403", status)
	}
	if got := dialer.addresses(); len(got) != 0 {
		t.Fatalf("blocked host was dialed: %v", got)
	}

	entries := readAudit(t, auditPath)
	if len(entries) != 2 {
		t.Fatalf("audit entries = %d, want 2", len(entries))
	}
	want := []auditEntry{
		{Method: http.MethodGet, Host: "blocked.example", Port: "80", Allowed: false, Reason: "host not in allowlist"},
		{Method: http.MethodConnect, Host: "blocked.example", Port: "443", Allowed: false, Reason: "host not in allowlist"},
	}
	for i, e := range entries {
		e.TS = ""
		if e != want[i] {
			t.Errorf("audit entry %d = %+v, want %+v", i, e, want[i])
		}
	}
}

func TestPrivateAndIMDSAddressesRejected(t *testing.T) {
	blocked := []string{
		"127.0.0.1", "::1",
		"10.1.2.3", "172.16.0.1", "192.168.1.1", "fc00::1", "::ffff:10.0.0.1",
		"169.254.169.254", "fd00:ec2::254", "169.254.10.10", "fe80::1",
		"100.64.0.1", "100.127.255.254",
		"0.0.0.0", "::",
		"239.1.1.1", "ff02::1",
	}
	for _, value := range blocked {
		if reason := blockedReason(net.ParseIP(value)); reason == "" {
			t.Errorf("blockedReason(%s) = \"\", want blocked", value)
		}
	}
	for _, value := range []string{"93.184.216.34", "8.8.8.8", "100.128.0.1", "2606:4700:4700::1111"} {
		if reason := blockedReason(net.ParseIP(value)); reason != "" {
			t.Errorf("blockedReason(%s) = %q, want allowed", value, reason)
		}
	}

	dialer := &recordingDialer{}
	client, proxyURL, auditPath := startTestProxy(t, "rebind.example,internal.example", fakeResolver{
		"rebind.example":   {"93.184.216.34", "169.254.169.254"},
		"internal.example": {"10.0.0.7"},
	}, dialer)

	resp, err := client.Get("http://rebind.example/latest/meta-data/")
	if err != nil {
		t.Fatalf("IMDS request transport error: %v", err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("IMDS request status = %d, want 403", resp.StatusCode)
	}
	if status := connectStatus(t, proxyURL, "internal.example:443"); !strings.HasPrefix(status, "HTTP/1.1 403") {
		t.Fatalf("private CONNECT status = %q, want 403", status)
	}
	if got := dialer.addresses(); len(got) != 0 {
		t.Fatalf("rejected addresses were dialed: %v", got)
	}

	entries := readAudit(t, auditPath)
	if len(entries) != 2 {
		t.Fatalf("audit entries = %d, want 2", len(entries))
	}
	if e := entries[0]; e.Allowed || e.Host != "rebind.example" || !strings.Contains(e.Reason, "169.254.169.254") || !strings.Contains(e.Reason, "IMDS") {
		t.Errorf("unexpected IMDS audit entry %+v", e)
	}
	if e := entries[1]; e.Allowed || e.Method != http.MethodConnect || e.Host != "internal.example" || !strings.Contains(e.Reason, "private") {
		t.Errorf("unexpected private-address audit entry %+v", e)
	}
}
