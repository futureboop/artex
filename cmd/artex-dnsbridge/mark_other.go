//go:build !linux

package main

import (
	"net"
	"time"
)

func proxySocketDialer() *net.Dialer {
	return &net.Dialer{Timeout: 5 * time.Second}
}
