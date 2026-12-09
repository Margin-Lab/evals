// Package gatekeeper is the sealed-mode sidecar: a reverse proxy to the task
// container's agent-server and an allowlisting egress proxy that writes one
// JSON line per outbound request to an audit log.
package gatekeeper

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"strings"
	"sync"
	"time"
)

const (
	defaultListen      = ":8080"
	defaultProxyListen = ":3128"
	defaultAuditLog    = "/tmp/egress_audit.jsonl"
	lookupTimeout      = 30 * time.Second
	dialTimeout        = 30 * time.Second
	readHeaderTimeout  = 10 * time.Second
)

var (
	cgnatNet        = mustParseCIDR("100.64.0.0/10")
	imdsIPv4        = net.ParseIP("169.254.169.254")
	imdsIPv6        = net.ParseIP("fd00:ec2::254")
	hopByHopHeaders = []string{
		"Connection",
		"Proxy-Connection",
		"Keep-Alive",
		"Proxy-Authenticate",
		"Proxy-Authorization",
		"Te",
		"Trailer",
		"Transfer-Encoding",
		"Upgrade",
	}
)

type resolver interface {
	LookupIPAddr(ctx context.Context, host string) ([]net.IPAddr, error)
}

type dialFunc func(ctx context.Context, network, address string) (net.Conn, error)

// Run parses the gatekeeper flags (the arguments after --gatekeeper) and serves
// the reverse proxy and the egress proxy until one of them stops.
func Run(args []string) error {
	fs := flag.NewFlagSet("gatekeeper", flag.ContinueOnError)
	upstream := fs.String("upstream", "", "agent-server base URL to reverse proxy to")
	listen := fs.String("listen", defaultListen, "reverse proxy listen address")
	proxyListen := fs.String("proxy-listen", defaultProxyListen, "egress proxy listen address")
	allowHosts := fs.String("allow-hosts", "", "comma-separated exact hostnames the egress proxy may reach")
	auditPath := fs.String("audit-log", defaultAuditLog, "JSON-lines egress audit log path")
	if err := fs.Parse(args); err != nil {
		return err
	}
	upstreamURL, err := url.Parse(strings.TrimSpace(*upstream))
	if err != nil || upstreamURL.Scheme == "" || upstreamURL.Host == "" {
		return fmt.Errorf("--upstream must be an absolute URL, got %q", *upstream)
	}
	auditFile, err := os.OpenFile(*auditPath, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o644)
	if err != nil {
		return fmt.Errorf("open audit log: %w", err)
	}
	defer auditFile.Close()

	reverse := httputil.NewSingleHostReverseProxy(upstreamURL)
	reverse.FlushInterval = -1
	dialer := &net.Dialer{Timeout: dialTimeout, KeepAlive: 30 * time.Second}
	egress := newGatekeeper(parseAllowHosts(*allowHosts), net.DefaultResolver, dialer.DialContext, auditFile)

	errCh := make(chan error, 2)
	serve := func(addr string, handler http.Handler) {
		server := &http.Server{Addr: addr, Handler: handler, ReadHeaderTimeout: readHeaderTimeout}
		errCh <- server.ListenAndServe()
	}
	go serve(*listen, reverse)
	go serve(*proxyListen, egress)
	return <-errCh
}

type auditEntry struct {
	TS      string `json:"ts"`
	Method  string `json:"method"`
	Host    string `json:"host"`
	Port    string `json:"port"`
	Allowed bool   `json:"allowed"`
	Reason  string `json:"reason"`
}

type gatekeeper struct {
	allow    map[string]struct{}
	resolver resolver
	dial     dialFunc

	auditMu sync.Mutex
	audit   io.Writer
}

func newGatekeeper(allow map[string]struct{}, r resolver, dial dialFunc, audit io.Writer) *gatekeeper {
	return &gatekeeper{allow: allow, resolver: r, dial: dial, audit: audit}
}

func parseAllowHosts(csv string) map[string]struct{} {
	allow := map[string]struct{}{}
	for _, raw := range strings.Split(csv, ",") {
		host := normalizeHost(raw)
		if host == "" {
			continue
		}
		allow[host] = struct{}{}
	}
	return allow
}

