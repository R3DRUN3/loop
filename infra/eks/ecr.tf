# Private repos for loop's own images. 30-deploy.sh cloud pushes $IMAGE_REGISTRY/{loopkit,scand,reconsd}.
# Nodes pull them with the node role's AmazonEC2ContainerRegistryReadOnly (attached by the module).
# Note: kagent's substrate harness image must stay in a public TLS registry (e.g. ghcr.io), not here.
resource "aws_ecr_repository" "this" {
  for_each = var.create_ecr ? toset(["loopkit", "scand", "reconsd"]) : toset([])

  name                 = each.key
  image_tag_mutability = "MUTABLE" # 30-deploy.sh re-pushes the same tag (IMAGE_TAG=dev)
  force_delete         = true      # test cluster: let destroy remove repos with images in them

  image_scanning_configuration {
    scan_on_push = true
  }
}
