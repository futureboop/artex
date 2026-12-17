//go:build linux

package main

import (
	"context"
	"net"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
)

// The gateway's sing-box marks its own outbound sockets 0x2024 so they are
// excluded from transparent redirection. Use that mark only for the SOCKS5
// control connection; the egress kill switch still restricts its destination.
func proxySocketDialer() *net.Dialer {
	return &net.Dialer{
		Timeout: 5 * time.Second,
		ControlContext: func(_ context.Context, _, _ string, raw syscall.RawConn) error {
			var socketErr error
			if err := raw.Control(func(fd uintptr) {
				socketErr = unix.SetsockoptInt(int(fd), unix.SOL_SOCKET, unix.SO_MARK, 0x2024)
			}); err != nil {
				return err
			}
			return socketErr
		},
	}
}