func normalizeHost(host string) string {
	host = strings.TrimSpace(host)
	host = strings.TrimSuffix(strings.TrimPrefix(host, "["), "]")
	return strings.ToLower(host)
}

func (g *gatekeeper) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	host, port, ok := proxyTarget(r)
	if !ok {
		g.record(r.Method, host, port, false, "not a proxy request")
		http.Error(w, "gatekeeper: not a proxy request", http.StatusBadRequest)
		return
	}
	ips, reason, status := g.authorize(r.Context(), host)
	if status != 0 {
		g.record(r.Method, host, port, false, reason)
		http.Error(w, "gatekeeper: egress blocked: "+reason, status)
		return
	}
	g.record(r.Method, host, port, true, reason)
	if r.Method == http.MethodConnect {
		g.tunnel(w, r, ips, port)
		return
	}
	g.forward(w, r, ips, port)
}

// proxyTarget returns the lowercased target host and port of a CONNECT or
// absolute-form forward proxy request.
func proxyTarget(r *http.Request) (string, string, bool) {
	if r.Method == http.MethodConnect {
		host, port, err := net.SplitHostPort(r.Host)
		if err != nil {
			return normalizeHost(r.Host), "", false
		}
		return normalizeHost(host), port, true
	}
	if r.URL == nil || !r.URL.IsAbs() || r.URL.Host == "" {
		return normalizeHost(r.Host), "", false
	}
	host := normalizeHost(r.URL.Hostname())
	port := r.URL.Port()
	if port == "" {
		switch strings.ToLower(r.URL.Scheme) {
		case "http":
			port = "80"
		case "https":
			port = "443"
		default:
			return host, "", false
		}
	}
	return host, port, true
}

// checkAllowlist enforces an exact lowercase hostname match. IP literals are
// rejected unless they are explicitly listed.
func (g *gatekeeper) checkAllowlist(host string) (bool, string) {
	if host == "" {
		return false, "empty host"
	}
	if _, ok := g.allow[host]; ok {
		return true, "allowlisted"
	}
	if net.ParseIP(host) != nil {
		return false, "ip literal not in allowlist"
	}
	return false, "host not in allowlist"
}

// authorize applies the allowlist, resolves the host and rejects it if any
// resolved address is internal. It returns the validated addresses to dial
// directly, the audit reason and a non-zero HTTP status when blocked.
func (g *gatekeeper) authorize(ctx context.Context, host string) ([]net.IP, string, int) {
	if allowed, reason := g.checkAllowlist(host); !allowed {
		return nil, reason, http.StatusForbidden
	}
	lookupCtx, cancel := context.WithTimeout(ctx, lookupTimeout)
	defer cancel()
	addrs, err := g.resolver.LookupIPAddr(lookupCtx, host)
	if err != nil {
		return nil, "dns lookup failed: " + err.Error(), http.StatusBadGateway
	}
	if len(addrs) == 0 {
		return nil, "dns lookup returned no addresses", http.StatusBadGateway
	}
	ips := make([]net.IP, 0, len(addrs))
	for _, addr := range addrs {
		if why := blockedReason(addr.IP); why != "" {
			return nil, fmt.Sprintf("resolved address %s is %s", addr.IP, why), http.StatusForbidden
		}
		ips = append(ips, addr.IP)
	}
	return ips, "allowlisted", 0
}

// blockedReason reports why an address must never be dialed, or "" if it may.
func blockedReason(ip net.IP) string {
	switch {
	case ip == nil:
		return "invalid"
	case ip.Equal(imdsIPv4), ip.Equal(imdsIPv6):
		return "a cloud metadata (IMDS) address"
	case ip.IsLoopback():
		return "loopback"
	case ip.IsUnspecified():
		return "unspecified"
	case ip.IsLinkLocalUnicast(), ip.IsLinkLocalMulticast():
		return "link-local"
	case ip.IsMulticast():
		return "multicast"
	case ip.IsPrivate():
		return "private"
	case cgnatNet.Contains(ip):
		return "carrier-grade NAT (100.64.0.0/10)"
	}
	return ""
}

