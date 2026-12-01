data "aws_availability_zones" "available" {
  state = "available"
}

data "aws_caller_identity" "current" {}

locals {
  name = var.name
  azs  = slice(data.aws_availability_zones.available.names, 0, 2)
  cidr = "10.0.0.0/16"
}

module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "~> 5.0"

  name = local.name
  cidr = local.cidr
  azs  = local.azs

  private_subnets = [for k, _ in local.azs : cidrsubnet(local.cidr, 4, k)]
  public_subnets  = [for k, _ in local.azs : cidrsubnet(local.cidr, 8, k + 200)]

  enable_nat_gateway   = true
  single_nat_gateway   = true # cost saving for a lab
  enable_dns_hostnames = true

  public_subnet_tags  = { "kubernetes.io/role/elb" = 1 }
  private_subnet_tags = { "kubernetes.io/role/internal-elb" = 1 }
}

module "eks" {
  source  = "terraform-aws-modules/eks/aws"
  version = "~> 20.37"

  cluster_name    = local.name
  cluster_version = var.cluster_version

  vpc_id     = module.vpc.vpc_id
  subnet_ids = module.vpc.private_subnets

  cluster_endpoint_public_access           = true
  enable_cluster_creator_admin_permissions = true

  # Control-plane logs go to CloudWatch (/aws/eks/<name>/cluster)
  cluster_enabled_log_types = ["api", "audit", "authenticator", "controllerManager", "scheduler"]

  cluster_addons = {
    coredns    = {}
    kube-proxy = {}
    vpc-cni = {
      before_compute = true
      # Enables NetworkPolicy enforcement -> used to deliberately break frontend -> backend
      configuration_values = jsonencode({ enableNetworkPolicy = "true" })
    }
    metrics-server = {} # powers node/pod CPU+memory metrics for the collector
  }

  # AWS metrics-server add-on listens on 10251; the API server must reach it for metrics.k8s.io
  node_security_group_additional_rules = {
    metrics_server_10251 = {
      description                   = "Cluster API to metrics-server"
      protocol                      = "tcp"
      from_port                     = 10251
      to_port                       = 10251
      type                          = "ingress"
      source_cluster_security_group = true
    }
  }

  eks_managed_node_groups = {
    default = {
      ami_type       = "AL2023_x86_64_STANDARD"
      instance_types = [var.node_instance_type]
      min_size       = 2
      max_size       = 4
      desired_size   = var.node_desired_size
    }
  }
}
