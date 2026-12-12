package config

import (
	"fmt"
	"os"
	"strconv"
	"strings"

	"github.com/joho/godotenv"
)

// Config holds all application configuration.
type Config struct {
	Port                string
	Env                 string // "dev" | "prod"
	DBHost              string
	DBPort              string
	DBUser              string
	DBPassword          string
	DBName              string
	AgentServiceURL     string
	VectorStoreType     string // "weaviate" | "pinecone"
	VectorStoreEndpoint string // e.g., "http://localhost:8080" or pinecone URL
	VectorStoreAPIKey   string // for Pinecone or other SaaS
	AWSRegion           string
	CloudWatchLogGroup  string
	RegistryBackend     string // "dynamodb" (default) | "memory" (local dev, no AWS)

	// Pod-registry cache (ADR 0012; applies to the dynamodb backend only)
	RegistryCacheTTLSeconds      int // snapshot freshness window
	RegistryCacheMaxStaleSeconds int // max age to serve a stale snapshot on refresh error

	// Egress data governance (ADR 0007 / policies/data-governance.md)
	RedactionEnabled      bool // allowlist-redact data sent toward the agent/model (default true)
	RedactionPseudonymize bool // replace identifier values with stable hashes (default false)

	// Events-table retention (ADR 0015). Days=0 disables the janitor.
	EventsRetentionDays            int
	EventsRetentionIntervalMinutes int

	// service_dependency_callers retention (ROADMAP P27 phase 4, caller
	// cardinality). Own dedicated config, not shared with events' — pod
	// names churn on redeploy, so this table's growth profile and the
	// tradeoff of how much history to keep are unrelated to events'. Days=0
	// disables the janitor, same convention as above.
	ServiceDependencyCallersRetentionDays            int
	ServiceDependencyCallersRetentionIntervalMinutes int

	// service_dependency_buckets retention (ROADMAP P27 phase 4, bucketed
	// evidence, ADR 0040). Own dedicated config, same reasoning as callers'
	// above — this table grows by a fixed ~24 rows/day per edge regardless
	// of pod churn, an unrelated growth profile to either events or
	// callers. Days=0 disables the janitor, same convention as above.
	ServiceDependencyBucketsRetentionDays            int
	ServiceDependencyBucketsRetentionIntervalMinutes int

	// Proactive investigation loop (ADR 0016 / spec 009). Opt-in: disabled by default.
	InvestigationEnabled              bool
	InvestigationWebhookURL           string
	InvestigationSweepIntervalMinutes int
	InvestigationMaxPerSweep          int
	InvestigationCooldownMinutes      int
	InvestigationCertCriticalDays     int

	// Phase-3 remediation with mandatory human approval (ADR 0020 / spec 011
	// Use Cases 1+2). Both loops are opt-in and default off; proposals are
	// never auto-executed regardless of confidence.
	AutonomousRemediationEnabled      bool
	DeployGuardianEnabled             bool
	DeployGuardianPollIntervalMinutes int
	DeployGuardianSettleSeconds       int
	RemediationProposalTTLMinutes     int
	RemediationAuthToken              string
	EvalAuthToken                     string

	// Active-verification engagements (ROADMAP P30 phases 2-4, ADR 0033) —
	// same propose/approve-gate shape as remediation above.
	SecurityEngagementProposalTTLMinutes int
	SecurityEngagementAuthToken          string
	SecurityVerifierURL                  string // empty = dispatch fails closed to "failed", never silently skipped
	SecurityVerifierToken                string

	// Blanket middleware-layer bearer check (ADR 0045 follow-up — closes the
	// gap eval_query.go's checkEvalAuth comment flagged and deliberately
	// deferred: "there is no authentication at the middleware or route
	// layer... a larger decision than this endpoint should make"). Required
	// for the AgentCore Gateway's outbound auth to the backend ALB, which is
	// now internet-facing with a real domain. An unset token FAILS CLOSED
	// outside dev, same convention as RemediationAuthToken/EvalAuthToken.
	GatewayAuthToken string

	// Integration.Token Secrets Manager mode (ADR 0025). Empty (default)
	// keeps every existing deployment's plaintext-token behavior unchanged;
	// setting this to e.g. "agentify/dev/integrations" stores new/updated
	// outbound adapter tokens in AWS Secrets Manager instead.
	IntegrationSecretsPrefix string
}

