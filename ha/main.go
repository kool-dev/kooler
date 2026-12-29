// Optional three-voter coordinator. Only the elected member runs the Blood
// storage service, bound to loopback and isolated from the public Service.
package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"log"
	"maps"
	"net"
	"net/http"
	"net/http/httputil"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strconv"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/hashicorp/raft"
	bolt "github.com/hashicorp/raft-boltdb/v2"
)

type address string

func (a address) Network() string { return "tcp" }
func (a address) String() string  { return string(a) }

type streams struct {
	net.Listener
	name   address
	client *tls.Config
}

func (s streams) Addr() net.Addr { return s.name }
func (s streams) Dial(target raft.ServerAddress, timeout time.Duration) (net.Conn, error) {
	return tls.DialWithDialer(&net.Dialer{Timeout: timeout}, "tcp", string(target), s.client)
}

func peerTLS() (*tls.Config, *tls.Config) {
	cert, err := tls.LoadX509KeyPair("/peer/tls.crt", "/peer/tls.key")
	must(err)
	leaf, err := x509.ParseCertificate(cert.Certificate[0])
	must(err)
	roots := x509.NewCertPool()
	roots.AddCert(leaf)
	client := &tls.Config{MinVersion: tls.VersionTLS13, Certificates: []tls.Certificate{cert}, RootCAs: roots, ServerName: "kooler-peer"}
	server := &tls.Config{MinVersion: tls.VersionTLS13, Certificates: []tls.Certificate{cert}, ClientCAs: roots, ClientAuth: tls.RequireAndVerifyClientCert}
	return client, server
}

const work = "/data/runtime/work"
const local = "127.0.0.1:9003"

type cluster struct {
	mu               sync.RWMutex
	node             *raft.Raft
	state            *store
	backend          *exec.Cmd
	exit             chan error
	term             atomic.Uint64
	files            inventory
	remote, loopback *http.Transport
	peers            map[raft.ServerAddress]string
}

func (c *cluster) stop() {
	c.term.Store(0)
	c.loopback.CloseIdleConnections()
	if c.backend == nil {
		return
	}
	c.backend.Process.Signal(syscall.SIGTERM)
	<-c.exit
	c.backend = nil
}

func copyStore(src, dst string) error {
	files, err := scan(src)
	if err != nil {
		return err
	}
	if err = os.RemoveAll(dst); err != nil {
		return err
	}
	if err = os.MkdirAll(dst, 0700); err != nil {
		return err
	}
	for name := range files {
		target := filepath.Join(dst, name)
		if err = os.MkdirAll(filepath.Dir(target), 0700); err != nil {
			return err
		}
		in, err := os.Open(filepath.Join(src, name))
		if err != nil {
			return err
		}
		out, err := os.OpenFile(target, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
		if err != nil {
			in.Close()
			return err
		}
		_, err = io.Copy(out, in)
		in.Close()
		closeErr := out.Close()
		if err != nil {
			return err
		}
		if closeErr != nil {
			return closeErr
		}
	}
	return nil
}

func (c *cluster) current(term uint64) bool {
	return term != 0 && c.node.State() == raft.Leader && c.node.CurrentTerm() == term
}

func (c *cluster) start(term uint64) error {
	c.stop()
	if err := c.node.Barrier(5 * time.Second).Error(); err != nil {
		return err
	}
	c.state.mu.Lock()
	err := copyStore(c.state.root, work)
	c.state.mu.Unlock()
	if err != nil {
		return err
	}
	c.files, err = scan(work)
	if err != nil {
		return err
	}
	if !c.current(term) {
		return raft.ErrLeadershipLost
	}
	cmd := exec.Command("/kooler", "serve")
	cmd.Env = append(os.Environ(), "KOOLER_BIND=127.0.0.1", "KOOLER_PORT=9003", "KOOLER_DATA="+work)
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	cmd.SysProcAttr = &syscall.SysProcAttr{Pdeathsig: syscall.SIGKILL}
	if err = cmd.Start(); err != nil {
		return err
	}
	c.backend = cmd
	exit := make(chan error, 1)
	c.exit = exit
	go func() { exit <- cmd.Wait(); close(exit) }()
	for c.current(term) {
		select {
		case err := <-exit:
			c.backend = nil
			return fmt.Errorf("storage process exited: %v", err)
		case <-time.After(75 * time.Millisecond):
			conn, err := net.DialTimeout("tcp", local, time.Second)
			if err == nil {
				conn.Close()
				c.term.Store(term)
				return nil
			}
		}
	}
	return raft.ErrLeadershipLost
}

func (c *cluster) manage(ctx context.Context) {
	ticker := time.NewTicker(300 * time.Millisecond)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			if !c.mu.TryLock() {
				continue
			}
			if c.backend != nil {
				select {
				case <-c.exit:
					c.backend = nil
					c.term.Store(0)
				default:
				}
			}
			term := c.node.CurrentTerm()
			if !c.current(term) {
				c.stop()
			} else if c.term.Load() != term {
				if err := c.start(term); err != nil {
					log.Printf("leader activation: %v", err)
				}
			}
			c.mu.Unlock()
		}
	}
}

