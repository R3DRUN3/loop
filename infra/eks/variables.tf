variable "region" {
  description = "AWS region."
  type        = string
  default     = "eu-north-1"
}

variable "name" {
  description = "Cluster name; also prefixes the VPC, router and ECR repos."
  type        = string
  default     = "loop"
}

variable "kubernetes_version" {
  description = "EKS Kubernetes version. kagent 1.0 needs >= 1.37 (PodCertificateRequest / ClusterTrustBundle GA)."
  type        = string
  default     = "1.37"
}

variable "vpc_cidr" {
  description = "VPC CIDR. Pick one that does not clash with your LAN or other tailnet routes."
  type        = string
  default     = "10.60.0.0/16"
}

variable "node_instance_types" {
  description = "Node instance types. kagent + the gVisor substrate + loop want ~16 GiB per node."
  type        = list(string)
  default     = ["t3.xlarge"]
}

variable "node_capacity_type" {
  description = "ON_DEMAND or SPOT. SPOT is ~60-70% cheaper; fine for a throwaway test cluster."
  type        = string
  default     = "ON_DEMAND"
}

variable "node_count" {
  description = "Number of worker nodes (min = desired; max = +1 for rolling updates)."
  type        = number
  default     = 2
}

variable "node_disk_gib" {
  description = "Root EBS size per node. The substrate caches images and golden snapshots under /var/lib/ate."
  type        = number
  default     = 60
}

variable "create_ecr" {
  description = "Create private ECR repos for loopkit/scand/reconsd (IMAGE_REGISTRY for 30-deploy.sh cloud)."
  type        = bool
  default     = true
}

variable "tailscale_auth_key" {
  description = <<-EOT
    Tailscale auth key for the subnet router. Use a pre-approved, tagged key (tag:loop-eks).
    Ephemeral + write-only: it never lands in the Terraform state or plan. Pass it from the
    shell: export TF_VAR_tailscale_auth_key=tskey-auth-...
  EOT
  type        = string
  sensitive   = true
  ephemeral   = true
}

variable "tailscale_auth_key_version" {
  description = "Bump this to push a new tailscale_auth_key to SSM (write-only values are not diffed)."
  type        = number
  default     = 1
}

variable "router_instance_type" {
  description = "Tailscale subnet router size. t4g.nano (512M) OOMs installing tailscale; t4g.small (2G) is safe."
  type        = string
  default     = "t4g.small"
}

variable "tailscale_hostname" {
  description = "Tailnet hostname of the subnet router."
  type        = string
  default     = "loop-eks-router"
}
