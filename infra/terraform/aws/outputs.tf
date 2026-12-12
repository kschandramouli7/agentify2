output "cluster_name" {
  value       = module.eks.cluster_name
  description = "EKS cluster name — use with: aws eks update-kubeconfig --name <value>"
}

output "cluster_endpoint" {
  value     = module.eks.cluster_endpoint
  sensitive = true
}

output "ecr_backend_url" {
  value = aws_ecr_repository.this["backend"].repository_url
}

output "ecr_agent_url" {
  value = aws_ecr_repository.this["agent"].repository_url
}

output "ecr_discovery_url" {
  value = aws_ecr_repository.this["discovery"].repository_url
}

output "rds_endpoint" {
  value     = aws_db_instance.this.address
  sensitive = true
}

output "db_secret_arn" {
  value = aws_secretsmanager_secret.db.arn
}

output "anthropic_secret_arn" {
  value       = aws_secretsmanager_secret.anthropic.arn
  description = "Fill this secret with your ANTHROPIC_API_KEY after apply."
}

output "ci_role_arn" {
  value       = aws_iam_role.ci.arn
  description = "Set as AWS_ROLE_ARN in GitHub Actions secrets."
}

output "backend_irsa_role_arn" {
  value = module.backend_irsa.iam_role_arn
}

output "agent_irsa_role_arn" {
  value = module.agent_irsa.iam_role_arn
}

# ── ALB TLS (ADR 0045 follow-up) ─────────────────────────────────────────────
output "acm_certificate_arn" {
  value       = try(aws_acm_certificate_validation.api[0].certificate_arn, null)
  description = "Null until manage_domain = true and apply has completed. Paste into infra/kubernetes/ingress.yaml's commented-out alb.ingress.kubernetes.io/certificate-arn annotation, then uncomment the HTTPS listen-port/ssl-redirect/ssl-policy lines there — do this only after this output is non-null."
}

output "domain_hosted_zone_id" {
  value       = try(data.aws_route53_zone.agentify[0].zone_id, null)
  description = "Hosted zone Route53 Domains auto-created when agentify-io.dev was registered."
}

# ── P15 test log-platform (ADR 0021) ─────────────────────────────────────────
output "clusters" {
  value       = local.log_platform_clusters
  description = "Clusters onboarded to the log pipeline — read by scripts/onboard_cluster_logging.sh (terraform output -json clusters) so cluster config lives in exactly one place."
}

output "log_platform_firehose_stream_name" {
  value       = try(aws_kinesis_firehose_delivery_stream.logs[0].name, null)
  description = "Firehose delivery stream name — used by scripts/onboard_cluster_logging.sh to render the Fargate logging ConfigMap."
}

output "log_platform_athena_workgroup" {
  value       = try(aws_athena_workgroup.logs[0].name, null)
  description = "Athena workgroup for querying the test log harness (null when enable_log_platform_test = false). Not a production connector target — see ADR 0021."
}

output "log_platform_glue_table" {
  value       = try("${aws_glue_catalog_database.logs[0].name}.${aws_glue_catalog_table.logs[0].name}", null)
  description = "Glue database.table to query from Athena for the test log harness."
}

output "log_platform_glue_database" {
  value       = try(aws_glue_catalog_database.logs[0].name, null)
  description = "Glue database name alone (backend's ATHENA_DATABASE env var — see GET /api/log-source)."
}

output "log_platform_glue_table_name" {
  value       = try(aws_glue_catalog_table.logs[0].name, null)
  description = "Glue table name alone, no database prefix (backend's ATHENA_TABLE env var — see GET /api/log-source)."
}

output "log_test_base_image_repos" {
  value       = { for k, r in aws_ecr_repository.log_test_base_images : k => r.repository_url }
  description = "ECR repos for the Docker Hub base images mirrored for the Fargate log test harness (alpine, nginx) — used by scripts/mirror_base_images.sh."
}
