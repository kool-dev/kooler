package main

import (
	"archive/tar"
	"encoding/binary"
	"errors"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/hashicorp/raft"
)

// The log and Raft snapshots are durable. The state tree is a disposable
// materialization, rebuilt before a new leader starts its Blood server.
type store struct {
	mu      sync.Mutex
	root    string
	pending *os.File
	term    uint64
}

const (
	begin byte = iota
	chunk
	commit
)

func must(err error) {
	// Never continue serving or snapshot a partially applied command.
	if err != nil {
		panic(err)
	}
}

func (s *store) reset() {
	if s.pending != nil {
		must(s.pending.Close())
		s.pending = nil
	}
	must(os.RemoveAll(s.root))
	must(os.MkdirAll(s.root, 0700))
}

func (s *store) Apply(entry *raft.Log) any {
	s.mu.Lock()
	defer s.mu.Unlock()
	// An old HTTP handler can outlive an election. Reject its commands even
	// if this very same server regained leadership before Apply was queued.
	term := binary.BigEndian.Uint64(entry.Data)
	if term != entry.Term {
		return false
	}
	switch entry.Data[8] {
	case begin:
		if s.pending != nil {
			must(s.pending.Close())
		}
		f, err := os.Create(s.root + ".txn")
		must(err)
		s.pending, s.term = f, term
	case chunk:
		if s.pending == nil || s.term != term {
			return false
		}
		_, err := s.pending.Write(entry.Data[9:])
		must(err)
	case commit:
		if s.pending == nil || s.term != term {
			return false
		}
		_, err := s.pending.Seek(0, 0)
		must(err)
		must(unpack(s.root, s.pending))
		must(s.pending.Close())
		s.pending = nil
		must(os.Remove(s.root + ".txn"))
	default:
		panic("unknown cluster log format")
	}
	return true
}

func unpack(root string, src io.Reader) error {
	r := tar.NewReader(src)
	for {
		h, err := r.Next()
		if err == io.EOF {
			return nil
		}
		if err != nil {
			return err
		}
		if !fs.ValidPath(h.Name) || h.Name == "." {
			return errors.New("bad cluster path")
		}
		path := filepath.Join(root, h.Name)
		if h.PAXRecords["kooler.delete"] == "1" {
			if err := os.Remove(path); err != nil {
				return err
			}
			// Drop empty upload and history directories after their last file.
			for d := filepath.Dir(path); d != root; d = filepath.Dir(d) {
				if os.Remove(d) != nil {
					break
				}
			}
			continue
		}
		if h.Typeflag != tar.TypeReg {
			return errors.New("invalid cluster file")
		}
		if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
			return err
		}
		f, err := os.CreateTemp(filepath.Dir(path), ".restore-")
		if err != nil {
			return err
		}
		_, err = io.Copy(f, r)
		closeErr := f.Close()
		if err != nil {
			return err
		}
		if closeErr != nil {
			return closeErr
		}
		if err = os.Rename(f.Name(), path); err != nil {
			return err
		}
	}
}

type stamp struct {
	ino    uint64
	size   int64
	change syscall.Timespec
}
type inventory map[string]stamp

func scan(root string) (inventory, error) {
	files := inventory{}
	err := filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
		if err != nil || path == root {
			return err
		}
		name, err := filepath.Rel(root, path)
		if err != nil {
			return err
		}
		// Bucket trees include multipart uploads, versions and configuration.
		// Root-level locks, staging and the derived SQLite index stay local.
		if strings.HasPrefix(name, ".") && name != ".sse-key-id" {
			if d.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}
		if d.IsDir() {
			return nil
		}
		info, err := d.Info()
		if err != nil {
			return err
		}
		if !info.Mode().IsRegular() {
			return errors.New("unexpected cluster file")
		}
		st := info.Sys().(*syscall.Stat_t)
		files[name] = stamp{st.Ino, st.Size, st.Ctim}
		return nil
	})
	return files, err
}

func pack(dst io.Writer, root string, old, current inventory) error {
	w := tar.NewWriter(dst)
	for name := range old {
		if _, ok := current[name]; ok {
			continue
		}
		if err := w.WriteHeader(&tar.Header{Name: name, Mode: 0600, PAXRecords: map[string]string{"kooler.delete": "1"}}); err != nil {
			return err
		}
	}
	for name, st := range current {
		if old[name] == st {
			continue
		}
		if err := w.WriteHeader(&tar.Header{Name: name, Mode: 0600, Size: st.size}); err != nil {
			return err
		}
		f, err := os.Open(filepath.Join(root, name))
		if err != nil {
			return err
		}
		_, err = io.Copy(w, f)
		f.Close()
		if err != nil {
			return err
		}
	}
	return w.Close()
}

// Only snapshot committed boundaries. Hard links pin immutable state files
// while Raft writes the snapshot in the background.
type snapshot struct {
	root  string
	files inventory
}

func (s *store) Snapshot() (raft.FSMSnapshot, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.pending != nil {
		return nil, raft.ErrNothingNewToSnapshot
	}
	files, err := scan(s.root)
	if err != nil {
		return nil, err
	}
	tmp, err := os.MkdirTemp(filepath.Dir(s.root), "pin-")
	if err != nil {
		return nil, err
	}
	for name := range files {
		path := filepath.Join(tmp, name)
		if err = os.MkdirAll(filepath.Dir(path), 0700); err == nil {
			err = os.Link(filepath.Join(s.root, name), path)
		}
		if err != nil {
			os.RemoveAll(tmp)
			return nil, err
		}
	}
	return &snapshot{tmp, files}, nil
}
func (p *snapshot) Persist(sink raft.SnapshotSink) error {
	if err := pack(sink, p.root, nil, p.files); err != nil {
		sink.Cancel()
		return err
	}
	return sink.Close()
}
func (p *snapshot) Release() { os.RemoveAll(p.root) }
func (s *store) Restore(r io.ReadCloser) error {
	defer r.Close()
	s.mu.Lock()
	defer s.mu.Unlock()
	s.reset()
	return unpack(s.root, r)
}

// Each entry is bounded even for multipart assemblies. Only commit makes a
// complete tar stream visible; an interrupted stream is replaced by begin.
type transaction struct {
	node *raft.Raft
	term uint64
	buf  []byte
}

func (t *transaction) send(op byte) error {
	data := make([]byte, 9+len(t.buf))
	binary.BigEndian.PutUint64(data, t.term)
	data[8] = op
	copy(data[9:], t.buf)
	t.buf = t.buf[:0]
	f := t.node.Apply(data, 5*time.Second)
	if err := f.Error(); err != nil {
		return err
	}
	if f.Response() != true {
		return raft.ErrLeadershipLost
	}
	return nil
}
func (t *transaction) Write(b []byte) (int, error) {
	n := len(b)
	for len(b) > 0 {
		size := min(len(b), cap(t.buf)-len(t.buf))
		t.buf = append(t.buf, b[:size]...)
		b = b[size:]
		if len(t.buf) == cap(t.buf) {
			if err := t.send(chunk); err != nil {
				return n - len(b), err
			}
		}
	}
	return n, nil
}

func replicate(node *raft.Raft, term uint64, work string, old, current inventory) error {
	t := transaction{node, term, make([]byte, 0, 512*1024)}
	if err := t.send(begin); err != nil {
		return err
	}
	if err := pack(&t, work, old, current); err != nil {
		return err
	}
	if len(t.buf) > 0 {
		if err := t.send(chunk); err != nil {
			return err
		}
	}
	return t.send(commit)
}
