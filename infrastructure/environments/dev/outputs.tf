output "resources_table_name" {
  value = aws_dynamodb_table.resources.name
}

output "recommendations_table_name" {
  value = aws_dynamodb_table.recommendations.name
}

output "audit_logs_table_name" {
  value = aws_dynamodb_table.audit_logs.name
}

output "analyzer_lambda_role_arn" {
  value = aws_iam_role.analyzer_lambda_role.arn
}

output "remediation_lambda_role_arn" {
  value = aws_iam_role.remediation_lambda_role.arn
}