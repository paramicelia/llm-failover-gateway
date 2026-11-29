variable "aws_region" {
  description = "AWS region for deployment."
  type        = string
  default     = "eu-west-1"
}

variable "project_name" {
  description = "Project prefix for AWS resource names."
  type        = string
  default     = "llm-failover-gateway"
}

variable "env" {
  description = "Deployment environment (dev, prod)."
  type        = string
  default     = "dev"
}

variable "lambda_zip_path" {
  description = "Path to the packaged Lambda deployment zip."
  type        = string
  default     = "../../dist/lambda.zip"
}

variable "alert_email" {
  description = "Optional email address for AWS Budget alerts."
  type        = string
  default     = ""
}

variable "budget_limit_usd" {
  description = "Monthly AWS Budget cap in USD."
  type        = number
  default     = 5
}
