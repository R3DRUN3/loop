# Plain resources instead of terraform-aws-modules/eks: that module always reads
# aws_iam_session_context, which calls iam:GetRole on the caller's own role, and some SSO
# permission sets explicitly deny that. Here EKS itself makes the creator cluster admin
# (bootstrap_cluster_creator_admin_permissions), so no IAM read of the caller is needed.

################################################################################
# Cluster
################################################################################

data "aws_iam_policy_document" "eks_trust" {
  statement {
    actions = ["sts:AssumeRole", "sts:TagSession"]
    principals {
      type        = "Service"
      identifiers = ["eks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "cluster" {
  name_prefix        = "${var.name}-cluster-"
  assume_role_policy = data.aws_iam_policy_document.eks_trust.json
}

resource "aws_iam_role_policy_attachment" "cluster" {
  role       = aws_iam_role.cluster.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"
}

resource "aws_eks_cluster" "this" {
  name     = var.name
  version  = var.kubernetes_version
  role_arn = aws_iam_role.cluster.arn

  # Private API endpoint only: reachable from inside the VPC (and so from the tailnet via the
  # subnet router), never from the internet. Its DNS name still resolves publicly, but to the
  # private ENI addresses.
  vpc_config {
    subnet_ids              = module.vpc.private_subnets
    endpoint_private_access = true
    endpoint_public_access  = false
  }

  access_config {
    authentication_mode                         = "API"
    bootstrap_cluster_creator_admin_permissions = true
  }

  # Stay on standard-support pricing; never roll into extended support silently.
  upgrade_policy {
    support_type = "STANDARD"
  }

  # vpc-cni / kube-proxy / coredns come in as managed add-ons below instead.
  bootstrap_self_managed_addons = false

  # Test cluster: no control-plane logs, no customer KMS key (EKS already envelope-encrypts
  # Secrets with an AWS-owned key), so destroy/recreate leaves nothing pending deletion.

  depends_on = [aws_iam_role_policy_attachment.cluster]
}

# EKS attaches its cluster security group to the control-plane ENIs and to managed nodes
# (the launch template below sets no SGs). Let the Tailscale router reach both: 443 for
# kubectl, and any TCP to pod IPs (VPC CNI: pod IPs are VPC IPs), e.g. graphd's :8080.
# The router SNATs tailnet traffic, so the source is its SG; nothing else gets in.
resource "aws_vpc_security_group_ingress_rule" "from_router" {
  security_group_id            = aws_eks_cluster.this.vpc_config[0].cluster_security_group_id
  referenced_security_group_id = aws_security_group.router.id
  ip_protocol                  = "tcp"
  from_port                    = 0
  to_port                      = 65535
  description                  = "API server and pods from the Tailscale subnet router"
}

################################################################################
# Nodes
################################################################################

data "aws_iam_policy_document" "ec2_node_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "node" {
  name_prefix        = "${var.name}-node-"
  assume_role_policy = data.aws_iam_policy_document.ec2_node_trust.json
}

resource "aws_iam_role_policy_attachment" "node" {
  for_each = toset([
    "arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy",
    "arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy",
    "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly", # EKS add-on images live in AWS-owned ECR
    # Nodes reach SSM through the NAT: a shell without SSH or a public IP.
    "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore",
  ])
  role       = aws_iam_role.node.name
  policy_arn = each.value
}

resource "aws_launch_template" "node" {
  name_prefix = "${var.name}-node-"

  block_device_mappings {
    device_name = "/dev/xvda"
    ebs {
      volume_size           = var.node_disk_gib
      volume_type           = "gp3"
      encrypted             = true
      delete_on_termination = true
    }
  }

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1 # pods use Pod Identity, not the node's IMDS creds
  }

  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "${var.name}-node" }
  }

  update_default_version = true
}

resource "aws_eks_node_group" "default" {
  cluster_name           = aws_eks_cluster.this.name
  node_group_name_prefix = "${var.name}-default-"
  node_role_arn          = aws_iam_role.node.arn
  subnet_ids             = module.vpc.private_subnets

  # AL2023 on a real xfs root: /var/lib/ate supports mknod, so the k3d tmpfs workaround is not
  # needed here. Avoid Bottlerocket: its SELinux policy is likely to fight gVisor.
  ami_type       = "AL2023_x86_64_STANDARD"
  instance_types = var.node_instance_types
  capacity_type  = var.node_capacity_type

  scaling_config {
    min_size     = var.node_count
    desired_size = var.node_count
    max_size     = var.node_count + 1
  }

  update_config {
    max_unavailable = 1
  }

  launch_template {
    id      = aws_launch_template.node.id
    version = aws_launch_template.node.latest_version
  }

  lifecycle {
    create_before_destroy = true
    ignore_changes        = [scaling_config[0].desired_size]
  }

  # Networking add-ons must exist before nodes join, or they never go Ready.
  depends_on = [
    aws_iam_role_policy_attachment.node,
    aws_eks_addon.pre_compute,
  ]
}

################################################################################
# Add-ons
################################################################################

resource "aws_eks_addon" "pre_compute" {
  for_each = {
    # Enforce NetworkPolicy (deploy/28-tool-egress.yaml relies on it).
    vpc-cni                = jsonencode({ enableNetworkPolicy = "true" })
    kube-proxy             = null
    eks-pod-identity-agent = null
  }

  cluster_name                = aws_eks_cluster.this.name
  addon_name                  = each.key
  configuration_values        = each.value
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "OVERWRITE"
}

resource "aws_eks_addon" "coredns" {
  cluster_name                = aws_eks_cluster.this.name
  addon_name                  = "coredns"
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "OVERWRITE"

  depends_on = [aws_eks_node_group.default] # needs nodes to schedule on
}

resource "aws_eks_addon" "ebs_csi" {
  cluster_name = aws_eks_cluster.this.name
  addon_name   = "aws-ebs-csi-driver"
  # graphd's PVC (DB=sqlite), the bundled Postgres and kagent's Postgres need a default SC.
  configuration_values        = jsonencode({ defaultStorageClass = { enabled = true } })
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "OVERWRITE"

  pod_identity_association {
    role_arn        = aws_iam_role.ebs_csi.arn
    service_account = "ebs-csi-controller-sa"
  }

  depends_on = [
    aws_eks_node_group.default,
    aws_eks_addon.pre_compute, # pod identity agent
    aws_iam_role_policy_attachment.ebs_csi,
  ]
}

# EBS CSI controller identity (EKS Pod Identity, no OIDC provider needed).
data "aws_iam_policy_document" "pod_identity_trust" {
  statement {
    actions = ["sts:AssumeRole", "sts:TagSession"]
    principals {
      type        = "Service"
      identifiers = ["pods.eks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "ebs_csi" {
  name_prefix        = "${var.name}-ebs-csi-"
  assume_role_policy = data.aws_iam_policy_document.pod_identity_trust.json
}

resource "aws_iam_role_policy_attachment" "ebs_csi" {
  role       = aws_iam_role.ebs_csi.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonEBSCSIDriverPolicy"
}
