variable "region" {
  type    = string
  default = "us-east-1" # Titan embeddings v2 is available here
}

variable "name" {
  description = "Prefix for all resources / EKS cluster name"
  type        = string
  default     = "eks-anomaly-lab"
}

variable "cluster_version" {
  type    = string
  default = "1.33"
}

variable "node_instance_type" {
  type    = string
  default = "t3.medium"
}

variable "node_desired_size" {
  type    = number
  default = 3
}

variable "opensearch_instance_type" {
  description = "Must support k-NN (t3.medium.search is the smallest safe choice)"
  type        = string
  default     = "t3.medium.search"
}

variable "opensearch_volume_gb" {
  type    = number
  default = 20
}

variable "embedding_model_id" {
  type    = string
  default = "amazon.titan-embed-text-v2:0"
}

variable "embedding_dimensions" {
  type    = number
  default = 1024
}

variable "log_index_name" {
  type    = string
  default = "eks-logs"
}

variable "tags" {
  type    = map(string)
  default = { Project = "eks-log-anomaly-detection", ManagedBy = "terraform" }
}

variable "dashboards_allowed_cidrs" {
  description = "Public IPs (CIDR) allowed to open OpenSearch Dashboards in a browser, e.g. [\"203.0.113.7/32\"]"
  type        = list(string)
  default     = []
}
