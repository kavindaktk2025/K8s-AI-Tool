output "cluster_name" {
  value = module.eks.cluster_name
}

output "update_kubeconfig" {
  value = "aws eks update-kubeconfig --region ${var.region} --name ${module.eks.cluster_name}"
}

output "opensearch_endpoint" {
  value = aws_opensearch_domain.logs.endpoint
}

output "opensearch_dashboards" {
  value = "https://${aws_opensearch_domain.logs.dashboard_endpoint}"
}

output "firehose_stream" {
  value = aws_kinesis_firehose_delivery_stream.logs.name
}

output "log_index" {
  value = var.log_index_name
}
