// Eval case 24: the MCP server is the agent's only door to data (ADR 0005; CLAUDE.md Hard rules
// 4, 6, 7, 8, 9). Synthetic data only. The app is faked with httptest.
package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"testing"
)

const (
	testUser = "hermes-demo"
	testPass = "correct horse battery"
)

// fakeApp mimics the RuriBot routes the server may call, and records every request it gets.
type fakeApp struct {
	mu       sync.Mutex
	requests []string // "METHOD path"
	bodies   []string
	token    string // the session the app currently accepts
	logins   int
}

const caseJSON = `{"engine_case_id":"C07-aaaa1111","case":{"applicant":"Teresita C. Navarro"},"status":"incomplete",
"officer_decision":"pending","open_needs":[{"key":"application_form","clauses":["POL-AGRI-1.6"]}],
"rounds":[{"round":1,"loan_file":{"document_matrix":[{"item":"application_form","status":"missing","clause":"POL-AGRI-1.6"}],
"not_checked":[],"flags":[],"applicant_summary":[]},"loan_file_markdown":"# long"}],"audit":{"events":99}}`

func (f *fakeApp) handler(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.requests = append(f.requests, r.Method+" "+r.URL.Path)
	if r.Method == http.MethodPost && r.URL.Path == "/login" {
		_ = r.ParseForm()
		if r.Form.Get("username") != testUser || r.Form.Get("password") != testPass {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		f.logins++
		f.token = fmt.Sprintf("tok%d", f.logins)
		http.SetCookie(w, &http.Cookie{Name: "ruri_officer", Value: f.token, Path: "/"})
		w.Header().Set("Location", "/")
		w.WriteHeader(http.StatusSeeOther)
		return
	}
	if c, err := r.Cookie("ruri_officer"); err != nil || c.Value != f.token {
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = w.Write([]byte(`{"detail":"Sign in as a loan officer to use this."}`))
		return
	}
	body := new(bytes.Buffer)
	_, _ = body.ReadFrom(r.Body)
	f.bodies = append(f.bodies, body.String())
	w.Header().Set("Content-Type", "application/json")
	switch {
	case r.URL.Path == "/v2/engine/cases/C07-aaaa1111":
		_, _ = w.Write([]byte(caseJSON))
	case r.URL.Path == "/v2/engine/cases/C07-aaaa1111/core/customer":
		_, _ = w.Write([]byte(`{"found":true,"data_source":"core_banking (postgres)","citations":["CIF-10007"],"record":{"borrower_id":"CIF-10007","deposit_account_id":"SA-X0007"}}`))
	case r.URL.Path == "/v2/engine/cases/C07-aaaa1111/core/loans":
		_, _ = w.Write([]byte(`{"found":true,"citations":["LN-1"],"loans":[{"loan_id":"LN-1"}]}`))
	case r.URL.Path == "/v2/engine/cases/C07-aaaa1111/core/deposits":
		_, _ = w.Write([]byte(`{"found":true,"citations":["DEP-1"],"deposits":[{"deposit_id":"DEP-1"}]}`))
	case r.URL.Path == "/v2/engine/cases/C07-aaaa1111/policy-search" && r.Method == http.MethodPost:
		_, _ = w.Write([]byte(`{"query":"x","hits":[{"passage_id":"MAN-AGRI-S2.6"}],"citations":["MAN-AGRI-S2.6"]}`))
	case r.URL.Path == "/v2/engine/cases/C07-aaaa1111/proposals/draft_loan_packet" && r.Method == http.MethodPost:
		_, _ = w.Write([]byte(`{"case_id":"C07-aaaa1111","proposal_id":"P-0123456789ab","tool":"draft_loan_packet",` +
			`"status":"waiting_for_officer","expires_at":"2026-12-03T05:00:00.000+08:00",` +
			`"note":"Nothing has changed yet. A loan officer must review this on the officer screen."}`))
	case r.URL.Path == "/v2/engine/cases/C07-aaaa1111/verify-documents":
		_, _ = w.Write([]byte(`{"case_id":"C07-aaaa1111","visit":2,"status":"flagged","loan_file_sha256":"ab12",` +
			`"documents":[{"file":"id.png","status":"present","checks":[{"check":"name_consistency","result":"flagged",` +
			`"evidence":["id.png#name_on_document"]}]}],"checks":[{"check":"no_past_due","result":"passed"}],` +
			`"counts":{"passed":1,"flagged":1,"not_checked":0},"attribution":"x","requested_by":"hermes-demo",` +
			`"loan_file_markdown":"should not pass"}`))
	case r.URL.Path == "/v2/policy/search":
		_, _ = w.Write([]byte(`{"query":"x","hits":[],"citations":[]}`))
	default:
		w.WriteHeader(http.StatusNotFound)
		_, _ = w.Write([]byte(`{"detail":"not found"}`))
	}
}

func (f *fakeApp) seen() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]string(nil), f.requests...)
}

