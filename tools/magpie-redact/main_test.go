package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"io"
	"strings"
	"testing"
)

func command(op byte, id uint64, data string) []byte {
	var b bytes.Buffer
	b.WriteByte(op)
	binary.Write(&b, binary.BigEndian, id)
	binary.Write(&b, binary.BigEndian, uint32(len(data)))
	b.WriteString(data)
	return b.Bytes()
}

func ask(t *testing.T, w *worker, op byte, id uint64, data string, want byte) string {
	t.Helper()
	in := bytes.NewReader(command(op, id, data))
	out := new(bytes.Buffer)
	if err := w.step(in, out); err != nil {
		t.Fatal(err)
	}
	b := out.Bytes()
	if len(b) < 5 || b[0] != want || int(binary.BigEndian.Uint32(b[1:5])) != len(b)-5 || in.Len() != 0 {
		t.Fatalf("op %c: expected %c, response bytes %d, status %q", op, want, len(b), b[:min(1, len(b))])
	}
	return string(b[5:])
}

func maskOne(t *testing.T, w *worker, id uint64) string {
	t.Helper()
	out := ask(t, w, 'M', id, "{\"mode\":\"off\"}\n"+`{"input":"password=unit-fixture-only-123"}`, '+')
	var v struct{ Input string }
	if err := json.Unmarshal([]byte(out), &v); err != nil || !strings.Contains(v.Input, "{{SECRET_") || strings.Contains(v.Input, "fixture") {
		t.Fatal("missing masked password")
	}
	return strings.TrimPrefix(v.Input, "password=")
}

func TestRoundTripAndSplit(t *testing.T) {
	w := new(worker)
	p := maskOne(t, w, 1)
	if p != maskOne(t, w, 2) {
		t.Fatal("different tag in one scope")
	}
	event := func(s string) string {
		return `data: {"type":"response.function_call_arguments.delta","item_id":"fc_test","output_index":0,"delta":"` + s + `"}` + "\n\n"
	}
	a := ask(t, w, 'S', 1, event(p[:7]), '+')
	if got := ask(t, w, 'J', 2, `{"type":"function_call","arguments":"{\"v\":\"`+p+`\"}"}`, '+'); got != "" {
		t.Fatal("early JSON")
	}
	b := ask(t, w, 'S', 1, event(p[7:]), '+')
	c := ask(t, w, 'F', 1, "", '+')
	if !strings.Contains(a+b+c, "unit-fixture-only-123") || strings.Contains(a+b+c, "{{SECRET_") {
		t.Fatal("split placeholder did not restore")
	}
	if !strings.Contains(ask(t, w, 'F', 2, "", '+'), "unit-fixture-only-123") {
		t.Fatal("JSON tool not restored")
	}
	if len(w.calls) != 0 {
		t.Fatal("writer not released")
	}
}

func TestActionsAndModes(t *testing.T) {
	for _, tc := range []struct {
		mode, action  string
		want          byte
		masked, email bool
	}{
		{"off", "", '+', true, false}, {"normal", "", '+', true, true}, {"strict", "", '+', true, true},
		{"normal", "warn", '!', false, true}, {"strict", "block", 'B', false, false},
	} {
		t.Run(tc.mode+tc.action, func(t *testing.T) {
			w := new(worker)
			config := `{"mode":"` + tc.mode + `"}`
			if tc.action != "" {
				config = `{"mode":"` + tc.mode + `","actions":{"SECRET":"` + tc.action + `"}}`
			}
			data := `{"input":"password=unit-fixture-only-123 and contact me unit-mirai-827@miraihub-lab.org"}`
			out := ask(t, w, 'M', 1, config+"\n"+data, tc.want)
			if tc.want == 'B' {
				if out != "SECRET" || len(w.calls) > 0 {
					t.Fatal("block included payload or retained writer")
				}
				return
			}
			if strings.Contains(out, "unit-fixture-only-123") == tc.masked || strings.Contains(out, "unit-mirai-827@") == tc.email {
				t.Fatal("profile mismatch")
			}
			ask(t, w, 'C', 1, "", '+')
			if len(w.calls) > 0 {
				t.Fatal("cancel retained writer")
			}
		})
	}
}

