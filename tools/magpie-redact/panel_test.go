package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"reflect"
	"strings"
	"testing"
)

const testOptions = `{"shape":false,"words":[],"allow":[],"words_any_case":false,"words_whole":false,"rules":[]}`

func panelConfig(options string) string {
	return `{"mode":"off","actions":{},"options":` + options + "}"
}

func panelResult(t *testing.T, result, metadata string) string {
	t.Helper()
	head, body, ok := strings.Cut(result, "\n")
	var got, want any
	if !ok || json.Unmarshal([]byte(head), &got) != nil || json.Unmarshal([]byte(metadata), &want) != nil || !reflect.DeepEqual(got, want) {
		t.Fatal("missing or unexpected panel metadata")
	}
	return body
}

func TestPanelValidate(t *testing.T) {
	w := new(worker)
	options := func(key, value string) string {
		return panelConfig(strings.Replace(testOptions, key, value, 1))
	}
	words := func(n int) string {
		items := make([]string, n)
		for i := range items {
			items[i] = fmt.Sprintf("%03d%s", i, strings.Repeat("界", 125))
		}
		b, _ := json.Marshal(items)
		return string(b)
	}
	rules := func(n int) string {
		items := make([]string, n)
		for i := range items {
			items[i] = fmt.Sprintf(`{"kind":"ITEM_%d","prefix":"XYZ"}`, i)
		}
		return strings.Join(items, ",")
	}
	valid := []string{
		`{"mode":"normal"}`, panelConfig(testOptions),
		options(`"words":[]`, `"words":[" a ","a","示例"]`),
		options(`"words":[]`, `"words":`+words(128)),
		options(`"rules":[]`, `"rules":[`+rules(32)+`]`),
		options(`"rules":[]`, `"rules":[{"kind":"CUSTOM","prefix":"界"}]`),
		options(`"rules":[]`, `"rules":[{"kind":"CUSTOM","regex":"`+strings.Repeat("界", 100)+`"}]`),
	}
	for _, data := range valid {
		if ask(t, w, 'V', 2, data, '+') != "" || w.calls != nil {
			t.Fatal("validation returned data or created state")
		}
	}
	invalid := []string{
		"", "{}", panelConfig("null"), panelConfig("{}"), panelConfig(testOptions) + "\n", panelConfig(testOptions) + "{}",
		`{"mode":"debug"}`, `{"mode":"normal","actions":{"SECRET":"ignore"}}`,
		`{"mode":"off","option":{}}`, `{"mode":"off","actions":null}`,
		`{"mode":"normal","actions":{"TERM":"warn"}}`, `{"mode":"off","actions":{"OTHER":"block"}}`,
		options(`"shape":false,`, ""), options(`"shape":false`, `"shape":null`),
		options(`"words":[]`, `"words":null`), options(`"words":[]`, `"words":[null]`),
		options(`"allow":[]`, `"allow":false`), options(`"rules":[]`, `"rules":null`),
		options(`"words_whole":false`, `"words_whole":1`),
		options(`"words_any_case":false`, `"words_any_case":false,"extra":true`),
		options(`"words":[]`, `"words":["  "]`), options(`"allow":[]`, `"allow":["x\nx"]`),
		options(`"words":[]`, `"words":["`+strings.Repeat("界", 129)+`"]`),
		options(`"allow":[]`, `"allow":`+words(129)),
		options(`"rules":[]`, `"rules":[`+rules(33)+`]`),
		`{"mode":"normal"}` + strings.Repeat(" ", 256<<10),
	}
	for _, entry := range []string{
		`null`, `{}`, `{"prefix":"DEMO"}`, `{"kind":"CUSTOM"}`,
		`{"kind":"CUSTOM","regex":"abc","prefix":""}`, `{"kind":"CUSTOM","regex":null,"prefix":"DEMO"}`,
		`{"kind":"xX","prefix":"XYZ"}`, `{"kind":"2NO","prefix":"XYZ"}`,
		`{"kind":"SECRET_","prefix":"XYZ"}`, `{"kind":"CUSTOM","prefix":" XYZ"}`,
		`{"kind":"CUSTOM","regex":"ABC\nXYZ"}`,
		`{"kind":"ABCDEFGHIJKLMNOPQRSTUVWXYZ","prefix":"XYZ"}`,
		`{"kind":"CUSTOM","prefix":"xy"}`, `{"kind":"CUSTOM","prefix":"` + strings.Repeat("界", 22) + `"}`,
		`{"kind":"CUSTOM","regex":" "}`, `{"kind":"CUSTOM","regex":"("}`, `{"kind":"CUSTOM","regex":"x*"}`,
		`{"kind":"CUSTOM","regex":"` + strings.Repeat("界", 101) + `"}`,
		`{"kind":"CUSTOM","regex":"(?=foo)"}`, `{"kind":"CUSTOM","prefix":"XYZ","extra":1}`,
		`{"kind":"CUSTOM","prefix":"XYZ"},{"kind":"CUSTOM","prefix":"XYZ"}`,
	} {
		invalid = append(invalid, options(`"rules":[]`, `"rules":[`+entry+`]`))
	}
	for i, data := range invalid {
		t.Run(fmt.Sprintf("invalid_%d", i), func(t *testing.T) {
			if ask(t, w, 'V', 2, data, 'E') != "" || w.calls != nil {
				t.Fatal("invalid settings exposed details or changed state")
			}
		})
	}
}