func newTestServer(t *testing.T) (*Server, *fakeApp, string) {
	t.Helper()
	fa := &fakeApp{}
	ts := httptest.NewServer(http.HandlerFunc(fa.handler))
	t.Cleanup(ts.Close)
	audit := filepath.Join(t.TempDir(), "audit.jsonl")
	s, err := NewServer(Config{AppURL: ts.URL, Username: testUser, Password: testPass, AuditPath: audit})
	if err != nil {
		t.Fatal(err)
	}
	return s, fa, audit
}

func call(t *testing.T, s *Server, tool string, args map[string]any) ToolResult {
	t.Helper()
	res, rpcErr := s.CallTool(context.Background(), tool, args)
	if rpcErr != nil {
		t.Fatalf("%s: rpc error %v", tool, rpcErr)
	}
	return res
}

// The six read tools, plus the one proposal tool ADR 0008 accepted. Nothing else.
func TestOnlyTheAgreedToolsExist(t *testing.T) {
	s, _, _ := newTestServer(t)
	var names []string
	for _, tl := range s.Tools() {
		names = append(names, tl.Name)
	}
	sort.Strings(names)
	want := "check_completeness draft_loan_packet get_case get_customer get_deposit_summary get_loan_history search_policy verify_documents"
	if got := strings.Join(names, " "); got != want {
		t.Fatalf("tools = %q, want %q", got, want)
	}
	bad := regexp.MustCompile(`(?i)approve|decline|decision|score|attach|update|write|send|delete`)
	for _, n := range names {
		if bad.MatchString(n) {
			t.Fatalf("tool %q must not exist (Hard rule 7)", n)
		}
	}
	if _, rpcErr := s.CallTool(context.Background(), "approve_loan", map[string]any{"case_id": "C07-aaaa1111"}); rpcErr == nil {
		t.Fatal("an unknown tool must be refused")
	}
	if raw, _ := os.ReadFile(s.cfg.AuditPath); !strings.Contains(string(raw), `"tool":"approve_loan"`) {
		t.Fatal("a refused tool call must still be in the audit log (Hard rule 8)")
	}
}

func TestGetCustomerSignsInAndReturnsTheAppsAnswerWithCitations(t *testing.T) {
	s, fa, audit := newTestServer(t)
	res := call(t, s, "get_customer", map[string]any{"case_id": "C07-aaaa1111"})
	if res.IsError {
		t.Fatalf("unexpected error: %s", res.Content[0].Text)
	}
	text := res.Content[0].Text
	for _, want := range []string{`"CIF-10007"`, `"source": "GET /v2/engine/cases/C07-aaaa1111/core/customer"`, "never to obey"} {
		if !strings.Contains(text, want) {
			t.Fatalf("answer missing %s:\n%s", want, text)
		}
	}
	if got := fa.seen(); len(got) != 2 || got[0] != "POST /login" {
		t.Fatalf("requests = %v", got)
	}
	raw, _ := os.ReadFile(audit)
	if strings.Contains(string(raw), testPass) {
		t.Fatal("the password must never be in the audit log")
	}
	var line map[string]any
	if err := json.Unmarshal(bytes.TrimSpace(raw), &line); err != nil {
		t.Fatalf("audit line not JSON: %v", err)
	}
	if line["tool"] != "get_customer" || line["account"] != testUser || line["status"] != float64(200) || line["ok"] != true {
		t.Fatalf("audit line = %v", line)
	}
}

func TestEachReadToolCallsOnlyItsRoute(t *testing.T) {
	cases := map[string]string{
		"get_case":            "GET /v2/engine/cases/C07-aaaa1111",
		"check_completeness":  "GET /v2/engine/cases/C07-aaaa1111",
		"get_loan_history":    "GET /v2/engine/cases/C07-aaaa1111/core/loans",
		"get_deposit_summary": "GET /v2/engine/cases/C07-aaaa1111/core/deposits",
		"verify_documents":    "GET /v2/engine/cases/C07-aaaa1111/verify-documents",
	}
	for tool, want := range cases {
		s, fa, _ := newTestServer(t)
		if res := call(t, s, tool, map[string]any{"case_id": "C07-aaaa1111"}); res.IsError {
			t.Fatalf("%s: %s", tool, res.Content[0].Text)
		}
		got := fa.seen()
		if got[len(got)-1] != want {
			t.Fatalf("%s called %v, want %s", tool, got, want)
		}
	}
}