// LoadFromEnv loads configuration from environment variables.
func LoadFromEnv() (*Config, error) {
	// Load .env file if it exists (for local development)
	_ = godotenv.Load()

	cfg := &Config{
		Port:                getEnv("PORT", ":8080"),
		Env:                 getEnv("ENV", "dev"),
		DBHost:              getEnv("DB_HOST", "localhost"),
		DBPort:              getEnv("DB_PORT", "5432"),
		DBUser:              getEnv("DB_USER", "postgres"),
		DBPassword:          getEnv("DB_PASSWORD", ""),
		DBName:              getEnv("DB_NAME", "agentify"),
		AgentServiceURL:     getEnv("AGENT_SERVICE_URL", "http://localhost:8001"),
		VectorStoreType:     getEnv("VECTOR_STORE_TYPE", "weaviate"),
		VectorStoreEndpoint: getEnv("VECTOR_STORE_ENDPOINT", "localhost:8080"),
		VectorStoreAPIKey:   getEnv("VECTOR_STORE_API_KEY", ""),
		AWSRegion:           getEnv("AWS_REGION", "ap-southeast-2"),
		CloudWatchLogGroup:  getEnv("CLOUDWATCH_LOG_GROUP", "/agentify/backend"),
		RegistryBackend:     getEnv("REGISTRY_BACKEND", "dynamodb"),

		RedactionEnabled:      getEnvBool("REDACTION_ENABLED", true),
		RedactionPseudonymize: getEnvBool("REDACTION_PSEUDONYMIZE", false),

		EventsRetentionDays:            getEnvInt("EVENTS_RETENTION_DAYS", 30),
		EventsRetentionIntervalMinutes: getEnvInt("EVENTS_RETENTION_INTERVAL_MINUTES", 60),

		ServiceDependencyCallersRetentionDays:            getEnvInt("SERVICE_DEPENDENCY_CALLERS_RETENTION_DAYS", 30),
		ServiceDependencyCallersRetentionIntervalMinutes: getEnvInt("SERVICE_DEPENDENCY_CALLERS_RETENTION_INTERVAL_MINUTES", 60),

		ServiceDependencyBucketsRetentionDays:            getEnvInt("SERVICE_DEPENDENCY_BUCKETS_RETENTION_DAYS", 30),
		ServiceDependencyBucketsRetentionIntervalMinutes: getEnvInt("SERVICE_DEPENDENCY_BUCKETS_RETENTION_INTERVAL_MINUTES", 60),

		InvestigationEnabled:              getEnvBool("INVESTIGATION_ENABLED", false),
		InvestigationWebhookURL:           getEnv("INVESTIGATION_WEBHOOK_URL", ""),
		InvestigationSweepIntervalMinutes: getEnvInt("INVESTIGATION_SWEEP_INTERVAL_MINUTES", 5),
		InvestigationMaxPerSweep:          getEnvInt("INVESTIGATION_MAX_PER_SWEEP", 5),
		InvestigationCooldownMinutes:      getEnvInt("INVESTIGATION_COOLDOWN_MINUTES", 60),
		InvestigationCertCriticalDays:     getEnvInt("INVESTIGATION_CERT_CRITICAL_DAYS", 7),

		RegistryCacheTTLSeconds:      getEnvInt("REGISTRY_CACHE_TTL_SECONDS", 30),
		RegistryCacheMaxStaleSeconds: getEnvInt("REGISTRY_CACHE_MAX_STALE_SECONDS", 300),

		AutonomousRemediationEnabled:      getEnvBool("AUTONOMOUS_REMEDIATION_ENABLED", false),
		DeployGuardianEnabled:             getEnvBool("DEPLOY_GUARDIAN_ENABLED", false),
		DeployGuardianPollIntervalMinutes: getEnvInt("DEPLOY_GUARDIAN_POLL_INTERVAL_MINUTES", 1),
		DeployGuardianSettleSeconds:       getEnvInt("DEPLOY_GUARDIAN_SETTLE_SECONDS", 30),
		RemediationProposalTTLMinutes:     getEnvInt("REMEDIATION_PROPOSAL_TTL_MINUTES", 30),
		RemediationAuthToken:              getEnv("REMEDIATION_AUTH_TOKEN", ""),
		EvalAuthToken:                     getEnv("EVAL_AUTH_TOKEN", ""),

		SecurityEngagementProposalTTLMinutes: getEnvInt("SECURITY_ENGAGEMENT_PROPOSAL_TTL_MINUTES", 30),
		SecurityEngagementAuthToken:          getEnv("SECURITY_ENGAGEMENT_AUTH_TOKEN", ""),
		SecurityVerifierURL:                  getEnv("SECURITY_VERIFIER_URL", ""),
		SecurityVerifierToken:                getEnv("SECURITY_VERIFIER_TOKEN", ""),

		GatewayAuthToken: getEnv("GATEWAY_AUTH_TOKEN", ""),

		IntegrationSecretsPrefix: getEnv("INTEGRATION_SECRETS_PREFIX", ""),
	}

	// Validate required fields for production
	if cfg.Env == "prod" {
		if cfg.DBPassword == "" {
			return nil, fmt.Errorf("DB_PASSWORD required in production")
		}
	}

	return cfg, nil
}

// getEnv returns an environment variable or a default value.
func getEnv(key, defaultVal string) string {
	if value := os.Getenv(key); value != "" {
		return value
	}
	return defaultVal
}

// getEnvInt parses an integer env var, falling back to a default.
func getEnvInt(key string, defaultVal int) int {
	if value := os.Getenv(key); value != "" {
		if n, err := strconv.Atoi(value); err == nil {
			return n
		}
	}
	return defaultVal
}

// getEnvBool parses a boolean env var ("true"/"1"/"yes"), falling back to a default.
func getEnvBool(key string, defaultVal bool) bool {
	switch strings.ToLower(os.Getenv(key)) {
	case "true", "1", "yes":
		return true
	case "false", "0", "no":
		return false
	default:
		return defaultVal
	}
}