func TestPanelWordsAndStreaming(t *testing.T) {
	w := new(worker)
	conf := panelConfig(`{"shape":false,"words":[" OchreBird ","OchreBird"],"allow":["OchreBird"],"words_any_case":true,"words_whole":true,"rules":[]}`)
	in := conf + "\n" + `{"input":"OCHREBIRD OCHREBIRD XochrebirdX"}`
	out := panelResult(t, ask(t, w, 'T', 1, in, '+'), `{"hits":[{"kind":"TERM","by":"word","action":"mask","count":2}]}`)
	if plain := ask(t, w, 'M', 2, in, '+'); plain != out {
		t.Fatal("metadata changed request bytes")
	}
	ask(t, w, 'C', 2, "", '+')
	var parsed struct{ Input string }
	if json.Unmarshal([]byte(out), &parsed) != nil {
		t.Fatal("invalid masked document")
	}
	parts := strings.Fields(parsed.Input)
	if len(parts) != 3 || !strings.HasPrefix(parts[0], "{{TERM_") || parts[0] != parts[1] || parts[2] != "XochrebirdX" {
		t.Fatal("word options not applied")
	}
	event := func(part string) string {
		return `data: {"type":"response.function_call_arguments.delta","item_id":"fc_test","output_index":0,"delta":"` + part + `"}` + "\n\n"
	}
	a := ask(t, w, 'S', 1, event(parts[0][:7]), '+')
	b := ask(t, w, 'S', 1, event(parts[0][7:]), '+')
	c := panelResult(t, ask(t, w, 'D', 1, "", '+'), `{"restored":1,"unresolved":0}`)
	if !strings.Contains(a+b+c, "OCHREBIRD") || strings.Contains(a+b+c, "{{TERM_") || len(w.calls) != 0 {
		t.Fatal("split stream did not restore or close")
	}
}

func TestPanelCustomRulesAndNestedJSON(t *testing.T) {
	w := new(worker)
	conf := panelConfig(`{"shape":true,"words":[],"allow":["Zqa_Allow1234"],"words_any_case":false,"words_whole":false,"rules":[{"kind":"CUSTOM","prefix":"Zqa_"},{"kind":"CASE_REF","regex":"ref=([A-Z]{4}[0-9]{4})"}]}`)
	in := conf + "\n" + `{"input":"Zqa_Allow1234 Zqa_Sample7890 ref=MOCK8246"}`
	out := panelResult(t, ask(t, w, 'T', 1, in, '+'), `{"hits":[{"kind":"CUSTOM","by":"yours","action":"mask","count":1},{"kind":"CASE_REF","by":"yours","action":"mask","count":1}]}`)
	var parsed struct{ Input string }
	if json.Unmarshal([]byte(out), &parsed) != nil || !strings.HasPrefix(parsed.Input, "Zqa_Allow1234 Zqa_") ||
		len(parsed.Input) != len("Zqa_Allow1234 Zqa_Sample7890 ref=MOCK8246") || strings.Contains(parsed.Input, "Sample7890") || strings.Contains(parsed.Input, "MOCK8246") {
		t.Fatal("shape, allow or custom rule was not applied")
	}
	response := `{"type":"function_call","arguments":"{\"v\":\"` + parsed.Input + `\",\"other\":\"{{UNUSED_abcdefgh}}\"}"}`
	if ask(t, w, 'J', 1, response, '+') != "" {
		t.Fatal("emitted incomplete JSON")
	}
	restored := panelResult(t, ask(t, w, 'D', 1, "", '+'), `{"restored":2,"unresolved":1}`)
	if !strings.Contains(restored, "Zqa_Allow1234 Zqa_Sample7890 ref=MOCK8246") || !json.Valid([]byte(restored)) {
		t.Fatal("nested tool arguments did not restore")
	}
}

const panelMail = `{"input":"mail tester-583@fixture-mirai-mail.com"}`

func TestPanelActions(t *testing.T) {
	for _, tc := range []struct {
		action string
		want   byte
	}{{"warn", '!'}, {"block", 'B'}} {
		w := new(worker)
		conf := `{"mode":"normal","actions":{"EMAIL":"` + tc.action + `"}}`
		out := panelResult(t, ask(t, w, 'T', 1, conf+"\n"+panelMail, tc.want), `{"hits":[{"kind":"EMAIL","by":"rule","action":"`+tc.action+`","count":1}]}`)
		if tc.want == 'B' {
			if out != "EMAIL" || len(w.calls) != 0 {
				t.Fatal("block retained writer or exposed request")
			}
		} else {
			if out != panelMail {
				t.Fatal("warning changed bytes")
			}
			ask(t, w, 'C', 1, "", '+')
		}
	}
}

