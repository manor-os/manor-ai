// manor-shim: ordinary local addresses over the runner's channels, inside any image.
//
//	127.0.0.1:5432 -> $MANOR_CHANNELS/pg.sock      (when present)
//	127.0.0.1:3128 -> $MANOR_CHANNELS/egress.sock  (HTTP(S)_PROXY)
//	127.0.0.1:4000 -> $MANOR_CHANNELS/models.sock  (OPENAI_BASE_URL / ANTHROPIC_BASE_URL; when present)
//	$MANOR_INBOUND/inbound.sock -> 127.0.0.1:$PORT (requests coming in; when MANOR_INBOUND is set)
//
// One static binary: no language runtime needed in the image.
package main

import (
	"io"
	"log"
	"net"
	"os"
	"path/filepath"
	"sync"
)

func pipe(a, b net.Conn) {
	var wg sync.WaitGroup
	wg.Add(2)
	go func() { io.Copy(a, b); a.Close(); wg.Done() }()
	go func() { io.Copy(b, a); b.Close(); wg.Done() }()
	wg.Wait()
}

func forward(listener net.Listener, network, address string) {
	for {
		conn, err := listener.Accept()
		if err != nil {
			log.Printf("manor-shim: accept: %v", err)
			return
		}
		go func(c net.Conn) {
			up, err := net.Dial(network, address)
			if err != nil {
				c.Close()
				return
			}
			pipe(c, up)
		}(conn)
	}
}

func main() {
	dir := os.Getenv("MANOR_CHANNELS")
	if dir == "" {
		dir = "/run/manor"
	}
	var wg sync.WaitGroup
	for _, f := range []struct{ port, sock string }{{"127.0.0.1:5432", "pg.sock"}, {"127.0.0.1:3128", "egress.sock"}, {"127.0.0.1:4000", "models.sock"}} {
		path := filepath.Join(dir, f.sock)
		if _, err := os.Stat(path); err != nil {
			continue
		}
		listener, err := net.Listen("tcp", f.port)
		if err != nil {
			log.Fatalf("manor-shim: listen %s: %v", f.port, err)
		}
		wg.Add(1)
		go func(l net.Listener, p string) { forward(l, "unix", p); wg.Done() }(listener, path)
	}
	if inbound := os.Getenv("MANOR_INBOUND"); inbound != "" {
		port := os.Getenv("PORT")
		if port == "" {
			port = "8080"
		}
		path := filepath.Join(inbound, "inbound.sock")
		os.Remove(path)
		listener, err := net.Listen("unix", path)
		if err != nil {
			log.Fatalf("manor-shim: listen %s: %v", path, err)
		}
		os.Chmod(path, 0o666)
		wg.Add(1)
		go func() { forward(listener, "tcp", "127.0.0.1:"+port); wg.Done() }()
	}
	wg.Wait()
}