func TestMalformedAndUnknown(t *testing.T) {
	w := new(worker)
	for _, payload := range []string{"", "bad\n{}", "{}\n{}", `{"mode":"strict"}` + "\n{", `{"mode":"debug"}` + "\n{}", `{"mode":"off","actions":{"TOKEN":"ignore"}}` + "\n{}"} {
		if got := ask(t, w, 'M', 1, payload, 'E'); got != "" {
			t.Fatal("error exposed payload")
		}
	}
	ask(t, w, 'S', 77, "data: {}\n\n", 'E')
	if err := w.step(bytes.NewReader(command('M', 1, "truncated")[:14]), io.Discard); err == nil {
		t.Fatal("truncation ignored")
	}
}

func TestCumulativeLimitIsPerWriter(t *testing.T) {
	chunk := bytes.Repeat([]byte{'x'}, maxFrame/4)
	for _, op := range []byte{'J', 'S'} {
		t.Run(string(op), func(t *testing.T) {
			w := new(worker)
			maskOne(t, w, 1)
			maskOne(t, w, 2)
			for range 4 {
				if code, out := w.handle(op, 1, chunk); code != '+' || len(out) != 0 {
					t.Fatal("incomplete response rejected before the limit")
				}
			}
			ask(t, w, op, 1, "x", 'E')
			ask(t, w, 'F', 1, "", 'E')
			ask(t, w, 'J', 2, "{}", '+')
			if ask(t, w, 'F', 2, "", '+') != "{}" {
				t.Fatal("one writer's failure affected its sibling")
			}
		})
	}
}

func TestSplitSSEBoundariesResetBudget(t *testing.T) {
	w := new(worker)
	maskOne(t, w, 1)
	chunk := append([]byte("data: "), bytes.Repeat([]byte{'x'}, maxFrame/8)...)
	for i := range 9 {
		sep := []byte("\n\n")
		if i%2 == 0 {
			sep = []byte("\r\n\r\n")
		}
		code, out := w.handle('S', 1, chunk)
		if code != '+' || len(out) != 0 {
			t.Fatal("incomplete event rejected or emitted early")
		}
		for _, b := range sep {
			if code, out = w.handle('S', 1, []byte{b}); code != '+' {
				t.Fatal("stream lifetime used instead of a single event")
			}
		}
		if len(out) != len(chunk)+len(sep) || !bytes.HasPrefix(out, chunk) {
			t.Fatal("completed event was not emitted")
		}
	}
	ask(t, w, 'F', 1, "", '+')
}

func TestInvalidWriterCommandsDiscardPartialOutput(t *testing.T) {
	for _, op := range []byte{'S', 'F', 'C', '?'} {
		w := new(worker)
		maskOne(t, w, 1)
		ask(t, w, 'J', 1, "{\"private\":", '+')
		if reply := ask(t, w, op, 1, "invalid", 'E'); reply != "" {
			t.Fatal("bad command exposed buffered bytes")
		}
		ask(t, w, 'F', 1, "", 'E')
		ask(t, w, 'C', 1, "", '+')
	}
}

type shortWriter struct{}

func (shortWriter) Write(p []byte) (int, error) { return len(p) - 1, nil }

func TestFramingErrorsAreFatal(t *testing.T) {
	large := command('M', 1, "")
	binary.BigEndian.PutUint32(large[9:], maxFrame+1)
	for _, bad := range [][]byte{large, large[:10], command('M', 1, "body")[:13]} {
		var w worker
		out := new(bytes.Buffer)
		if err := w.step(bytes.NewReader(bad), out); err == nil || err == io.EOF || out.Len() != 0 {
			t.Fatalf("partial or oversized frame accepted, err=%v", err)
		}
	}
	var w worker
	if err := w.step(bytes.NewReader(command('C', 1, "")), shortWriter{}); err != io.ErrShortWrite {
		t.Fatal("short reply would desynchronize the pipe")
	}
}

func TestWriterCapacityAndCancellation(t *testing.T) {
	w := new(worker)
	const request = "{\"mode\":\"off\"}\n{\"input\":\"test\"}"
	for id := uint64(1); id <= maxStreams; id++ {
		ask(t, w, 'M', id, request, '+')
	}
	ask(t, w, 'M', maxStreams+1, request, 'E')
	ask(t, w, 'C', maxStreams, "", '+')
	ask(t, w, 'M', 1, request, 'E')
	ask(t, w, 'M', maxStreams+1, request, '+')
	ask(t, w, 'F', maxStreams, "", 'E')
	for id := uint64(1); id <= maxStreams+1; id++ {
		ask(t, w, 'C', id, "", '+')
	}
	if len(w.calls) != 0 {
		t.Fatal("cancellation leaked a writer")
	}
}
