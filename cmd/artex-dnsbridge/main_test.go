package main

import (
	"context"
	"errors"
	"net"
	"strings"
	"testing"
	"time"
)

var sampleQuery = []byte{0x12, 0x34, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 7, 'e', 'x', 'a', 'm', 'p', 'l', 'e', 3, 'c', 'o', 'm', 0, 0, 1, 0, 1}

func TestInvalidSOCKSConfigFailsClosed(t *testing.T) {
	for _, raw := range []string{
		"http://user:secret@203.0.113.10:1080",
		"socks5://user:secret@proxy.example:1080",
		"socks5://user@203.0.113.10:1080",
	} {
		_, err := newDialer(raw)
		if err == nil {
			t.Fatalf("invalid proxy URL was accepted")
		}
		if strings.Contains(err.Error(), "secret") {
			t.Fatalf("proxy password was included in error")
		}
	}
}

func TestResolverFallsBackAndRestoresTransactionID(t *testing.T) {
	calls := 0
	r := &resolver{cache: make(map[string]cacheEntry), upstreams: []lookup{
		func(context.Context, []byte) ([]byte, error) { return nil, errors.New("first unavailable") },
		func(_ context.Context, query []byte) ([]byte, error) {
			calls++
			answer := append([]byte(nil), query...)
			answer[0], answer[1], answer[2] = 0, 0, 0x81
			return answer, nil
		},
	}}
	answer, err := r.resolve(context.Background(), sampleQuery)
	if err != nil || answer[0] != 0x12 || answer[1] != 0x34 {
		t.Fatalf("first response: %x, %v", answer[:2], err)
	}
	second := append([]byte(nil), sampleQuery...)
	second[0], second[1] = 0x56, 0x78
	answer, err = r.resolve(context.Background(), second)
	if err != nil || answer[0] != 0x56 || answer[1] != 0x78 || calls != 1 {
		t.Fatalf("cached response: id=%x calls=%d err=%v", answer[:2], calls, err)
	}
}

func TestUDPBridgeReturnsFailureInsteadOfHanging(t *testing.T) {
	pc, err := net.ListenPacket("udp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	r := &resolver{cache: make(map[string]cacheEntry), upstreams: []lookup{
		func(context.Context, []byte) ([]byte, error) { return nil, errors.New("upstream unavailable") },
	}}
	go serveUDP(ctx, pc, r)
	conn, err := net.Dial("udp4", pc.LocalAddr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(2 * time.Second))
	if _, err := conn.Write(sampleQuery); err != nil {
		t.Fatal(err)
	}
	buf := make([]byte, 512)
	n, err := conn.Read(buf)
	if err != nil {
		t.Fatal(err)
	}
	if n < 12 || buf[0] != 0x12 || buf[1] != 0x34 || buf[3]&0x0f != 2 {
		t.Fatalf("unexpected DNS failure response: %x", buf[:n])
	}
}
