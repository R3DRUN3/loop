terraform {
  # 1.11+ for write-only arguments (value_wo) fed by an ephemeral variable.
  required_version = ">= 1.11"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.75"
    }
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      Project   = "loop"
      ManagedBy = "terraform"
      Stack     = var.name
    }
  }
}
