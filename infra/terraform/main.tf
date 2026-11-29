data "aws_caller_identity" "current" {}

locals {
  name_prefix = "${var.project_name}-${var.env}"
  zip_hash    = fileexists(var.lambda_zip_path) ? filebase64sha256(var.lambda_zip_path) : null
}

# --- DynamoDB: atomic idempotency & job state machine (PAY_PER_REQUEST = $0 idle) ---
resource "aws_dynamodb_table" "jobs" {
  name         = "${local.name_prefix}-jobs"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"

  attribute {
    name = "pk"
    type = "S"
  }

  attribute {
    name = "job_id"
    type = "S"
  }

  global_secondary_index {
    name            = "job_id-index"
    hash_key        = "job_id"
    projection_type = "ALL"
  }

  ttl {
    attribute_name = "ttl"
    enabled        = true
  }

  point_in_time_recovery {
    enabled = true
  }
}

# --- SQS Queue + Dead-Letter Queue (DLQ) ---
resource "aws_sqs_queue" "jobs_dlq" {
  name                      = "${local.name_prefix}-jobs-dlq"
  message_retention_seconds = 1209600
}

resource "aws_sqs_queue" "jobs" {
  name                       = "${local.name_prefix}-jobs"
  visibility_timeout_seconds = 60
  message_retention_seconds  = 345600

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.jobs_dlq.arn
    maxReceiveCount     = 3
  })
}

# --- S3 Bucket: execution traces & archived results ---
resource "aws_s3_bucket" "traces" {
  bucket = "${local.name_prefix}-traces-${data.aws_caller_identity.current.account_id}"
}

resource "aws_s3_bucket_public_access_block" "traces" {
  bucket = aws_s3_bucket.traces.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "traces" {
  bucket = aws_s3_bucket.traces.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "traces" {
  bucket = aws_s3_bucket.traces.id

  rule {
    id     = "expire-traces-30d"
    status = "Enabled"

    filter {
      prefix = "traces/"
    }

    expiration {
      days = 30
    }
  }
}

# --- Lambda Functions (Python 3.12 on arm64 Graviton2) ---
resource "aws_lambda_function" "api" {
  function_name    = "${local.name_prefix}-api"
  role             = aws_iam_role.api_lambda.arn
  handler          = "gateway.api.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  memory_size      = 256
  timeout          = 30
  filename         = var.lambda_zip_path
  source_code_hash = local.zip_hash

  environment {
    variables = {
      TABLE_NAME           = aws_dynamodb_table.jobs.name
      QUEUE_URL            = aws_sqs_queue.jobs.url
      BUCKET_NAME          = aws_s3_bucket.traces.bucket
      ENV                  = var.env
      CB_FAILURE_THRESHOLD = "3"
      CB_RECOVERY_SECONDS  = "30"
    }
  }

  depends_on = [aws_cloudwatch_log_group.api]
}

resource "aws_lambda_function" "worker" {
  function_name    = "${local.name_prefix}-worker"
  role             = aws_iam_role.worker_lambda.arn
  handler          = "gateway.worker.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  memory_size      = 256
  timeout          = 45
  filename         = var.lambda_zip_path
  source_code_hash = local.zip_hash

  environment {
    variables = {
      TABLE_NAME           = aws_dynamodb_table.jobs.name
      BUCKET_NAME          = aws_s3_bucket.traces.bucket
      ENV                  = var.env
      CB_FAILURE_THRESHOLD = "3"
      CB_RECOVERY_SECONDS  = "30"
    }
  }

  depends_on = [aws_cloudwatch_log_group.worker]
}

resource "aws_lambda_event_source_mapping" "sqs_worker" {
  event_source_arn        = aws_sqs_queue.jobs.arn
  function_name           = aws_lambda_function.worker.arn
  batch_size              = 5
  function_response_types = ["ReportBatchItemFailures"]
}

# --- API Gateway HTTP API v2 ---
resource "aws_apigatewayv2_api" "http" {
  name          = "${local.name_prefix}-http-api"
  protocol_type = "HTTP"
}

resource "aws_apigatewayv2_integration" "api" {
  api_id                 = aws_apigatewayv2_api.http.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.api.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "default" {
  api_id    = aws_apigatewayv2_api.http.id
  route_key = "$default"
  target    = "integrations/${aws_apigatewayv2_integration.api.id}"
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.http.id
  name        = "$default"
  auto_deploy = true

  default_route_settings {
    throttling_burst_limit = 50
    throttling_rate_limit  = 20
  }
}

resource "aws_lambda_permission" "apigw" {
  statement_id  = "AllowAPIGatewayInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.api.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.http.execution_arn}/*/*"
}