// dialValidated dials the already validated addresses directly, so a second
// DNS answer cannot redirect the connection.
func (g *gatekeeper) dialValidated(ctx context.Context, ips []net.IP, port string) (net.Conn, error) {
	var lastErr error
	for _, ip := range ips {
		conn, err := g.dial(ctx, "tcp", net.JoinHostPort(ip.String(), port))
		if err == nil {
			return conn, nil
		}
		lastErr = err
	}
	return nil, lastErr
}

func (g *gatekeeper) tunnel(w http.ResponseWriter, r *http.Request, ips []net.IP, port string) {
	upstream, err := g.dialValidated(r.Context(), ips, port)
	if err != nil {
		http.Error(w, "gatekeeper: dial failed: "+err.Error(), http.StatusBadGateway)
		return
	}
	hijacker, ok := w.(http.Hijacker)
	if !ok {
		_ = upstream.Close()
		http.Error(w, "gatekeeper: connection hijacking not supported", http.StatusInternalServerError)
		return
	}
	client, buffered, err := hijacker.Hijack()
	if err != nil {
		_ = upstream.Close()
		return
	}
	if _, err := client.Write([]byte("HTTP/1.1 200 Connection Established\r\n\r\n")); err != nil {
		_ = client.Close()
		_ = upstream.Close()
		return
	}
	if pending := buffered.Reader.Buffered(); pending > 0 {
		data, _ := buffered.Reader.Peek(pending)
		if _, err := upstream.Write(data); err != nil {
			_ = client.Close()
			_ = upstream.Close()
			return
		}
	}
	pipe(client, upstream)
}

func pipe(a, b net.Conn) {
	done := make(chan struct{}, 2)
	go func() {
		_, _ = io.Copy(a, b)
		done <- struct{}{}
	}()
	go func() {
		_, _ = io.Copy(b, a)
		done <- struct{}{}
	}()
	<-done
	_ = a.Close()
	_ = b.Close()
	<-done
}

func (g *gatekeeper) forward(w http.ResponseWriter, r *http.Request, ips []net.IP, port string) {
	transport := &http.Transport{
		Proxy: nil,
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return g.dialValidated(ctx, ips, port)
		},
		DisableKeepAlives:   true,
		TLSHandshakeTimeout: dialTimeout,
	}
	defer transport.CloseIdleConnections()

	outReq := r.Clone(r.Context())
	outReq.RequestURI = ""
	removeHopByHop(outReq.Header)
	resp, err := transport.RoundTrip(outReq)
	if err != nil {
		http.Error(w, "gatekeeper: upstream request failed: "+err.Error(), http.StatusBadGateway)
		return
	}
	defer resp.Body.Close()
	removeHopByHop(resp.Header)
	for key, values := range resp.Header {
		for _, value := range values {
			w.Header().Add(key, value)
		}
	}
	w.WriteHeader(resp.StatusCode)
	_, _ = io.Copy(w, resp.Body)
}

func removeHopByHop(header http.Header) {
	for _, value := range header.Values("Connection") {
		for _, token := range strings.Split(value, ",") {
			if token = strings.TrimSpace(token); token != "" {
				header.Del(token)
			}
		}
	}
	for _, name := range hopByHopHeaders {
		header.Del(name)
	}
}

func (g *gatekeeper) record(method, host, port string, allowed bool, reason string) {
	line, err := json.Marshal(auditEntry{
		TS:      time.Now().UTC().Format(time.RFC3339),
		Method:  method,
		Host:    host,
		Port:    port,
		Allowed: allowed,
		Reason:  reason,
	})
	if err != nil {
		return
	}
	line = append(line, '\n')
	g.auditMu.Lock()
	defer g.auditMu.Unlock()
	_, _ = g.audit.Write(line)
}

func mustParseCIDR(cidr string) *net.IPNet {
	_, network, err := net.ParseCIDR(cidr)
	if err != nil {
		panic(err)
	}
	return network
}
