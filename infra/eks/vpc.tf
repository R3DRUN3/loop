# Egress-only network: nodes live in private subnets with no public IPs and reach the internet
# through a NAT gateway. Public subnets hold only the NAT gateway. No load balancers, no public
# API endpoint, no inbound security group rule from the internet. Access comes in over Tailscale
# (see tailscale.tf), which is itself outbound-only.

data "aws_availability_zones" "available" {
  state = "available"
  filter {
    name   = "opt-in-status"
    values = ["opt-in-not-required"]
  }
}

locals {
  # EKS needs subnets in at least two AZs.
  azs = slice(data.aws_availability_zones.available.names, 0, 2)
}

module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "~> 6.9"

  name = var.name
  cidr = var.vpc_cidr
  azs  = local.azs

  private_subnets = [for i, _ in local.azs : cidrsubnet(var.vpc_cidr, 4, i)]      # /20s for pods (VPC CNI)
  public_subnets  = [for i, _ in local.azs : cidrsubnet(var.vpc_cidr, 8, 48 + i)] # /24s, NAT only

  enable_nat_gateway      = true
  single_nat_gateway      = true # one NAT for the whole VPC: cheapest; not AZ-redundant
  map_public_ip_on_launch = false

  enable_dns_hostnames = true
  enable_dns_support   = true

  # Lock down the default SG/NACL the module would otherwise leave permissive.
  manage_default_security_group  = true
  default_security_group_ingress = []
  default_security_group_egress  = []

  # Internal-only ELB tag, in case you ever add an internal NLB. No public ELB tag on purpose.
  private_subnet_tags = {
    "kubernetes.io/role/internal-elb" = 1
  }
}
