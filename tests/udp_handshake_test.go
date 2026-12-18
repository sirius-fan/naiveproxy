// Exercise the client's UDP capability handshake against a local HTTP/2 proxy
// on Linux, using SSL_CERT_FILE to trust the test server's certificate.
// go test ./tests/udp_handshake_test.go -args -naive=/path/to/naive
package handshake_test

import (
	"bytes"
	"encoding/pem"
	"flag"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
)

var naive = flag.String("naive", "", "path to the naive client")

const timeout = 5 * time.Second

func TestUDPHandshake(t *testing.T) {
	if *naive == "" {
		t.Skip("pass -args -naive=/path/to/naive")
	}
	for _, mode := range []string{"old-plugin", "bad-preface", "truncated-preface", "split-preface", "close-before-response", "close-before-preface"} {
		t.Run(mode, func(t *testing.T) {
			opened := make(chan struct{})
			release := make(chan struct{})
			canceled := make(chan struct{})
			server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != "CONNECT" {
					w.WriteHeader(http.StatusNoContent) // Session preamble.
					return
				}
				if r.ProtoMajor != 2 || r.Host != "naive-udp.invalid:443" {
					t.Errorf("unexpected tunnel: %s %s", r.Proto, r.Host)
					w.WriteHeader(http.StatusBadRequest)
					return
				}
				if mode == "old-plugin" {
					close(opened)
					w.WriteHeader(http.StatusBadGateway)
					return
				}
				if mode != "close-before-response" {
					w.WriteHeader(http.StatusOK)
					if mode == "split-preface" || mode == "truncated-preface" {
						io.WriteString(w, "NU")
					}
					w.(http.Flusher).Flush()
				}
				close(opened)
				switch mode {
				case "bad-preface":
					io.WriteString(w, "NUD0")
				case "split-preface":
					select {
					case <-release:
						io.WriteString(w, "D1")
						w.(http.Flusher).Flush()
					case <-r.Context().Done():
						return
					}
					<-r.Context().Done()
				case "close-before-response", "close-before-preface":
					<-r.Context().Done()
					close(canceled)
				}
			}))
			server.EnableHTTP2 = true
			server.StartTLS()
			t.Cleanup(server.Close)
			ctrl := startClient(t, server)
			// SOCKS5, no authentication, UDP ASSOCIATE with an unknown endpoint.
			write(t, ctrl, []byte{5, 1, 0})
			if got := read(t, ctrl, 2); !bytes.Equal(got, []byte{5, 0}) {
				t.Fatalf("greeting %x", got)
			}
			write(t, ctrl, []byte{5, 3, 0, 1, 0, 0, 0, 0, 0, 0})
			wait(t, opened, "upstream CONNECT")

			switch mode {
			case "close-before-response", "close-before-preface":
				ctrl.Close()
				wait(t, canceled, "HTTP/2 stream cancellation")
			case "split-preface":
				ctrl.SetReadDeadline(time.Now().Add(100 * time.Millisecond))
				if _, err := ctrl.Read(make([]byte, 1)); err == nil || !os.IsTimeout(err) {
					t.Fatalf("expected SOCKS reply to wait for full preface: %v", err)
				}
				close(release)
				ctrl.SetReadDeadline(time.Now().Add(timeout))
				reply := read(t, ctrl, 10)
				if !bytes.Equal(reply[:8], []byte{5, 0, 0, 1, 127, 0, 0, 1}) || bytes.Equal(reply[8:], []byte{0, 0}) {
					t.Fatalf("invalid UDP relay endpoint: %x", reply)
				}
			default:
				if reply := read(t, ctrl, 10); reply[0] != 5 || reply[1] == 0 {
					t.Fatalf("expected SOCKS failure, got %x", reply)
				}
			}
		})
	}
}

func startClient(t *testing.T, server *httptest.Server) net.Conn {
	t.Helper()
	dir := t.TempDir()
	ca := filepath.Join(dir, "ca.pem")
	if err := os.WriteFile(ca, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}), 0600); err != nil {
		t.Fatal(err)
	}
	reservation, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	address := reservation.Addr().String()
	reservation.Close()
	bin, err := filepath.Abs(*naive)
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(bin, "--listen=socks://"+address, "--proxy="+server.URL, "--log")
	cmd.Dir = dir
	cmd.Env = append(os.Environ(), "SSL_CERT_FILE="+ca, "SSL_CERT_DIR="+dir)
	var log bytes.Buffer
	cmd.Stderr = &log
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		cmd.Process.Kill()
		cmd.Wait()
		if t.Failed() {
			t.Log(log.String())
		}
	})
	for deadline := time.Now().Add(timeout); time.Now().Before(deadline); {
		conn, err := net.DialTimeout("tcp", address, 100*time.Millisecond)
		if err == nil {
			conn.SetDeadline(time.Now().Add(timeout))
			t.Cleanup(func() { conn.Close() })
			return conn
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatal("client did not start")
	return nil
}

func write(t *testing.T, conn net.Conn, data []byte) {
	t.Helper()
	if _, err := conn.Write(data); err != nil {
		t.Fatal(err)
	}
}

func read(t *testing.T, conn net.Conn, n int) []byte {
	t.Helper()
	b := make([]byte, n)
	if _, err := io.ReadFull(conn, b); err != nil {
		t.Fatal(err)
	}
	return b
}

func wait(t *testing.T, signal <-chan struct{}, description string) {
	t.Helper()
	select {
	case <-signal:
	case <-time.After(timeout):
		t.Fatalf("timed out waiting for %s", description)
	}
}