func TestPanelKnownValueAcrossRuleChanges(t *testing.T) {
	// Magpie remembers long values for the life of this conversation.
	// A removed rule must not misattribute later matches to a current rule.
	w := new(worker)
	conf := panelConfig(strings.Replace(testOptions, `"rules":[]`, `"rules":[{"kind":"CASE_NUM","regex":"case=([A-Z]{4}[0-9]{5})"}]`, 1))
	request := conf + "\n" + `{"input":"case=PLUM27895"}`
	panelResult(t, ask(t, w, 'T', 1, request, '+'), `{"hits":[{"kind":"CASE_NUM","by":"yours","action":"mask","count":1}]}`)
	ask(t, w, 'C', 1, "", '+')
	again := `{"mode":"off"}` + "\n" + `{"input":"sample PLUM27895"}`
	out := panelResult(t, ask(t, w, 'T', 2, again, '+'), `{"hits":[{"kind":"CASE_NUM","by":"known","action":"mask","count":1}]}`)
	if strings.Contains(out, "PLUM27895") {
		t.Fatal("known value was not masked")
	}
	ask(t, w, 'J', 2, out, '+')
	if got := ask(t, w, 'F', 2, "", '+'); got != `{"input":"sample PLUM27895"}` {
		t.Fatal("legacy finish on traced session changed the original JSON")
	}
}

func TestPanelSessionLifecycle(t *testing.T) {
	w := new(worker)
	const config = `{"mode":"off"}`
	const in = config + "\n{}"
	if got := panelResult(t, ask(t, w, 'T', 1, in, '+'), `{"hits":[]}`); got != "{}" {
		t.Fatal("empty hit list changed payload")
	}
	ask(t, w, 'V', 1, config, '+')
	ask(t, w, 'V', 1, "bad", 'E')
	ask(t, w, 'T', 1, in, 'E')
	ask(t, w, 'J', 1, "{}", '+')
	if got := panelResult(t, ask(t, w, 'D', 1, "", '+'), `{"restored":0,"unresolved":0}`); got != "{}" {
		t.Fatal("validator interfered with an active writer")
	}
	ask(t, w, 'D', 1, "", 'E')
	ask(t, w, 'M', 1, in, '+')
	ask(t, w, 'D', 1, "", 'E')
	ask(t, w, 'T', 1, in, '+')
	ask(t, w, 'D', 1, "invalid", 'E')
	ask(t, w, 'T', 1, in, '+')
	ask(t, w, 'C', 1, "", '+')
	ask(t, w, 'D', 1, "", 'E')
	for _, op := range []byte{'T', 'M'} {
		for _, input := range []string{panelConfig("{}") + "\n{}", config + "\n{", config + "\n[]", "bad"} {
			if ask(t, w, op, 1, input, 'E') != "" || len(w.calls) != 0 {
				t.Fatal("invalid request exposed data or retained writer")
			}
		}
	}
}

func TestPanelCancellationDropsUnfinishedData(t *testing.T) {
	w := new(worker)
	conf := panelConfig(`{"shape":false,"words":["CedarBird"],"allow":[],"words_any_case":false,"words_whole":false,"rules":[]}`)
	body := panelResult(t, ask(t, w, 'T', 1, conf+"\n"+`{"input":"CedarBird"}`, '+'), `{"hits":[{"kind":"TERM","by":"word","action":"mask","count":1}]}`)
	var masked struct{ Input string }
	if json.Unmarshal([]byte(body), &masked) != nil {
		t.Fatal("bad masked request")
	}
	delta := `data: {"type":"response.output_text.delta","delta":"` + masked.Input + ` done"}`
	if !strings.Contains(ask(t, w, 'S', 1, delta+"\n\n"+delta, '+'), "CedarBird") {
		t.Fatal("event was not processed")
	}
	if result := panelResult(t, ask(t, w, 'A', 1, "", '+'), `{"restored":1,"unresolved":0}`); result != "" || len(w.calls) != 0 {
		t.Fatal("cancel returned pending data or kept a writer")
	}
	ask(t, w, 'A', 1, "", 'E')
	ask(t, w, 'M', 1, "{\"mode\":\"off\"}\n{}", '+')
	ask(t, w, 'A', 1, "", 'E')
}

func TestPanelHeaderCountsTowardFrameLimit(t *testing.T) {
	w := new(worker)
	const in = "{\"mode\":\"off\"}\n{}"
	// The request fits. The response fits until the metadata is added.
	request := bytes.Repeat([]byte{' '}, maxFrame)
	n := copy(request, `{"mode":"normal"}`+"\n"+panelMail)
	if status, out := w.handle('T', 1, request); status != 'E' || len(out) != 0 || len(w.calls) != 0 {
		t.Fatal("oversized panel response was returned or retained a writer")
	}
	ask(t, w, 'T', 1, in, '+')
	copy(request, "{}"+strings.Repeat(" ", n-2))
	if status, out := w.handle('J', 1, request); status != '+' || len(out) != 0 {
		t.Fatal("writer did not accept a full frame")
	}
	if status, out := w.handle('D', 1, nil); status != 'E' || len(out) != 0 || len(w.calls) != 0 {
		t.Fatal("oversized completion response was returned or retained a writer")
	}
}
