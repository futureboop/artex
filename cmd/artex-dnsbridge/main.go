// artex-dnsbridge answers local DNS queries over pinned, proxied DoH connections.
// It does not resolve its own upstream names through the system resolver.
package main

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/binary"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"strings"
	"sync"
	"time"

	"golang.org/x/net/proxy"
)

const maxDNSMessage = 65535

type lookup func(context.Context, []byte) ([]byte, error)

type cacheEntry struct {
	message []byte
	expires time.Time
}

type resolver struct {
	upstreams []lookup
	mu        sync.Mutex
	cache     map[string]cacheEntry
}

func newResolver() (*resolver, error) {
	dialer, err := newDialer(os.Getenv("ARTEX_EGRESS_SOCKS5"))
	if err != nil {
		return nil, err
	}
	return &resolver{
		upstreams: []lookup{
			newDoH("cloudflare-dns.com", "1.1.1.1", dialer),
			newDoH("dns.google", "8.8.8.8", dialer),
		},
		cache: make(map[string]cacheEntry),
	}, nil
}

func newDialer(raw string) (proxy.ContextDialer, error) {
	direct := &net.Dialer{Timeout: 5 * time.Second}
	if raw == "" {
		return direct, nil
	}
	u, err := url.Parse(raw)
	if err != nil || (u.Scheme != "socks5" && u.Scheme != "socks5h") || u.Path != "" || u.RawQuery != "" || u.Fragment != "" {
		return nil, errors.New("invalid ARTEX_EGRESS_SOCKS5 URL")
	}
	host, port, err := net.SplitHostPort(u.Host)
	if err != nil || net.ParseIP(host) == nil || port == "" {
		return nil, errors.New("ARTEX_EGRESS_SOCKS5 must use an IP address and port")
	}
	var auth *proxy.Auth
	if u.User != nil {
		username := u.User.Username()
		password, hasPassword := u.User.Password()
		if username == "" || !hasPassword || password == "" {
			return nil, errors.New("ARTEX_EGRESS_SOCKS5 credentials are incomplete")
		}
		auth = &proxy.Auth{User: username, Password: password}
	}
	socks, err := proxy.SOCKS5("tcp", u.Host, auth, proxySocketDialer())
	if err != nil {
		return nil, errors.New("cannot initialize SOCKS5 DNS transport")
	}
	contextDialer, ok := socks.(proxy.ContextDialer)
	if !ok {
		return nil, errors.New("SOCKS5 DNS transport lacks context support")
	}
	return contextDialer, nil
}

func newDoH(host, address string, dialer proxy.ContextDialer) lookup {
	transport := &http.Transport{
		Proxy: nil,
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return dialer.DialContext(ctx, "tcp", net.JoinHostPort(address, "443"))
		},
		TLSClientConfig: &tls.Config{MinVersion: tls.VersionTLS12, ServerName: host, NextProtos: []string{"http/1.1"}},
		MaxIdleConns:    8,
		IdleConnTimeout: 30 * time.Second,
	}
	client := &http.Client{Transport: transport, Timeout: 9 * time.Second}
	url := "https://" + host + "/dns-query"
	return func(ctx context.Context, query []byte) ([]byte, error) {
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(query))
		if err != nil {
			return nil, err
		}
		req.Header.Set("Content-Type", "application/dns-message")
		req.Header.Set("Accept", "application/dns-message")
		resp, err := client.Do(req)
		if err != nil {
			return nil, err
		}
		defer resp.Body.Close()
		if resp.StatusCode != http.StatusOK || !strings.HasPrefix(resp.Header.Get("Content-Type"), "application/dns-message") {
			return nil, fmt.Errorf("DoH returned HTTP %d, content-type %q", resp.StatusCode, resp.Header.Get("Content-Type"))
		}
		message, err := io.ReadAll(io.LimitReader(resp.Body, maxDNSMessage+1))
		if err != nil || len(message) < 12 || len(message) > maxDNSMessage || message[2]&0x80 == 0 {
			return nil, errors.New("invalid DoH response")
		}
		return message, nil
	}
}

