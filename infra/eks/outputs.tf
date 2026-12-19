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

output "router_instance_id" {
  description = "For debugging: aws ssm start-session --target <id>"
  value       = aws_instance.router.id
}
