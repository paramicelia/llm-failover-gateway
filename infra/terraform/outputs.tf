output "api_url" {
  description = "Live HTTP API Gateway base URL."
  value       = aws_apigatewayv2_api.http.api_endpoint
}

output "dynamodb_table" {
  description = "DynamoDB idempotency & state table name."
  value       = aws_dynamodb_table.jobs.name
}

output "sqs_queue_url" {
  description = "Primary SQS jobs queue URL."
  value       = aws_sqs_queue.jobs.url
}

output "sqs_dlq_url" {
  description = "Dead-letter SQS queue URL."
  value       = aws_sqs_queue.jobs_dlq.url
}

output "s3_bucket" {
  description = "S3 traces bucket name."
  value       = aws_s3_bucket.traces.bucket
}

output "dashboard_name" {
  description = "CloudWatch operations dashboard name."
  value       = aws_cloudwatch_dashboard.gateway.dashboard_name
}
