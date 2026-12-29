package main

import (
	"bytes"
	"encoding/binary"
	"io"
	"os"
	"path/filepath"
	"testing"

	"github.com/hashicorp/raft"
)

type memorySink struct{ bytes.Buffer }

func (*memorySink) ID() string    { return "test" }
func (*memorySink) Close() error  { return nil }
func (*memorySink) Cancel() error { return nil }

func TestTransactionAndSnapshot(t *testing.T) {
	s := &store{root: filepath.Join(t.TempDir(), "state")}
	s.reset()
	command := func(term, handler uint64, op byte, payload []byte) bool {
		b := make([]byte, 9)
		binary.BigEndian.PutUint64(b, handler)
		b[8] = op
		return s.Apply(&raft.Log{Term: term, Data: append(b, payload...)}).(bool)
	}
	if command(2, 1, begin, nil) {
		t.Fatal("accepted stale term")
	}
	command(2, 2, begin, nil)
	command(2, 2, chunk, []byte("incomplete"))
	if _, err := s.Snapshot(); err != raft.ErrNothingNewToSnapshot {
		t.Fatal("snapshotted a partial change")
	}
	if command(3, 3, commit, nil) {
		t.Fatal("committed an older transaction")
	}
	source := t.TempDir()
	name := "bucket/.created"
	must(os.Mkdir(filepath.Join(source, "bucket"), 0700))
	must(os.WriteFile(filepath.Join(source, name), []byte("first"), 0600))
	must(os.WriteFile(filepath.Join(source, ".catalog.sqlite"), []byte("local"), 0600))
	files, err := scan(source)
	must(err)
	if len(files) != 1 {
		t.Fatal("included local state")
	}
	apply := func(old, next inventory) {
		var data bytes.Buffer
		must(pack(&data, source, old, next))
		command(3, 3, begin, nil)
		command(3, 3, chunk, data.Bytes())
		if !command(3, 3, commit, nil) {
			t.Fatal("failed commit")
		}
	}
	apply(nil, files)
	snap, err := s.Snapshot()
	must(err)
	defer snap.Release()
	apply(files, nil)
	path := filepath.Join(s.root, name)
	if _, err = os.Stat(path); !os.IsNotExist(err) {
		t.Fatal("delete not applied")
	}
	sink := new(memorySink)
	must(snap.Persist(sink))
	must(s.Restore(io.NopCloser(sink)))
	data, err := os.ReadFile(path)
	must(err)
	if string(data) != "first" {
		t.Fatal("pinned snapshot changed after delete")
	}
}
