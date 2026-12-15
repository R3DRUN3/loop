# Tailscale subnet router: a tiny instance in a private subnet that advertises the VPC CIDR to
# your tailnet. It only makes outbound connections (to Tailscale's control plane and DERP relays
# through the NAT gateway), so nothing on the internet can reach it, and its SG has no ingress.
# Tailnet clients that accept the route reach the private EKS endpoint and pod IPs through it.

resource "aws_ssm_parameter" "tailscale_auth_key" {
  name             = "/${var.name}/tailscale/auth-key"
  type             = "SecureString"
  value_wo         = var.tailscale_auth_key
  value_wo_version = var.tailscale_auth_key_version
}

resource "aws_security_group" "router" {
  name_prefix = "${var.name}-ts-router-"
  description = "Tailscale subnet router: egress only"
  vpc_id      = module.vpc.vpc_id

  egress {
    description = "All outbound (Tailscale control/DERP via NAT, and forwarded tailnet traffic)"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  lifecycle {
    create_before_destroy = true
  }
}

data "aws_iam_policy_document" "ec2_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "router" {
  name_prefix        = "${var.name}-ts-router-"
  assume_role_policy = data.aws_iam_policy_document.ec2_trust.json
}

resource "aws_iam_role_policy_attachment" "router_ssm" {
  role       = aws_iam_role.router.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

data "aws_iam_policy_document" "router_read_key" {
  statement {
    actions   = ["ssm:GetParameter"]
    resources = [aws_ssm_parameter.tailscale_auth_key.arn]
  }
}

resource "aws_iam_role_policy" "router_read_key" {
  name   = "read-tailscale-auth-key"
  role   = aws_iam_role.router.id
  policy = data.aws_iam_policy_document.router_read_key.json
}

resource "aws_iam_instance_profile" "router" {
  name_prefix = "${var.name}-ts-router-"
  role        = aws_iam_role.router.name
}

data "aws_ssm_parameter" "al2023_arm64" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

resource "aws_instance" "router" {
  ami                         = data.aws_ssm_parameter.al2023_arm64.value
  instance_type               = var.router_instance_type
  subnet_id                   = module.vpc.private_subnets[0]
  vpc_security_group_ids      = [aws_security_group.router.id]
  iam_instance_profile        = aws_iam_instance_profile.router.name
  associate_public_ip_address = false

  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  root_block_device {
    volume_type = "gp3"
    volume_size = 8
    encrypted   = true
  }

  # The auth key is fetched from SSM at boot, not embedded here (user data is readable by anyone
  # with ec2:DescribeInstanceAttribute).
  user_data_replace_on_change = true
  user_data                   = <<-EOT
    #!/bin/bash
    set -euo pipefail
    # 1 GiB swap so dnf doesn't get OOM-killed on a small instance.
    if [ ! -f /swapfile ]; then
      dd if=/dev/zero of=/swapfile bs=1M count=1024
      chmod 600 /swapfile
      mkswap /swapfile
      swapon /swapfile
    fi
    cat >/etc/sysctl.d/99-tailscale.conf <<'SYS'
    net.ipv4.ip_forward = 1
    net.ipv6.conf.all.forwarding = 1
    SYS
    sysctl -p /etc/sysctl.d/99-tailscale.conf
    dnf config-manager --add-repo https://pkgs.tailscale.com/stable/amazon-linux/2023/tailscale.repo
    dnf install -y tailscale
    systemctl enable --now tailscaled
    KEY=$(aws ssm get-parameter --region ${var.region} --with-decryption \
      --name ${aws_ssm_parameter.tailscale_auth_key.name} --query Parameter.Value --output text)
    tailscale up --authkey="$KEY" --hostname=${var.tailscale_hostname} \
      --advertise-routes=${var.vpc_cidr} --advertise-tags=tag:loop-eks --ssh=false
  EOT

  tags = {
    Name = var.tailscale_hostname
  }

  # The router must be able to reach the internet (NAT) before it boots.
  depends_on = [module.vpc]
}
