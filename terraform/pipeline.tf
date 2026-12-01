# Pipeline: Fluent Bit -> Kinesis Firehose -> Lambda (embed via Bedrock) -> OpenSearch (+ S3 backup of failures)

resource "aws_s3_bucket" "firehose_backup" {
  bucket        = "${local.name}-firehose-backup-${data.aws_caller_identity.current.account_id}"
  force_destroy = true
}

# ---------------- Lambda (transform + embed) ----------------

data "archive_file" "embed" {
  type        = "zip"
  source_dir  = "${path.module}/../lambda/embed_transform"
  output_path = "${path.module}/.build/embed_transform.zip"
}

resource "aws_iam_role" "embed_lambda" {
  name = "${local.name}-embed-lambda"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy" "embed_lambda" {
  role = aws_iam_role.embed_lambda.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "arn:aws:logs:*:*:*"
      },
      {
        Effect   = "Allow"
        Action   = ["bedrock:InvokeModel"]
        Resource = "arn:aws:bedrock:${var.region}::foundation-model/${var.embedding_model_id}"
      },
      {
        # Lambda creates the k-NN index/mapping on first run
        Effect   = "Allow"
        Action   = ["es:ESHttpGet", "es:ESHttpHead", "es:ESHttpPut"]
        Resource = "${aws_opensearch_domain.logs.arn}/*"
      }
    ]
  })
}

resource "aws_lambda_function" "embed" {
  function_name    = "${local.name}-embed-transform"
  role             = aws_iam_role.embed_lambda.arn
  runtime          = "python3.12"
  handler          = "handler.lambda_handler"
  filename         = data.archive_file.embed.output_path
  source_code_hash = data.archive_file.embed.output_base64sha256
  timeout          = 300
  memory_size      = 512

  environment {
    variables = {
      OPENSEARCH_ENDPOINT  = aws_opensearch_domain.logs.endpoint
      INDEX_NAME           = var.log_index_name
      EMBEDDING_MODEL_ID   = var.embedding_model_id
      EMBEDDING_DIMENSIONS = tostring(var.embedding_dimensions)
      BEDROCK_REGION       = var.region
    }
  }
}

# ---------------- Firehose ----------------

resource "aws_iam_role" "firehose" {
  name = "${local.name}-firehose"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "firehose.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy" "firehose" {
  role = aws_iam_role.firehose.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = ["s3:AbortMultipartUpload", "s3:GetBucketLocation", "s3:GetObject", "s3:ListBucket",
        "s3:ListBucketMultipartUploads", "s3:PutObject"]
        Resource = [aws_s3_bucket.firehose_backup.arn, "${aws_s3_bucket.firehose_backup.arn}/*"]
      },
      {
        Effect   = "Allow"
        Action   = ["es:DescribeDomain", "es:DescribeDomains", "es:DescribeDomainConfig", "es:ESHttpGet", "es:ESHttpHead", "es:ESHttpPost", "es:ESHttpPut"]
        Resource = [aws_opensearch_domain.logs.arn, "${aws_opensearch_domain.logs.arn}/*"]
      },
      {
        Effect   = "Allow"
        Action   = ["logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.firehose.arn}:*"
      },
      {
        Effect   = "Allow"
        Action   = ["lambda:InvokeFunction", "lambda:GetFunctionConfiguration"]
        Resource = "${aws_lambda_function.embed.arn}:*"
      }
    ]
  })
}

resource "aws_cloudwatch_log_group" "firehose" {
  name              = "/aws/kinesisfirehose/${local.name}-logs"
  retention_in_days = 7
}