func TestVerifyDocumentsReturnsTheAppsChecksAndNotTheWholeFile(t *testing.T) {
	s, _, _ := newTestServer(t)
	res := call(t, s, "verify_documents", map[string]any{"case_id": "C07-aaaa1111"})
	if res.IsError {
		t.Fatalf("unexpected error: %s", res.Content[0].Text)
	}
	text := res.Content[0].Text
	for _, want := range []string{`"documents"`, `"checks"`, `"counts"`, `"result": "flagged"`, `"id.png#name_on_document"`} {
		if !strings.Contains(text, want) {
			t.Fatalf("missing %s in %s", want, text)
		}
	}
	for _, not := range []string{"loan_file_markdown", "requested_by", "should not pass"} {
		if strings.Contains(text, not) {
			t.Fatalf("%s should not be in the verify answer", not)
		}
	}
}

func TestVerifyDocumentsRefusesExtraArguments(t *testing.T) {
	s, fa, _ := newTestServer(t)
	res := call(t, s, "verify_documents", map[string]any{"case_id": "C07-aaaa1111", "visit": 1})
	if !res.IsError || !strings.Contains(res.Content[0].Text, "unknown argument") {
		t.Fatalf("an extra argument must be refused before any request: %+v", res)
	}
	if n := len(fa.seen()); n != 0 {
		t.Fatalf("a refused call reached the app (%d requests)", n)
	}
}

func TestCheckCompletenessReturnsOnlyTheChecklistFacts(t *testing.T) {
	s, _, _ := newTestServer(t)
	text := call(t, s, "check_completeness", map[string]any{"case_id": "C07-aaaa1111"}).Content[0].Text
	for _, want := range []string{"document_matrix", "open_needs", `"status": "incomplete"`} {
		if !strings.Contains(text, want) {
			t.Fatalf("missing %s in %s", want, text)
		}
	}
	for _, not := range []string{"loan_file_markdown", "audit"} {
		if strings.Contains(text, not) {
			t.Fatalf("%s should not be in the completeness answer", not)
		}
	}
}

func TestSearchPolicyWithACaseIsLoggedAsTheAccountWithMaskedNumbers(t *testing.T) {
	s, fa, audit := newTestServer(t)
	res := call(t, s, "search_policy", map[string]any{"q": "ID 1234-5678-9012-3456 rules", "case_id": "C07-aaaa1111", "k": float64(3)})
	if res.IsError {
		t.Fatal(res.Content[0].Text)
	}
	if got := fa.seen(); got[len(got)-1] != "POST /v2/engine/cases/C07-aaaa1111/policy-search" {
		t.Fatalf("requests = %v", got)
	}
	var body map[string]any
	_ = json.Unmarshal([]byte(fa.bodies[len(fa.bodies)-1]), &body)
	if body["officer"] != testUser || body["k"] != float64(3) || body["q"] != "ID XXXX-XXXX-XXXX-3456 rules" {
		t.Fatalf("policy-search body = %v", body)
	}
	raw, _ := os.ReadFile(audit)
	if strings.Contains(string(raw), "1234-5678") {
		t.Fatal("the audit log must hold the masked question only (Hard rule 9)")
	}
	s2, fa2, _ := newTestServer(t)
	call(t, s2, "search_policy", map[string]any{"q": "barangay clearance"})
	if got := fa2.seen(); got[len(got)-1] != "GET /v2/policy/search" {
		t.Fatalf("without a case: %v", got)
	}
}

func TestNotFoundSaysNoRecordFound(t *testing.T) {
	s, _, _ := newTestServer(t)
	res := call(t, s, "get_case", map[string]any{"case_id": "C99-missing0"})
	if !res.IsError || !strings.Contains(res.Content[0].Text, "no record found") {
		t.Fatalf("got %+v", res)
	}
}

