package main

// The MCP server's only way to the app. It signs in as one officer account (ADR 0005, decision 2:
// the demo version), keeps the session cookie, and may call only the allowlisted read routes
// below. Anything else is refused here, in code, before a request leaves (Hard rule 7).

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/cookiejar"
	"net/url"
	"regexp"
	"strings"
	"sync"
	"time"
)

const caseIDPattern = `[A-Za-z0-9-]{3,64}`

var caseIDRe = regexp.MustCompile(`^` + caseIDPattern + `$`)

// allowedRoutes: method -> path patterns. Reads, the logged policy search on a Case, and one
// proposal route per write tool built (ADR 0008): a proposal changes nothing until an officer
// approves it on the officer screen. The approve and reject routes are never listed here. No route
// that records a decision, sends a message, or touches the core.
var allowedRoutes = map[string][]*regexp.Regexp{
	http.MethodGet: {
		regexp.MustCompile(`^/v2/engine/cases/` + caseIDPattern + `$`),
		regexp.MustCompile(`^/v2/engine/cases/` + caseIDPattern + `/core/(customer|loans|deposits)$`),
		regexp.MustCompile(`^/v2/engine/cases/` + caseIDPattern + `/verify-documents$`),
		regexp.MustCompile(`^/v2/policy/search$`),
	},
	http.MethodPost: {
		regexp.MustCompile(`^/v2/engine/cases/` + caseIDPattern + `/policy-search$`),
		regexp.MustCompile(`^/v2/engine/cases/` + caseIDPattern + `/proposals/draft_loan_packet$`),
	},
}

// ErrSignIn: the app refused the MCP server's officer account.
var ErrSignIn = errors.New("sign-in failed: the app refused the MCP server's officer account")

const maxResponse = 4 << 20 // 4 MB: a Case view is well under this

type AppClient struct {
	base     *url.URL
	username string
	password string
	http     *http.Client
	mu       sync.Mutex
	signedIn bool
}

func NewAppClient(base *url.URL, username, password string) *AppClient {
	jar, _ := cookiejar.New(nil)
	return &AppClient{
		base: base, username: username, password: password,
		http: &http.Client{
			Jar:     jar,
			Timeout: 60 * time.Second,
			// The sign-in answers 303; nothing else should redirect. Never follow one.
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		},
	}
}

func routeAllowed(method, path string) bool {
	for _, re := range allowedRoutes[method] {
		if re.MatchString(path) {
			return true
		}
	}
	return false
}

func (c *AppClient) signIn(ctx context.Context) error {
	form := url.Values{"username": {c.username}, "password": {c.password}}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.base.JoinPath("/login").String(),
		strings.NewReader(form.Encode()))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	resp, err := c.http.Do(req)
	if err != nil {
		return fmt.Errorf("the app could not be reached for sign-in: %w", err)
	}
	defer resp.Body.Close()
	_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, maxResponse))
	if resp.StatusCode != http.StatusSeeOther {
		return ErrSignIn
	}
	c.signedIn = true
	return nil
}

// Do calls one allowlisted route and returns the body and status. A refused session signs in again
// once. `body` is sent as JSON when not nil.
func (c *AppClient) Do(ctx context.Context, method, path string, query url.Values, body any) ([]byte, int, error) {
	if !routeAllowed(method, path) {
		return nil, 0, fmt.Errorf("route not allowed: %s %s", method, path)
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if !c.signedIn {
		if err := c.signIn(ctx); err != nil {
			return nil, 0, err
		}
	}
	out, status, err := c.send(ctx, method, path, query, body)
	if err == nil && status == http.StatusUnauthorized {
		c.signedIn = false
		if err := c.signIn(ctx); err != nil {
			return nil, 0, err
		}
		out, status, err = c.send(ctx, method, path, query, body)
		if err == nil && status == http.StatusUnauthorized {
			return nil, status, ErrSignIn
		}
	}
	return out, status, err
}

func (c *AppClient) send(ctx context.Context, method, path string, query url.Values, body any) ([]byte, int, error) {
	u := c.base.JoinPath(path)
	if query != nil {
		u.RawQuery = query.Encode()
	}
	var rdr io.Reader
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return nil, 0, err
		}
		rdr = bytes.NewReader(b)
	}
	req, err := http.NewRequestWithContext(ctx, method, u.String(), rdr)
	if err != nil {
		return nil, 0, err
	}
	req.Header.Set("Accept", "application/json")
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, 0, fmt.Errorf("the app could not be reached: %w", err)
	}
	defer resp.Body.Close()
	out, err := io.ReadAll(io.LimitReader(resp.Body, maxResponse))
	return out, resp.StatusCode, err
}
