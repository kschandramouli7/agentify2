package api

import (
	"bufio"
	"crypto/subtle"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/chan/agentify/backend/internal/telemetry"
)

// statusRecorder captures the response status code for logging + metrics.
type statusRecorder struct {
	http.ResponseWriter
	status int
}

func (r *statusRecorder) WriteHeader(code int) {
	r.status = code
	r.ResponseWriter.WriteHeader(code)
}

// Hijack passes through to the underlying ResponseWriter's http.Hijacker.
// Wrapping http.ResponseWriter in a struct — even via embedding — does not
// promote Hijack(): http.ResponseWriter's interface doesn't declare it, so
// only the wrapper's own explicit methods are visible to a type assertion
// against http.Hijacker. Without this, every request through this
// middleware silently loses the ability to hijack the connection, breaking
// any WebSocket upgrade (HandleCollectorConnect's gorilla/websocket.Upgrade)
// with "response does not implement http.Hijacker" — confirmed live
// (2026-08-29) via the first real Discovery collector connection attempt
// against this middleware.
func (r *statusRecorder) Hijack() (net.Conn, *bufio.ReadWriter, error) {
	hj, ok := r.ResponseWriter.(http.Hijacker)
	if !ok {
		return nil, nil, fmt.Errorf("underlying ResponseWriter does not support hijacking")
	}
	return hj.Hijack()
}

// gatewayAuthExempt reports whether path is already authenticated some other
// way and must not also be gated by checkGatewayAuth:
//   - /health: the ALB target-group health check and the K8s liveness/
//     readiness probes call this with no Authorization header at all.
//   - /admin/eval/query: checkEvalAuth (eval_query.go) already fails closed
//     outside dev on its own EVAL_AUTH_TOKEN.
//   - /admin/remediation/*/approve|reject and
//     /admin/security-engagements/*/approve|reject: checkRemediationAuth /
//     checkSecurityEngagementAuth already fail closed outside dev on their
//     own dedicated tokens. Requiring GATEWAY_AUTH_TOKEN here too would force
//     every existing caller (admin console, Slack/PagerDuty webhooks) to
//     start sending a second credential for no added safety.
func gatewayAuthExempt(path string) bool {
	if path == "/health" || path == "/admin/eval/query" {
		return true
	}
	if strings.HasPrefix(path, "/admin/remediation/") || strings.HasPrefix(path, "/admin/security-engagements/") {
		return strings.HasSuffix(path, "/approve") || strings.HasSuffix(path, "/reject")
	}
	return false
}

// checkGatewayAuth authorises every route not covered by gatewayAuthExempt —
// closing the gap checkEvalAuth's comment (eval_query.go) deliberately left
// open: "there is no authentication at the middleware or route layer...
// Adding it there instead would cover /api/query and the ingest path too,
// which is a larger decision than this endpoint should make." That decision
// is now forced: the backend ALB is internet-facing behind a real domain
// (ADR 0045 follow-up), and the AgentCore Gateway's outbound call to it needs
// a credential to present.
//
// Accepts either GATEWAY_AUTH_TOKEN (the Gateway's own credential) or a
// still-valid per-tenant CollectorToken (ADR 0022), so the existing fleet
// collectors keep working unchanged — they already send their token as a
// Bearer header on every request (normalize.py's push_event).
//
// An unset GATEWAY_AUTH_TOKEN FAILS CLOSED outside dev, same convention as
// checkRemediationAuth/checkEvalAuth.
func (h *Handler) checkGatewayAuth(r *http.Request) bool {
	const prefix = "Bearer "
	auth := r.Header.Get("Authorization")
	if !strings.HasPrefix(auth, prefix) {
		return h.gatewayAuthToken == "" && (h.gatewayEnv == "dev" || h.gatewayEnv == "")
	}
	token := strings.TrimPrefix(auth, prefix)

	if h.gatewayAuthToken != "" && subtle.ConstantTimeCompare([]byte(token), []byte(h.gatewayAuthToken)) == 1 {
		return true
	}
	if h.integrationStore != nil {
		if _, err := h.integrationStore.GetIntegrationByCollectorToken(r.Context(), token); err == nil {
			return true
		}
	}
	return h.gatewayAuthToken == "" && (h.gatewayEnv == "dev" || h.gatewayEnv == "")
}

// Middleware wraps the HTTP handler with logging, metrics, and the blanket
// auth gate (checkGatewayAuth).
func NewMiddleware(next http.Handler, logger *slog.Logger, h *Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		logger.Info("request started", "method", r.Method, "path", r.URL.Path)

		if !gatewayAuthExempt(r.URL.Path) && !h.checkGatewayAuth(r) {
			logger.Warn("request rejected: gateway auth failed", "method", r.Method, "path", r.URL.Path)
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}

		// TODO: add rate limiting middleware

		rec := &statusRecorder{ResponseWriter: w, status: http.StatusOK}
		next.ServeHTTP(rec, r)

		// Record metrics. r.URL.Path is bounded (routes carry no path-param ids — ADR 0011).
		elapsed := time.Since(start)
		telemetry.HTTPRequestsTotal.WithLabelValues(r.Method, r.URL.Path, strconv.Itoa(rec.status)).Inc()
		telemetry.HTTPRequestDuration.WithLabelValues(r.Method, r.URL.Path).Observe(elapsed.Seconds())

		logger.Info("request completed",
			"method", r.Method,
			"path", r.URL.Path,
			"status", rec.status,
			"latency_ms", elapsed.Milliseconds(),
		)
	})
}