resource "aws_kinesis_firehose_delivery_stream" "logs" {
  name        = "${local.name}-logs"
  destination = "opensearch"

  opensearch_configuration {
    domain_arn            = aws_opensearch_domain.logs.arn
    role_arn              = aws_iam_role.firehose.arn
    index_name            = var.log_index_name
    index_rotation_period = "NoRotation"
    buffering_interval    = 60
    buffering_size        = 5
    retry_duration        = 300
    s3_backup_mode        = "FailedDocumentsOnly"

    cloudwatch_logging_options {
      enabled         = true
      log_group_name  = aws_cloudwatch_log_group.firehose.name
      log_stream_name = "OpenSearchDelivery"
    }

    s3_configuration {
      role_arn           = aws_iam_role.firehose.arn
      bucket_arn         = aws_s3_bucket.firehose_backup.arn
      buffering_interval = 300
      buffering_size     = 5
    }

    processing_configuration {
      enabled = true
      processors {
        type = "Lambda"
        parameters {
          parameter_name  = "LambdaArn"
          parameter_value = "${aws_lambda_function.embed.arn}:$LATEST"
        }
        parameters {
          parameter_name  = "BufferSizeInMBs"
          parameter_value = "1"
        }
        parameters {
          parameter_name  = "BufferIntervalInSeconds"
          parameter_value = "60"
        }
      }
    }
  }

  depends_on = [aws_iam_role_policy.firehose]
}

# ---------------- Fluent Bit (IRSA + Helm) ----------------

resource "aws_iam_policy" "fluent_bit" {
  name = "${local.name}-fluent-bit-firehose"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["firehose:PutRecord", "firehose:PutRecordBatch"]
      Resource = aws_kinesis_firehose_delivery_stream.logs.arn
    }]
  })
}

module "fluent_bit_irsa" {
  source  = "terraform-aws-modules/iam/aws//modules/iam-role-for-service-accounts-eks"
  version = "~> 5.0"

  role_name        = "${local.name}-fluent-bit"
  role_policy_arns = { firehose = aws_iam_policy.fluent_bit.arn }

  oidc_providers = {
    main = {
      provider_arn               = module.eks.oidc_provider_arn
      namespace_service_accounts = ["logging:fluent-bit"]
    }
  }
}

resource "helm_release" "fluent_bit" {
  name             = "fluent-bit"
  namespace        = "logging"
  create_namespace = true
  repository       = "https://fluent.github.io/helm-charts"
  chart            = "fluent-bit"
  version          = "0.48.9"

  values = [yamlencode({
    serviceAccount = {
      create      = true
      name        = "fluent-bit"
      annotations = { "eks.amazonaws.com/role-arn" = module.fluent_bit_irsa.iam_role_arn }
    }
    tolerations = [{ operator = "Exists" }] # run on every node
    resources = {
      requests = { cpu = "50m", memory = "64Mi" }
      limits   = { memory = "200Mi" }
    }
    config = {
      inputs  = <<-EOT
        [INPUT]
            Name              tail
            Tag               kube.*
            Path              /var/log/containers/*.log
            Exclude_Path      /var/log/containers/*_logging_fluent-bit-*.log
            multiline.parser  docker, cri
            DB                /var/log/flb_kube.db
            Mem_Buf_Limit     20MB
            Skip_Long_Lines   On
            Refresh_Interval  10
      EOT
      filters = <<-EOT
        [FILTER]
            Name                kubernetes
            Match               kube.*
            Kube_URL            https://kubernetes.default.svc:443
            Kube_Tag_Prefix     kube.var.log.containers.
            Merge_Log           On
            Keep_Log            Off
            K8S-Logging.Parser  Off
            K8S-Logging.Exclude Off
            Labels              On
            Annotations         Off
      EOT
      outputs = <<-EOT
        [OUTPUT]
            Name                kinesis_firehose
            Match               kube.*
            region              ${var.region}
            delivery_stream     ${aws_kinesis_firehose_delivery_stream.logs.name}
            time_key            time
            time_key_format     %Y-%m-%dT%H:%M:%S.%3NZ
            Retry_Limit         5
      EOT
    }
  })]

  depends_on = [module.eks]
}
