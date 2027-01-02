// This process belongs to exactly one gateway conversation. Upstream Magpie
// keeps known values in package globals. Never retarget a worker to another scope.
package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"time"

	"github.com/yetone/magpie/internal/redact"
)

const (
	maxFrame   = 32 << 20
	maxConfig  = 256 << 10
	maxStreams = 32
)

type config struct {
	Mode    string            `json:"mode"`
	Actions map[string]string `json:"actions"`
	Options json.RawMessage   `json:"options"`
}

func (c config) options() (redact.Options, bool) {
	o := redact.Options{Secrets: true, Personal: c.Mode != "off", Actions: c.Actions, Route: "xingchi"}
	switch c.Mode {
	case "off", "normal":
	case "strict":
		o.Kinds = map[string]bool{}
		for _, cat := range redact.Categories {
			o.Kinds[cat.ID] = true
		}
	default:
		return o, false
	}
	for kind, act := range c.Actions {
		if !redact.KindName(kind) || (act != redact.Block && act != redact.Warn) {
			return o, false
		}
	}
	return o, true
}

// The HTTP writer is the unmodified upstream implementation. The sink only
// holds the bytes the gateway can deliver now, never the whole SSE session.
type sink struct {
	header  http.Header
	buf     bytes.Buffer
	invalid bool
}

func (s *sink) Header() http.Header { return s.header }
func (s *sink) WriteHeader(int)     {}
func (s *sink) Write(b []byte) (int, error) {
	if len(b) > maxFrame-s.buf.Len() {
		s.invalid = true
		return 0, io.ErrShortBuffer
	}
	return s.buf.Write(b)
}

type response struct {
	dest   sink
	rw     *redact.Writer
	format byte
	traced bool

	buffered int
	suffix   uint32
	comment  bool
}

// Writer buffers a whole JSON body or the unfinished SSE event internally.
// Bound those across pipe frames, without capping a long-running stream.
func (r *response) fits(data []byte) bool {
	if r.format == 'J' {
		r.buffered += len(data)
		return r.buffered <= maxFrame
	}
	for _, b := range data {
		if r.buffered == 0 {
			r.comment = b == ':'
			r.suffix = 0
		}
		r.buffered++
		if r.buffered > maxFrame {
			return false
		}
		r.suffix = r.suffix<<8 | uint32(b)
		// Match redact.Writer's eventEnd and leading commentLines, even
		// when the blank line is split between successive pipe writes.
		if b == '\n' && (r.comment || r.buffered == 1 ||
			r.buffered == 2 && r.suffix == 0x0d0a ||
			uint16(r.suffix) == 0x0a0a || r.suffix == 0x0d0a0d0a) {
			r.buffered = 0
		}
	}
	return true
}

type worker struct {
	calls map[uint64]*response
}

func (w *worker) mask(id uint64, data []byte, traced bool) (byte, []byte) {
	if w.calls[id] != nil || len(w.calls) >= maxStreams {
		return 'E', nil
	}
	head, body, ok := bytes.Cut(data, []byte{'\n'})
	if !ok || len(body) == 0 || body[0] != '{' || !json.Valid(body) {
		return 'E', nil
	}
	o, ok := parseConfig(head, !traced)
	if !ok {
		return 'E', nil
	}
	var given []string
	var blocked string
	var hits hitSummary
	if traced {
		hits = newHitSummary()
	}
	status := byte('+')
	o.Seen = func(hit redact.Hit) {
		if traced {
			hits.add(hit)
		}
		switch hit.Action {
		case redact.Block:
			if blocked == "" {
				blocked = hit.Kind
			}
		case redact.Warn:
			status = '!'
		}
		if hit.Placeholder != "" {
			given = append(given, hit.Placeholder)
		}
	}
	out, n := redact.MaskJSON(body, o)
	if blocked != "" {
		if traced {
			return withHeader('B', hits, []byte(blocked))
		}
		return 'B', []byte(blocked)
	}
	if n == 0 {
		out = body
	}
	if len(out) > maxFrame || !json.Valid(out) {
		return 'E', nil
	}
	if traced {
		status, out = withHeader(status, hits, out)
		if status == 'E' {
			return 'E', nil
		}
	}
	r := &response{dest: sink{header: make(http.Header)}, traced: traced}
	r.rw = redact.NewWriter(&r.dest)
	r.rw.Given(given)
	if w.calls == nil {
		w.calls = make(map[uint64]*response)
	}
	w.calls[id] = r
	return status, out
}