func unavailable(w http.ResponseWriter) {
	w.Header().Set("Content-Type", "application/xml")
	w.Header().Set("Retry-After", "1")
	w.WriteHeader(503)
	io.WriteString(w, "<Error><Code>ServiceUnavailable</Code></Error>")
}

func (c *cluster) publish(term uint64) error {
	files, err := scan(work)
	if err != nil {
		return err
	}
	if maps.Equal(c.files, files) {
		return nil
	}
	if err = replicate(c.node, term, work, c.files, files); err != nil {
		return err
	}
	c.files = files
	return nil
}

// Hold the write lock until the complete response and committed generation
// are known. A broken backend connection invalidates the working tree.
func (c *cluster) leader(w http.ResponseWriter, r *http.Request) {
	read := r.Method == "GET" || r.Method == "HEAD" || r.Method == "OPTIONS"
	probe := r.Method == "GET" && r.URL.EscapedPath() == "/.kooler/ready"
	if read && !probe {
		c.mu.RLock()
		defer c.mu.RUnlock()
	} else if !read {
		c.mu.Lock()
		defer c.mu.Unlock()
	}
	term := c.term.Load()
	if !c.current(term) || c.node.VerifyLeader().Error() != nil || !c.current(term) {
		unavailable(w)
		return
	}
	if probe {
		_, id := c.node.LeaderWithID()
		w.Header().Set("X-Kooler-Leader", string(id))
		w.Header().Set("X-Kooler-Term", strconv.FormatUint(term, 10))
	}
	req := r.Clone(r.Context())
	req.URL.Scheme, req.URL.Host = "http", local
	req.RequestURI = ""
	req.Close = false
	resp, err := c.loopback.RoundTrip(req)
	if err != nil {
		if !read {
			c.stop()
		}
		unavailable(w)
		return
	}
	defer resp.Body.Close()
	if !read {
		// S3 mutation responses are small XML documents, never object data.
		body, err := io.ReadAll(io.LimitReader(resp.Body, 8<<20))
		if err != nil || len(body) >= 8<<20 || resp.StatusCode >= 500 || !c.current(term) {
			c.stop()
			unavailable(w)
			return
		}
		if err = c.publish(term); err != nil {
			log.Printf("commit failed: %v", err)
			c.stop()
			unavailable(w)
			return
		}
		if !c.current(term) {
			unavailable(w)
			return
		}
		copyHeaders(w, resp)
		w.Write(body)
		return
	}
	copyHeaders(w, resp)
	if _, err = io.Copy(w, resp.Body); err != nil {
		panic(http.ErrAbortHandler)
	}
}
func copyHeaders(w http.ResponseWriter, resp *http.Response) {
	for name, values := range resp.Header {
		if name != "Connection" && name != "Transfer-Encoding" {
			w.Header()[name] = values
		}
	}
	w.WriteHeader(resp.StatusCode)
}

func (c *cluster) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if c.node.State() == raft.Leader {
		c.leader(w, r)
		return
	}
	dest, ok := c.peers[c.node.Leader()]
	if !ok {
		unavailable(w)
		return
	}
	proxy := httputil.ReverseProxy{Transport: c.remote, Rewrite: func(p *httputil.ProxyRequest) {
		p.Out.URL.Scheme, p.Out.URL.Host = "https", dest
		p.Out.URL.RawQuery = p.In.URL.RawQuery
		p.Out.Host = p.In.Host
	}, ErrorHandler: func(w http.ResponseWriter, _ *http.Request, _ error) { unavailable(w) }}
	proxy.ServeHTTP(w, r)
}

