output "cluster_name" {
  value = aws_eks_cluster.this.name
}

output "cluster_endpoint" {
  description = "Private API endpoint (reachable only via the Tailscale subnet route)."
  value       = aws_eks_cluster.this.endpoint
}

output "vpc_cidr" {
  description = "Approve this route for the subnet router in the Tailscale admin console."
  value       = var.vpc_cidr
}

output "kubeconfig_command" {
  value = "aws eks update-kubeconfig --region ${var.region} --name ${aws_eks_cluster.this.name}"
}

output "image_registry" {
  description = "IMAGE_REGISTRY for scripts/30-deploy.sh cloud."
  value       = var.create_ecr ? split("/", aws_ecr_repository.this["loopkit"].repository_url)[0] : null
}

output "ecr_login_command" {
  value = var.create_ecr ? "aws ecr get-login-password --region ${var.region} | docker login --username AWS --password-stdin ${split("/", aws_ecr_repository.this["loopkit"].repository_url)[0]}" : null
}

output "router_instance_id" {
  description = "For debugging: aws ssm start-session --target <id>"
  value       = aws_instance.router.id
}