func (r *resolver) resolve(ctx context.Context, query []byte) ([]byte, error) {
	if len(query) < 12 || len(query) > maxDNSMessage {
		return nil, errors.New("invalid DNS query")
	}
	// DNS transaction IDs change between calls; the rest of the wire query is the
	// cache key. A short lifetime avoids holding stale answers for long.
	key := string(query[2:])
	r.mu.Lock()
	if item, ok := r.cache[key]; ok && time.Now().Before(item.expires) {
		answer := bytes.Clone(item.message)
		copy(answer[:2], query[:2])
		r.mu.Unlock()
		return answer, nil
	}
	r.mu.Unlock()
	var last error
	for _, upstream := range r.upstreams {
		answer, err := upstream(ctx, query)
		if err != nil {
			last = err
			continue
		}
		answer = bytes.Clone(answer)
		copy(answer[:2], query[:2])
		r.mu.Lock()
		if len(r.cache) >= 1024 {
			clear(r.cache)
		}
		r.cache[key] = cacheEntry{message: bytes.Clone(answer), expires: time.Now().Add(15 * time.Second)}
		r.mu.Unlock()
		return answer, nil
	}
	return nil, last
}

func failureReply(query []byte) []byte {
	if len(query) < 12 {
		return nil
	}
	answer := bytes.Clone(query)
	answer[2] |= 0x80                  // response
	answer[3] = (answer[3] & 0xf0) | 2 // SERVFAIL
	clear(answer[6:12])                // no answer, authority, or additional records
	return answer
}

func serveUDP(ctx context.Context, pc net.PacketConn, r *resolver) {
	semaphore := make(chan struct{}, 128)
	go func() { <-ctx.Done(); _ = pc.Close() }()
	for {
		buf := make([]byte, 4096)
		n, peer, err := pc.ReadFrom(buf)
		if err != nil {
			return
		}
		query := bytes.Clone(buf[:n])
		select {
		case semaphore <- struct{}{}:
			go func() {
				defer func() { <-semaphore }()
				callCtx, cancel := context.WithTimeout(ctx, 19*time.Second)
				defer cancel()
				answer, err := r.resolve(callCtx, query)
				if err != nil {
					answer = failureReply(query)
				}
				if len(answer) > 0 {
					_, _ = pc.WriteTo(answer, peer)
				}
			}()
		default:
			if answer := failureReply(query); len(answer) > 0 {
				_, _ = pc.WriteTo(answer, peer)
			}
		}
	}
}

func serveTCP(ctx context.Context, ln net.Listener, r *resolver) {
	go func() { <-ctx.Done(); _ = ln.Close() }()
	for {
		conn, err := ln.Accept()
		if err != nil {
			return
		}
		go func() {
			defer conn.Close()
			_ = conn.SetDeadline(time.Now().Add(30 * time.Second))
			for {
				var size [2]byte
				if _, err := io.ReadFull(conn, size[:]); err != nil {
					return
				}
				n := int(binary.BigEndian.Uint16(size[:]))
				if n < 12 || n > maxDNSMessage {
					return
				}
				query := make([]byte, n)
				if _, err := io.ReadFull(conn, query); err != nil {
					return
				}
				callCtx, cancel := context.WithTimeout(ctx, 19*time.Second)
				answer, err := r.resolve(callCtx, query)
				cancel()
				if err != nil {
					answer = failureReply(query)
				}
				binary.BigEndian.PutUint16(size[:], uint16(len(answer)))
				if _, err := conn.Write(append(size[:], answer...)); err != nil {
					return
				}
			}
		}()
	}
}

func main() {
	check := flag.Bool("check", false, "verify proxied DoH without listening")
	flag.Parse()
	r, err := newResolver()
	if err != nil {
		log.Fatal(err)
	}
	if *check {
		query := []byte{0, 1, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 7, 'e', 'x', 'a', 'm', 'p', 'l', 'e', 3, 'c', 'o', 'm', 0, 0, 1, 0, 1}
		ctx, cancel := context.WithTimeout(context.Background(), 19*time.Second)
		defer cancel()
		if _, err := r.resolve(ctx, query); err != nil {
			log.Fatal(err)
		}
		return
	}
	listen := os.Getenv("ARTEX_DNSBRIDGE_LISTEN")
	if listen == "" {
		listen = "127.0.0.1:53"
	}
	udp, err := net.ListenPacket("udp4", listen)
	if err != nil {
		log.Fatal(err)
	}
	tcp, err := net.Listen("tcp4", listen)
	if err != nil {
		_ = udp.Close()
		log.Fatal(err)
	}
	ctx := context.Background()
	go serveUDP(ctx, udp, r)
	log.Printf("DNS bridge listening on %s", listen)
	serveTCP(ctx, tcp, r)
}