func (w *worker) handle(op byte, id uint64, data []byte) (byte, []byte) {
	switch op {
	case 'V':
		if _, ok := parseConfig(data, false); !ok {
			return 'E', nil
		}
		return '+', nil
	case 'M', 'T':
		return w.mask(id, data, op == 'T')
	}
	r := w.calls[id]
	if op == 'C' && len(data) == 0 {
		delete(w.calls, id)
		return '+', nil
	}
	if r == nil {
		return 'E', nil
	}
	switch op {
	case 'A':
		// Abort without flushing a partial event. Report only the counters
		// already accumulated by the native writer and discard all output.
		delete(w.calls, id)
		if len(data) != 0 || !r.traced {
			return 'E', nil
		}
		return withHeader('+', restoreSummary(r.rw), nil)
	case 'S', 'J':
		if r.format == 0 {
			r.format = op
			ct := "application/json"
			if op == 'S' {
				ct = "text/event-stream"
			}
			r.dest.header.Set("Content-Type", ct)
		}
		if r.format != op || !r.fits(data) {
			delete(w.calls, id)
			return 'E', nil
		}
		if _, err := r.rw.Write(data); err != nil {
			delete(w.calls, id)
			return 'E', nil
		}
	case 'F', 'D':
		delete(w.calls, id)
		if len(data) != 0 || (op == 'D' && !r.traced) {
			return 'E', nil
		}
		r.rw.Finish()
	default:
		delete(w.calls, id)
		return 'E', nil
	}
	if r.dest.invalid {
		delete(w.calls, id)
		return 'E', nil
	}
	result := r.dest.buf.Bytes()
	if op == 'D' {
		return withHeader('+', restoreSummary(r.rw), result)
	}
	if r.dest.buf.Cap() > 64<<10 {
		r.dest.buf = bytes.Buffer{}
	} else {
		r.dest.buf.Reset()
	}
	return '+', result
}

func writePart(out io.Writer, data []byte) error {
	n, err := out.Write(data)
	if err == nil && n != len(data) {
		return io.ErrShortWrite
	}
	return err
}

// Requests have an opcode, an 8-byte writer ID, a 4-byte length, then data.
// Replies have a status, a 4-byte length and data. A partial frame is fatal.
// Never send exception details, values or hit hints to stderr or in errors.
func (w *worker) step(in io.Reader, out io.Writer) error {
	var request [13]byte
	if _, err := io.ReadFull(in, request[:]); err != nil {
		return err
	}
	size := binary.BigEndian.Uint32(request[9:])
	if size > maxFrame {
		return errors.New("frame too large")
	}
	watchdog := time.AfterFunc(30*time.Second, func() { os.Exit(3) })
	defer watchdog.Stop()
	data := make([]byte, size)
	if _, err := io.ReadFull(in, data); err != nil {
		if err == io.EOF {
			return io.ErrUnexpectedEOF
		}
		return err
	}
	code, reply := w.handle(request[0], binary.BigEndian.Uint64(request[1:]), data)
	var header [5]byte
	header[0] = code
	binary.BigEndian.PutUint32(header[1:], uint32(len(reply)))
	if err := writePart(out, header[:]); err != nil {
		return err
	}
	if len(reply) == 0 {
		return nil
	}
	return writePart(out, reply)
}

func main() {
	// Unhandled failures close the pipe. The gateway fails the protected request.
	defer func() {
		if recover() != nil {
			os.Exit(2)
		}
	}()
	var w worker
	for {
		if err := w.step(os.Stdin, os.Stdout); err != nil {
			if err == io.EOF {
				return
			}
			os.Exit(1)
		}
	}
}
