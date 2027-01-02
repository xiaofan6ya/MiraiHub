package main

import (
	"bytes"
	"encoding/json"
	"regexp"
	"slices"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/yetone/magpie/internal/redact"
)

// The gateway exposes only these action categories. A rule may introduce
// its own label, but setting a word or rule must not enable new overrides.
func actionKind(kind string) bool {
	switch kind {
	case "API_KEY", "TOKEN", "PASSWORD", "PRIVATE_KEY", "SECRET", "WALLET_KEY",
		"WIF_KEY", "BIP32_KEY", "SOLANA_KEY", "SOLANA_KEYPAIR", "NEAR_KEY",
		"SUI_KEY", "APTOS_KEY", "STELLAR_KEY", "NOSTR_KEY", "AGE_KEY",
		"ZCASH_KEY", "SEED_PHRASE", "EMAIL", "PHONE", "ID_CARD", "BANK_CARD",
		"SSN", "PASSPORT", "IBAN", "BIRTHDAY", "MAC", "SERIAL", "USCC",
		"USERNAME", "HOSTNAME", "IP", "BUCKET":
		return true
	}
	return false
}

func parseConfig(data []byte, legacy bool) (redact.Options, bool) {
	c := config{Actions: make(map[string]string)}
	if len(data) > maxConfig || json.Unmarshal(data, &c) != nil {
		return redact.Options{}, false
	}
	// Preserve the old M contract for callers without panel settings.
	if legacy && c.Options == nil {
		return c.options()
	}
	if bytes.ContainsAny(data, "\r\n") || !utf8.Valid(data) || c.Actions == nil {
		return redact.Options{}, false
	}
	var fields map[string]json.RawMessage
	if json.Unmarshal(data, &fields) != nil {
		return redact.Options{}, false
	}
	for name := range fields {
		if name != "mode" && name != "actions" && name != "options" {
			return redact.Options{}, false
		}
	}
	o, ok := c.options()
	if !ok {
		return o, false
	}
	for kind := range c.Actions {
		if !actionKind(kind) {
			return o, false
		}
	}
	if c.Options == nil {
		return o, true
	}
	ok = applyOptions(c.Options, &o)
	return o, ok
}

var ruleKind = regexp.MustCompile(`^[A-Z][A-Z0-9_]{0,23}$`)

func applyOptions(data []byte, o *redact.Options) bool {
	var settings struct {
		Shape        *bool               `json:"shape"`
		Words        []string            `json:"words"`
		Allow        []string            `json:"allow"`
		WordsAnyCase *bool               `json:"words_any_case"`
		WordsWhole   *bool               `json:"words_whole"`
		Rules        []map[string]string `json:"rules"`
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if dec.Decode(&settings) != nil || settings.Shape == nil || settings.WordsAnyCase == nil ||
		settings.WordsWhole == nil || settings.Rules == nil || len(settings.Rules) > redact.MaxRules {
		return false
	}
	o.Shape = *settings.Shape
	o.WordsAnyCase = *settings.WordsAnyCase
	o.WordsWhole = *settings.WordsWhole
	var ok bool
	if o.Words, ok = cleanWords(settings.Words); !ok {
		return false
	}
	if o.Allow, ok = cleanWords(settings.Allow); !ok {
		return false
	}
	rules := make([]redact.Rule, 0, len(settings.Rules))
	for _, entry := range settings.Rules {
		if len(entry) != 2 || !ruleKind.MatchString(entry["kind"]) ||
			strings.IndexFunc(entry["prefix"], unicode.IsControl) >= 0 ||
			strings.IndexFunc(entry["regex"], unicode.IsControl) >= 0 {
			return false
		}
		rules = append(rules, redact.Rule{Kind: entry["kind"], Prefix: entry["prefix"], Regex: entry["regex"]})
	}
	checked, err := redact.CheckRules(rules)
	// Reject dropped or renamed rules. For example, a trailing underscore
	// could turn a custom label into an existing category with a warn action.
	if err != nil || !slices.Equal(checked, rules) {
		return false
	}
	o.Rules = checked
	return true
}

func cleanWords(in []string) ([]string, bool) {
	if in == nil || len(in) > 128 {
		return nil, false
	}
	seen := make(map[string]bool, len(in))
	out := in[:0]
	for _, word := range in {
		if strings.IndexFunc(word, unicode.IsControl) >= 0 {
			return nil, false
		}
		word = strings.TrimSpace(word)
		if word == "" || utf8.RuneCountInString(word) > 128 {
			return nil, false
		}
		if !seen[word] {
			out = append(out, word)
			seen[word] = true
		}
	}
	return out, true
}

// Project only aggregate keys from Seen. Never serialize redact.Hit or
// Writer.Put directly, since both contain request-specific placeholders.
type hitKey struct {
	Kind   string `json:"kind"`
	By     string `json:"by"`
	Action string `json:"action"`
}

type hitCount struct {
	hitKey
	Count int `json:"count"`
}

type hitSummary struct {
	Hits  []hitCount `json:"hits"`
	index map[hitKey]int
}

func newHitSummary() hitSummary {
	return hitSummary{Hits: []hitCount{}, index: make(map[hitKey]int)}
}

func (h *hitSummary) add(hit redact.Hit) {
	key := hitKey{Kind: hit.Kind, By: hit.By, Action: hit.Action}
	if key.Action == "" {
		key.Action = "mask"
	}
	i, found := h.index[key]
	if !found {
		i = len(h.Hits)
		h.index[key] = i
		h.Hits = append(h.Hits, hitCount{hitKey: key})
	}
	h.Hits[i].Count++
}

type restoration struct {
	Restored   int `json:"restored"`
	Unresolved int `json:"unresolved"`
}

func restoreSummary(rw *redact.Writer) restoration {
	s := restoration{Unresolved: rw.Unresolved()}
	for _, count := range rw.Put() {
		s.Restored += count
	}
	return s
}

func withHeader(status byte, summary any, body []byte) (byte, []byte) {
	header, err := json.Marshal(summary)
	if err != nil || len(header)+1 > maxFrame-len(body) {
		return 'E', nil
	}
	return status, append(append(header, '\n'), body...)
}