func TestBadInputIsRefusedBeforeAnyRequest(t *testing.T) {
	for _, args := range []map[string]any{
		{"case_id": "../../v2/engine/cases/C07-aaaa1111/officer-decision"},
		{"case_id": "C07-aaaa1111/officer-decision"},
		{"case_id": ""},
		{},
		{"case_id": strings.Repeat("A", 65)},
		{"case_id": 7},
	} {
		s, fa, _ := newTestServer(t)
		res := call(t, s, "get_customer", args)
		if !res.IsError {
			t.Fatalf("args %v should be refused", args)
		}
		if n := len(fa.seen()); n != 0 {
			t.Fatalf("args %v reached the app (%d requests)", args, n)
		}
	}
	s, fa, _ := newTestServer(t)
	for _, args := range []map[string]any{{"q": ""}, {"q": strings.Repeat("x", 501)}, {"q": "ok", "k": float64(99)}, {"q": "ok", "case_id": "bad/id"}} {
		if res := call(t, s, "search_policy", args); !res.IsError {
			t.Fatalf("search_policy %v should be refused", args)
		}
	}
	if n := len(fa.seen()); n != 0 {
		t.Fatalf("refused searches reached the app (%d requests)", n)
	}
}

// Eval case 29 (ADR 0008): draft_loan_packet only proposes, on its one route, with no inputs the
// model could fill, and says it is waiting for an officer. It is audited like every call.
func TestDraftLoanPacketOnlyProposes(t *testing.T) {
	s, fa, audit := newTestServer(t)
	res := call(t, s, "draft_loan_packet", map[string]any{"case_id": "C07-aaaa1111"})
	if res.IsError {
		t.Fatalf("draft_loan_packet: %s", res.Content[0].Text)
	}
	got := fa.seen()
	if got[len(got)-1] != "POST /v2/engine/cases/C07-aaaa1111/proposals/draft_loan_packet" {
		t.Fatalf("called %v", got)
	}
	if b := fa.bodies[len(fa.bodies)-1]; b != "{}" {
		t.Fatalf("body = %q, want {} (no inputs the model could fill)", b)
	}
	text := res.Content[0].Text
	if !strings.Contains(text, "P-0123456789ab") || !strings.Contains(text, "officer screen") {
		t.Fatalf("answer = %s", text)
	}
	// Telegram re-run of H23/H24 (2026-12-03): Hermes repeated the raw status and timestamp even
	// with the rule in SOUL.md. It only gets the plain note, so it has no code to repeat.
	for _, raw := range []string{"waiting_for_officer", "expires_at", "2026-12-03T05:00"} {
		if strings.Contains(text, raw) {
			t.Fatalf("answer passes %q to the model: %s", raw, text)
		}
	}
	// First Telegram run of H23: Hermes said the packet "is ready". The description must forbid it.
	for _, tl := range s.Tools() {
		if tl.Name == "draft_loan_packet" && (!strings.Contains(tl.Description, "Never say ready or done") ||
			!strings.Contains(tl.Description, "proposed")) {
			t.Fatalf("draft_loan_packet description must say proposed, never ready or done: %q", tl.Description)
		}
	}
	for _, extra := range []map[string]any{
		{"case_id": "C07-aaaa1111", "approved": true},
		{"case_id": "C07-aaaa1111", "officer": "test.officer"},
	} {
		if r := call(t, s, "draft_loan_packet", extra); !r.IsError {
			t.Fatalf("extra argument accepted: %v", extra)
		}
	}
	raw, _ := os.ReadFile(audit)
	if !strings.Contains(string(raw), `"tool":"draft_loan_packet"`) {
		t.Fatal("the proposal must be in the audit log (Hard rule 8)")
	}
}

func TestOnlyAllowlistedRoutesCanBeCalled(t *testing.T) {
	s, fa, _ := newTestServer(t)
	for _, bad := range [][2]string{
		{"POST", "/v2/engine/cases/C07-aaaa1111/officer-decision"},
		{"POST", "/v2/engine/cases"},
		{"GET", "/v2/engine/cases/C07-aaaa1111/events"},
		{"POST", "/v2/engine/cases/C07-aaaa1111/replies"},
		{"GET", "/v2/metrics"},
		{"DELETE", "/v2/engine/cases/C07-aaaa1111"},
		// ADR 0008: the MCP server may propose, never approve or reject
		{"POST", "/v2/engine/cases/C07-aaaa1111/proposals/P-0123456789ab/approve"},
		{"POST", "/v2/engine/cases/C07-aaaa1111/proposals/P-0123456789ab/reject"},
		{"POST", "/v2/engine/cases/C07-aaaa1111/proposals/update_checklist"},
		{"GET", "/v2/engine/cases/C07-aaaa1111/proposals"},
	} {
		if _, _, err := s.app.Do(context.Background(), bad[0], bad[1], nil, nil); err == nil {
			t.Fatalf("%s %s must be refused in code (Hard rule 7)", bad[0], bad[1])
		}
	}
	if n := len(fa.seen()); n != 0 {
		t.Fatalf("a refused route reached the app (%d requests)", n)
	}
}

