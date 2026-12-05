# Package Python Lambda functions automatically
data "archive_file" "analyzer_zip" {
  type        = "zip"
  source_file = "${path.module}/../../../backend/functions/analyzer/handler.py"
  output_path = "${path.module}/builds/analyzer.zip"
}

data "archive_file" "remediation_zip" {
  type        = "zip"
  source_file = "${path.module}/../../../backend/functions/remediation/handler.py"
  output_path = "${path.module}/builds/remediation.zip"
}

# 1. Analyzer Lambda Function
resource "aws_lambda_function" "analyzer" {
  function_name    = "${local.prefix}-analyzer"
  role             = aws_iam_role.analyzer_lambda_role.arn
  handler          = "handler.lambda_handler"
  runtime          = "python3.12"
  timeout          = 60
  filename         = data.archive_file.analyzer_zip.output_path
  source_code_hash = data.archive_file.analyzer_zip.output_base64sha256

  environment {
    variables = {
      RESOURCES_TABLE       = aws_dynamodb_table.resources.name
      RECOMMENDATIONS_TABLE = aws_dynamodb_table.recommendations.name
    }
  }
}

# 2. Remediation Action Lambda Function
resource "aws_lambda_function" "remediation" {
  function_name    = "${local.prefix}-remediation"
  role             = aws_iam_role.remediation_lambda_role.arn
  handler          = "handler.lambda_handler"
  runtime          = "python3.12"
  timeout          = 30
  filename         = data.archive_file.remediation_zip.output_path
  source_code_hash = data.archive_file.remediation_zip.output_base64sha256

  environment {
    variables = {
      RECOMMENDATIONS_TABLE = aws_dynamodb_table.recommendations.name
      AUDIT_LOGS_TABLE      = aws_dynamodb_table.audit_logs.name
    }
  }
}

# 3. Step Functions IAM Role & State Machine
resource "aws_iam_role" "sfn_role" {
  name = "${local.prefix}-sfn-remediation-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "states.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "sfn_invoke_lambda" {
  name = "${local.prefix}-sfn-invoke-policy"
  role = aws_iam_role.sfn_role.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["lambda:InvokeFunction"]
      Resource = aws_lambda_function.remediation.arn
    }]
  })
}

resource "aws_sfn_state_machine" "remediation_workflow" {
  name     = "${local.prefix}-remediation-workflow"
  role_arn = aws_iam_role.sfn_role.arn

  definition = jsonencode({
    Comment = "CloudMitra Controlled EC2 Stop Remediation Workflow"
    StartAt = "ExecuteRemediation"
    States = {
      ExecuteRemediation = {
        Type     = "Task"
        Resource = aws_lambda_function.remediation.arn
        Retry = [{
          ErrorEquals     = ["Lambda.ServiceException", "Lambda.AWSLambdaException", "Lambda.SdkClientException"]
          IntervalSeconds = 2
          MaxAttempts     = 2
          BackoffRate     = 2.0
        }]
        End = true
      }
    }
  })
}

# 4. EventBridge Rule to trigger Analyzer Lambda every 6 hours
resource "aws_cloudwatch_event_rule" "scheduled_scan" {
  name                = "${local.prefix}-scheduled-scan"
  description         = "Trigger CloudMitra analyzer periodically"
  schedule_expression = "rate(6 hours)"
}

resource "aws_cloudwatch_event_target" "analyzer_target" {
  rule      = aws_cloudwatch_event_rule.scheduled_scan.name
  target_id = "CloudMitraAnalyzerLambda"
  arn       = aws_lambda_function.analyzer.arn
}

resource "aws_lambda_permission" "allow_eventbridge" {
  statement_id  = "AllowExecutionFromEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.analyzer.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.scheduled_scan.arn
}

output "state_machine_arn" {
  value = aws_sfn_state_machine.remediation_workflow.arn
}