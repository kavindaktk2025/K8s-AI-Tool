# Vector DB: Amazon OpenSearch Service with the k-NN plugin.
# Stores raw logs + Titan embeddings (knn_vector) -> usable for keyword, vector and hybrid (RAG) search by an LLM.

resource "aws_opensearch_domain" "logs" {
  domain_name    = "${local.name}-logs"
  engine_version = "OpenSearch_2.17"

  cluster_config {
    instance_type  = var.opensearch_instance_type
    instance_count = 1
  }

  ebs_options {
    ebs_enabled = true
    volume_type = "gp3"
    volume_size = var.opensearch_volume_gb
  }

  encrypt_at_rest { enabled = true }
  node_to_node_encryption { enabled = true }

  domain_endpoint_options {
    enforce_https       = true
    tls_security_policy = "Policy-Min-TLS-1-2-2019-07"
  }

  advanced_options = {
    "rest.action.multi.allow_explicit_index" = "true"
  }

  # Public endpoint but IAM-signed requests only (any IAM principal in this account that is
  # granted es:ESHttp*). Lab setup - for production put the domain in the VPC / enable FGAC.
  access_policies = jsonencode({
    Version = "2012-10-17"
    Statement = concat([{
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:root" }
      Action    = "es:ESHttp*"
      Resource  = "arn:aws:es:${var.region}:${data.aws_caller_identity.current.account_id}:domain/${local.name}-logs/*"
      }],
      # Browser access to Dashboards from the listed IPs only (unsigned requests)
      length(var.dashboards_allowed_cidrs) == 0 ? [] : [{
        Effect    = "Allow"
        Principal = { AWS = "*" }
        Action    = "es:ESHttp*"
        Resource  = "arn:aws:es:${var.region}:${data.aws_caller_identity.current.account_id}:domain/${local.name}-logs/*"
        Condition = { IpAddress = { "aws:SourceIp" = var.dashboards_allowed_cidrs } }
    }])
  })
}