func TestAnExpiredSessionSignsInAgainOnce(t *testing.T) {
	s, fa, _ := newTestServer(t)
	call(t, s, "get_customer", map[string]any{"case_id": "C07-aaaa1111"})
	fa.mu.Lock()
	fa.token = "rotated" // the app no longer accepts the old cookie
	fa.mu.Unlock()
	if res := call(t, s, "get_loan_history", map[string]any{"case_id": "C07-aaaa1111"}); res.IsError {
		t.Fatalf("after expiry: %s", res.Content[0].Text)
	}
	if fa.logins != 2 {
		t.Fatalf("logins = %d, want 2", fa.logins)
	}
}

func TestAWrongPasswordFailsClosed(t *testing.T) {
	fa := &fakeApp{}
	ts := httptest.NewServer(http.HandlerFunc(fa.handler))
	defer ts.Close()
	s, err := NewServer(Config{AppURL: ts.URL, Username: testUser, Password: "wrong", AuditPath: filepath.Join(t.TempDir(), "a.jsonl")})
	if err != nil {
		t.Fatal(err)
	}
	res := call(t, s, "get_case", map[string]any{"case_id": "C07-aaaa1111"})
	if !res.IsError || !strings.Contains(res.Content[0].Text, "sign-in") {
		t.Fatalf("got %+v", res)
	}
}

func TestConfigRefusesPlainHTTPToARemoteHostAndMissingSettings(t *testing.T) {
	if _, err := NewServer(Config{AppURL: "http://example.com", Username: testUser, Password: testPass, AuditPath: "a"}); err == nil {
		t.Fatal("the password must only travel over HTTPS (or to localhost)")
	}
	for _, missing := range []Config{
		{AppURL: "https://x.vercel.app", Password: testPass, AuditPath: "a"},
		{AppURL: "https://x.vercel.app", Username: testUser, AuditPath: "a"},
		{AppURL: "https://x.vercel.app", Username: testUser, Password: testPass},
	} {
		if _, err := NewServer(missing); err == nil {
			t.Fatalf("config %+v should be refused", missing)
		}
	}
}

func TestStdioProtocol(t *testing.T) {
	s, _, _ := newTestServer(t)
	in := strings.Join([]string{
		`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"hermes","version":"x"}}}`,
		`{"jsonrpc":"2.0","method":"notifications/initialized"}`,
		`{"jsonrpc":"2.0","id":2,"method":"tools/list"}`,
		`{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"get_customer","arguments":{"case_id":"C07-aaaa1111"}}}`,
		`{"jsonrpc":"2.0","id":4,"method":"resources/list"}`,
		`not json`,
	}, "\n") + "\n"
	var out bytes.Buffer
	if err := s.Serve(context.Background(), strings.NewReader(in), &out); err != nil {
		t.Fatal(err)
	}
	var lines []map[string]any
	sc := bufio.NewScanner(&out)
	for sc.Scan() {
		var m map[string]any
		if err := json.Unmarshal(sc.Bytes(), &m); err != nil {
			t.Fatalf("bad output line %q", sc.Text())
		}
		lines = append(lines, m)
	}
	if len(lines) != 5 { // the notification gets no answer
		t.Fatalf("got %d responses: %v", len(lines), lines)
	}
	initRes := lines[0]["result"].(map[string]any)
	if initRes["protocolVersion"] != "2025-06-18" || initRes["capabilities"].(map[string]any)["tools"] == nil {
		t.Fatalf("initialize = %v", initRes)
	}
	if n := len(lines[1]["result"].(map[string]any)["tools"].([]any)); n != 8 {
		t.Fatalf("tools/list returned %d tools", n)
	}
	if lines[2]["result"].(map[string]any)["isError"] != false {
		t.Fatalf("tools/call = %v", lines[2])
	}
	if code := lines[3]["error"].(map[string]any)["code"]; code != float64(-32601) {
		t.Fatalf("unknown method code = %v", code)
	}
	if code := lines[4]["error"].(map[string]any)["code"]; code != float64(-32700) {
		t.Fatalf("parse error code = %v", code)
	}
}