func main() {
	syscall.Umask(0077)
	for _, key := range []string{"KOOLER_PEERS", "KOOLER_WRITE_QUORUM", "KOOLER_TLS_CERT", "KOOLER_TLS_KEY"} {
		if _, ok := os.LookupEnv(key); ok {
			log.Fatalf("%s is incompatible with HA", key)
		}
	}
	if _, err := os.Stat("/data/.catalog.sqlite"); !errors.Is(err, os.ErrNotExist) {
		log.Fatal("refusing single-node volume")
	}
	lock, err := os.OpenFile("/data/.cluster-lock", os.O_CREATE|os.O_RDWR, 0600)
	must(err)
	defer lock.Close()
	must(syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB))
	name, err := os.Hostname()
	must(err)
	group := os.Getenv("KOOLER_GROUP")
	config := raft.Configuration{}
	peers := map[raft.ServerAddress]string{}
	var self address
	for i := 0; i < 3; i++ {
		id := group + "-" + strconv.Itoa(i)
		host := id + "." + group + "-headless"
		addr := raft.ServerAddress(host + ":9001")
		config.Servers = append(config.Servers, raft.Server{ID: raft.ServerID(id), Address: addr, Suffrage: raft.Voter})
		if id == name {
			self = address(addr)
		} else {
			peers[addr] = host + ":9002"
		}
	}
	if self == "" || group == "" {
		log.Fatal("expected a three-member StatefulSet")
	}
	client, server := peerTLS()
	listener, err := tls.Listen("tcp", ":9001", server)
	must(err)
	transport := raft.NewNetworkTransport(streams{listener, self, client}, 3, 5*time.Second, os.Stderr)
	defer transport.Close()
	db, err := bolt.NewBoltStore("/data/raft.db")
	must(err)
	defer db.Close()
	snaps, err := raft.NewFileSnapshotStore("/data", 2, os.Stderr)
	must(err)
	exists, err := raft.HasExistingState(db, db, snaps)
	must(err)
	cfg := raft.DefaultConfig()
	cfg.LocalID = raft.ServerID(name)
	cfg.LogLevel = "WARN"
	cfg.SnapshotThreshold = 512
	cfg.TrailingLogs = 128
	if !exists {
		if os.Getenv("KOOLER_BOOTSTRAP") != "1" {
			log.Fatal("refusing to bootstrap an empty replacement PVC")
		}
		must(raft.BootstrapCluster(cfg, db, db, snaps, transport, config))
	}
	stored, err := db.Get([]byte("kooler-member"))
	if !exists {
		must(db.Set([]byte("kooler-member"), []byte(name)))
	} else if err != nil || string(stored) != name {
		log.Fatal("PVC does not belong to this member")
	}
	must(os.RemoveAll("/data/runtime"))
	state := &store{root: "/data/runtime/state"}
	state.reset()
	node, err := raft.NewRaft(cfg, state, db, db, snaps, transport)
	must(err)
	c := &cluster{node: node, state: state, peers: peers,
		remote:   &http.Transport{TLSClientConfig: client, DisableCompression: true, TLSHandshakeTimeout: 5 * time.Second},
		loopback: &http.Transport{DisableCompression: true, IdleConnTimeout: 250 * time.Millisecond}}
	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer cancel()
	go c.manage(ctx)
	public := &http.Server{Addr: ":9000", Handler: c, ReadHeaderTimeout: 10 * time.Second, IdleTimeout: 30 * time.Second}
	internal := &http.Server{Addr: ":9002", Handler: http.HandlerFunc(c.leader), ReadHeaderTimeout: 10 * time.Second, IdleTimeout: 30 * time.Second, TLSConfig: server.Clone()}
	go func() {
		if err := internal.ListenAndServeTLS("", ""); err != http.ErrServerClosed {
			log.Fatal(err)
		}
	}()
	go func() {
		if err := public.ListenAndServe(); err != http.ErrServerClosed {
			log.Fatal(err)
		}
	}()
	<-ctx.Done()
	seconds, _ := strconv.Atoi(os.Getenv("KOOLER_SHUTDOWN_SECONDS"))
	drain, done := context.WithTimeout(context.Background(), time.Duration(seconds)*time.Second)
	defer done()
	public.Shutdown(drain)
	internal.Shutdown(drain)
	if node.State() == raft.Leader {
		node.LeadershipTransfer().Error()
	}
	node.Shutdown().Error()
	c.mu.Lock()
	c.stop()
	c.mu.Unlock()
}
