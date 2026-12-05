terraform {
  required_version = ">= 1.15.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = {
      Project     = "CloudMitra"
      Environment = var.environment
      ManagedBy   = "Terraform"
    }
  }
}

locals {
  prefix = "${var.project_name}-${var.environment}"
}

# 1. KMS Key for DynamoDB Encryption at Rest
resource "aws_kms_key" "cloudmitra" {
  description             = "KMS key for CloudMitra DynamoDB tables"
  deletion_window_in_days = 7
  enable_key_rotation     = true
}

resource "aws_kms_alias" "cloudmitra" {
  name          = "alias/${local.prefix}-key"
  target_key_id = aws_kms_key.cloudmitra.key_id
}

# 2. DynamoDB Table 1: Discovered Resources
resource "aws_dynamodb_table" "resources" {
  name         = "${local.prefix}-resources"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "resource_id"

  attribute {
    name = "resource_id"
    type = "S"
  }

  attribute {
    name = "resource_type"
    type = "S"
  }

  global_secondary_index {
    name            = "ResourceTypeIndex"
    hash_key        = "resource_type"
    projection_type = "ALL"
  }

  server_side_encryption {
    enabled     = true
    kms_key_arn = aws_kms_key.cloudmitra.arn
  }
}

# 3. DynamoDB Table 2: Optimization Recommendations
resource "aws_dynamodb_table" "recommendations" {
  name         = "${local.prefix}-recommendations"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "recommendation_id"

  attribute {
    name = "recommendation_id"
    type = "S"
  }

  attribute {
    name = "status"
    type = "S"
  }

  attribute {
    name = "created_at"
    type = "S"
  }

  # Fast dashboard queries by status (Pending / Approved / Rejected / Executed)
  global_secondary_index {
    name            = "StatusCreatedAtIndex"
    hash_key        = "status"
    range_key       = "created_at"
    projection_type = "ALL"
  }

  server_side_encryption {
    enabled     = true
    kms_key_arn = aws_kms_key.cloudmitra.arn
  }
}

# 4. DynamoDB Table 3: Remediation Audit Logs
resource "aws_dynamodb_table" "audit_logs" {
  name         = "${local.prefix}-audit-logs"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "action_id"

  attribute {
    name = "action_id"
    type = "S"
  }

  attribute {
    name = "resource_id"
    type = "S"
  }

  attribute {
    name = "timestamp"
    type = "S"
  }

  global_secondary_index {
    name            = "ResourceTimestampIndex"
    hash_key        = "resource_id"
    range_key       = "timestamp"
    projection_type = "ALL"
  }

  server_side_encryption {
    enabled     = true
    kms_key_arn = aws_kms_key.cloudmitra.arn
  }
}

# 5. Least-Privilege IAM Role for Discovery & Analyzer Lambdas (Read-Only EC2/CW + Write DynamoDB)
resource "aws_iam_role" "analyzer_lambda_role" {
  name = "${local.prefix}-analyzer-lambda-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "analyzer_basic_logs" {
  role       = aws_iam_role.analyzer_lambda_role.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "analyzer_permissions" {
  name = "${local.prefix}-analyzer-policy"
  role = aws_iam_role.analyzer_lambda_role.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "ec2:DescribeInstances",
          "ec2:DescribeVolumes",
          "ec2:DescribeTags",
          "cloudwatch:GetMetricStatistics",
          "cloudwatch:ListMetrics"
        ]
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = [
          "dynamodb:PutItem",
          "dynamodb:UpdateItem",
          "dynamodb:GetItem",
          "dynamodb:Query"
        ]
        Resource = [
          aws_dynamodb_table.resources.arn,
          "${aws_dynamodb_table.resources.arn}/index/*",
          aws_dynamodb_table.recommendations.arn,
          "${aws_dynamodb_table.recommendations.arn}/index/*"
        ]
      },
      {
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = aws_kms_key.cloudmitra.arn
      }
    ]
  })
}

# 6. Least-Privilege IAM Role for Remediation Action Lambda (Tag-Restricted EC2 Stop Only)
resource "aws_iam_role" "remediation_lambda_role" {
  name = "${local.prefix}-remediation-lambda-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "remediation_basic_logs" {
  role       = aws_iam_role.remediation_lambda_role.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "remediation_permissions" {
  name = "${local.prefix}-remediation-policy"
  role = aws_iam_role.remediation_lambda_role.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["ec2:DescribeInstances"]
        Resource = "*"
      },
      {
        Effect   = "Allow"
        Action   = ["ec2:StopInstances"]
        Resource = "arn:aws:ec2:${var.aws_region}:*:instance/*"
        Condition = {
          StringEquals = {
            "aws:ResourceTag/CloudMitraManaged" = "true"
          }
          StringNotEquals = {
            "aws:ResourceTag/CloudMitraProtected" = "true"
          }
        }
      },
      {
        Effect = "Allow"
        Action = [
          "dynamodb:GetItem",
          "dynamodb:UpdateItem",
          "dynamodb:PutItem"
        ]
        Resource = [
          aws_dynamodb_table.recommendations.arn,
          aws_dynamodb_table.audit_logs.arn
        ]
      },
      {
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = aws_kms_key.cloudmitra.arn
      }
    ]
  })
}