# ALB TLS — resolves the HTTPS decision parked on 2026-08-29
# (infra/kubernetes/ingress.yaml has HTTPS annotations commented out:
# "HTTPS requires an ACM certificate + domain"). Prerequisite for AgentCore
# Gateway (ADR 0045), whose targets require an https:// endpoint.
#
# var.domain_name (agentify-io.dev) was already registered directly via the
# Route53 console — not by Terraform, and not re-attempted here. Route53
# Domains auto-creates a public hosted zone at registration time, so this
# file only needs to look that zone up (data source, read-only) rather than
# create or adopt it.
#
# Entirely gated behind var.manage_domain (default false). Flipping it to
# true and running `terraform apply` will:
#   1. Look up the existing hosted zone for var.domain_name.
#   2. Request a DNS-validated ACM cert for api.agentify-io.dev (or whatever
#      api_subdomain/domain_name resolve to) in that zone, and wait for
#      validation.
#   3. Add a CNAME for api.agentify-io.dev -> the existing ALB
#      (var.alb_dns_name). A plain CNAME is fine here since this is a
#      subdomain, not the zone apex — no ALB-hosted-zone-ID alias record
#      needed.
#
# This does NOT touch infra/kubernetes/ingress.yaml. That file's HTTPS
# annotations (certificate-arn, ssl-redirect, listen-ports, ssl-policy) stay
# commented out until this has actually been applied and
# output.acm_certificate_arn exists — uncommenting them first would point the
# ALB at a certificate that doesn't exist yet and break the live Ingress.

data "aws_route53_zone" "agentify" {
  count        = var.manage_domain ? 1 : 0
  name         = "${var.domain_name}."
  private_zone = false
}

resource "aws_acm_certificate" "api" {
  count = var.manage_domain ? 1 : 0

  domain_name       = "${var.api_subdomain}.${var.domain_name}"
  validation_method = "DNS"

  lifecycle {
    create_before_destroy = true
  }

  tags = {
    Project = var.project
  }
}

resource "aws_route53_record" "api_cert_validation" {
  for_each = var.manage_domain ? {
    for dvo in aws_acm_certificate.api[0].domain_validation_options : dvo.domain_name => {
      name   = dvo.resource_record_name
      type   = dvo.resource_record_type
      record = dvo.resource_record_value
    }
  } : {}

  zone_id = data.aws_route53_zone.agentify[0].zone_id
  name    = each.value.name
  type    = each.value.type
  records = [each.value.record]
  ttl     = 60
}

resource "aws_acm_certificate_validation" "api" {
  count = var.manage_domain ? 1 : 0

  certificate_arn         = aws_acm_certificate.api[0].arn
  validation_record_fqdns = [for r in aws_route53_record.api_cert_validation : r.fqdn]
}

resource "aws_route53_record" "api_alb" {
  count = var.manage_domain ? 1 : 0

  zone_id = data.aws_route53_zone.agentify[0].zone_id
  name    = "${var.api_subdomain}.${var.domain_name}"
  type    = "CNAME"
  ttl     = 300
  records = [var.alb_dns_name]
}
