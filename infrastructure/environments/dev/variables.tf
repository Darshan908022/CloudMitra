variable "aws_region" {
  description = "AWS region for CloudMitra dev environment"
  type        = string
  default     = "ap-south-1"
}

variable "project_name" {
  description = "Project prefix for resource naming"
  type        = string
  default     = "cloudmitra"
}

variable "environment" {
  description = "Deployment environment"
  type        = string
  default     = "dev"
}