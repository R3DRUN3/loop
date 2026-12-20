# loop on EKS: air-gapped test stack

A small, **fully working** Terraform stack that stands up an Amazon EKS cluster to test
`scripts/30-deploy.sh cloud` on, and tears it down again.  
Verified end to end:  
the cluster comes
up, kagent's gVisor Agent Substrate runs on the EKS nodes, loop deploys, and a task runs to
completion: all reached over Tailscale with **nothing exposed to the internet**.


## What "air-gapped" means here

The cluster **reaches the internet, but the internet cannot reach it**:

- Nodes run in **private subnets only**, no public IPs. Outbound goes through a single **NAT
  gateway**.
- The **EKS API endpoint is private-only** (`endpoint_public_access = false`).
- **No public load balancers, no security-group ingress from `0.0.0.0/0`.**
- Access comes in over **Tailscale**: a tiny subnet router advertises the VPC CIDR to your
  tailnet. Like all Tailscale nodes it only *dials out*, so there is no inbound path from the
  internet; tailnet peers reach the cluster over the encrypted overlay, gated by your tailnet
  ACLs. See the verification section to prove both halves.

## What gets created

| Area | Detail |
|---|---|
| Network | VPC `10.60.0.0/16`, 2 private + 2 public subnets across 2 AZs, 1 NAT gateway, locked-down default SG/NACL |
| Cluster | EKS **1.37** (kagent 1.0 needs ≥ 1.37), private endpoint, API auth mode, creator = admin |
| Nodes | 1 managed node group, **2 × t3.xlarge** AL2023, 60 GiB gp3, SSM-enabled (no SSH) |
| Add-ons | VPC CNI (NetworkPolicy on), kube-proxy, CoreDNS, EKS Pod Identity, EBS CSI (default gp3 SC) |
| Access | **t4g.small** Tailscale subnet router (egress-only SG), VPC route advertised to the tailnet |
| Images | none hosted here: nodes pull loop's release images from `ghcr.io/r3drun3` through the NAT gateway |

**Pinned:** AWS provider `~> 6.75`, `terraform-aws-modules/vpc` `~> 6.9`. The EKS cluster is built
from **plain resources, not** `terraform-aws-modules/eks`: that module always calls `iam:GetRole`
on the caller, which some restricted SSO permission sets explicitly deny.

## Prerequisites

- `terraform` ≥ 1.11, `aws` CLI v2, `kubectl`, `docker`, and the `kagent` CLI.
- An AWS identity that **can create IAM roles** (`iam:CreateRole`, `iam:PassRole`, …). A locked-down
  SSO permission set that denies IAM writes (e.g. an `AdminAccess-Limited` set with an explicit IAM
  deny) **will not work** —> the apply fails creating the cluster/node roles. Use an account/role
  with IAM rights.
- A Tailscale account (tailnet) you administer.
- An Azure AI Foundry (DeepSeek) model, or another provider selected via `MODEL_PROVIDER` (see `deploy/providers/`).

---

## Step 1: Tailscale prep (once, in the admin console)

In the [tailnet policy file](https://login.tailscale.com/admin/acls/file), own the tag,
auto-approve the VPC route, and let your own devices reach the VPC. Merge into existing sections
if they already exist:

```jsonc
"tagOwners": {
  "tag:loop-eks": ["autogroup:admin"],
},
"autoApprovers": {
  "routes": {
    "10.60.0.0/16": ["tag:loop-eks"],
  },
},
// ACLs: if you do not have a default allow-all, grant your devices the route.
// grants form:
"grants": [
  { "src": ["autogroup:member"], "dst": ["10.60.0.0/16"], "ip": ["*"] },
],
```

Then generate an **auth key**
([keys page](https://login.tailscale.com/admin/settings/keys)):
**Reusable: off · Ephemeral: off · Pre-approved: on · Tags: `tag:loop-eks`**.

The tag on the key must match the `autoApprovers` tag, so the route is approved automatically with
no console click.

## Step 2: Configure and apply Terraform

```bash
cd infra/eks

aws sts get-caller-identity   # must print the account you want to deploy to

# defaults (eu-north-1, 10.60.0.0/16, 2× t3.xlarge, t4g.small router) are fine as-is;
# copy the example only if you want to override something:
cp terraform.tfvars.example terraform.tfvars   # optional

# the auth key is an ephemeral + write-only variable: it never lands in state or the plan.
# paste it into the shell (leading space keeps it out of history):
 export TF_VAR_tailscale_auth_key='tskey-auth-...'

terraform init
terraform plan -out=tfplan
terraform apply tfplan        # ~15–20 min (the EKS control plane is the slow part)
```

Terraform talks only to AWS APIs, so this works before Tailscale is up, and the first apply
succeeds even though the cluster is private. The auth key is required on every `plan`/`apply`/
`destroy`; keep it exported.

When it finishes, note the outputs (`cluster_endpoint`, `kubeconfig_command`).

## Step 3: Join the tailnet and reach the API

The subnet router appears in your [tailnet](https://login.tailscale.com/admin/machines) within a
minute or two, tagged `tag:loop-eks`, with `10.60.0.0/16` approved.

On a **Linux** client, accept the advertised route (macOS/Windows accept routes by default):

```bash
sudo tailscale set --accept-routes
```

Then point kubectl at the private endpoint, it routes through the tailnet:

```bash
aws eks update-kubeconfig --region eu-north-1 --name loop
kubectl get nodes -o wide        # 2 nodes, Ready, 10.60.x.x internal IPs, no external IP
```

`update-kubeconfig` also makes this cluster the current `kubectl` context, which is what the scripts in
the next step deploy to.

If kubectl hangs, the route is not being accepted: check `tailscale status` shows the router
offering `10.60.0.0/16`, and re-run the `--accept-routes` line.

## Step 4: Deploy loop

```bash
cd ../..                          # repo root
kubectl config current-context    # must be the EKS cluster (arn:aws:eks:...:cluster/loop), not k3d

# in .env:
#   FOUNDRY_*        endpoint / deployment / model / api version / api key: same as local
#   IMAGE_REGISTRY   leave unset (setting it builds and pushes your own images instead)
# FLAVOR can stay k3d: the `cloud` argument below overrides it.

scripts/10-kagent.sh              # install kagent (minimal profile) on the cluster
scripts/20-model.sh               # apply the ModelConfig + API-key secret
scripts/30-deploy.sh cloud        # deploy the latest release's images from ghcr.io (or: cloud v0.6.2)

kubectl -n kagent get agents      # loop-planner / loop-worker / loop-verifier should be READY=True
kubectl -n kagent get deploy -o wide   # loop's images should be ghcr.io/r3drun3/...:<release>
```

The images are public, so no registry login or pull secret is needed. Releases before v0.6.2 have none.

**Skip `scripts/00-cluster.sh`** —> it is k3d-only. The k3d tmpfs workaround for `/var/lib/ate` is
not needed here: AL2023 nodes have a real (xfs) root where `mknod` works, so the gVisor substrate
builds its golden actors directly.

## Step 5: Run a task and open the UI

Submit a task through loop's own API (loop is an **external-only** scanner —> use only targets you
are authorized to assess):

```bash
scripts/run-task.sh --scope "yourtarget.example.com *.yourtarget.example.com" \
  "assess https://yourtarget.example.com for exposed endpoints and misconfigurations"
```

It polls to completion, prints a severity-ordered findings table, and saves the full report to
`loop-report-task_*.md`. Follow findings live with `scripts/findings.sh <TID>`.

Open the kagent UI (browser on the same machine as kubectl):

```bash
kubectl -n kagent port-forward svc/kagent-ui 8081:8080
# then browse http://localhost:8081
```

Both the UI and the task API reach the cluster through `kubectl` → tailnet → private endpoint;
nothing is published to the internet. For stable tailnet hostnames instead of a laptop-local
port-forward, install the Tailscale Kubernetes operator and expose the `graphd` / `kagent-ui`
Services with `loadBalancerClass: tailscale` (optional; not needed for a test). For `graphd`, also allow the
operator's proxy pods in `deploy/28-ingress.yaml`.

## Verify it is really air-gapped

```bash
# 1. API endpoint is private-only
aws eks describe-cluster --name loop --region eu-north-1 \
  --query 'cluster.resourcesVpcConfig.{public:endpointPublicAccess,private:endpointPrivateAccess}'
#    -> public: false, private: true

# 2. Endpoint resolves only to private IPs (10.60.x.x) or nothing
dig +short "$(aws eks describe-cluster --name loop --region eu-north-1 --query 'cluster.endpoint' --output text | sed 's#https://##')"

# 3. Empirical: unreachable without the tailnet
sudo tailscale down
curl -k --max-time 10 "$(aws eks describe-cluster --name loop --region eu-north-1 --query 'cluster.endpoint' --output text)/" ; echo "exit=$?"   # times out (exit=28)
sudo tailscale up

# 4. No public IPs, no internet-facing LBs, no 0.0.0.0/0 ingress
VPC=$(aws eks describe-cluster --name loop --region eu-north-1 --query 'cluster.resourcesVpcConfig.vpcId' --output text)
aws ec2 describe-instances --region eu-north-1 --filters "Name=vpc-id,Values=$VPC" \
  --query 'Reservations[].Instances[].[InstanceId,PublicIpAddress]' --output table     # all None
aws ec2 describe-security-groups --region eu-north-1 --filters "Name=vpc-id,Values=$VPC" \
  --query 'SecurityGroups[].IpPermissions[].IpRanges[?CidrIp==`0.0.0.0/0`]' --output text   # empty

# 5. The other half: it CAN reach the internet (via NAT)
kubectl run egress-test --image=busybox --restart=Never --rm -it -- wget -qO- https://checkip.amazonaws.com
#    -> prints the NAT gateway's public IP
```

## Tear down

First delete the volumes Kubernetes created (graphd or Postgres, and kagent's own database). Terraform
doesn't know about them, so `destroy` alone would leave the EBS disks behind, still billed. **This
deletes all findings**: save the reports you need first.

```bash
kubectl config current-context                        # must be the EKS cluster, not k3d
for ns in kagent ate-system; do
  kubectl -n "$ns" delete deploy,statefulset --all    # pods must be gone before their volumes can go
  kubectl -n "$ns" delete pvc --all
done
kubectl get pv                                        # wait until this is empty

cd infra/eks
terraform destroy        # needs TF_VAR_tailscale_auth_key exported, like apply

# should print nothing; anything listed is a leftover disk to check and delete by hand
aws ec2 describe-volumes --region eu-north-1 --output text \
  --filters Name=status,Values=available Name=tag-key,Values=kubernetes.io/created-for/pvc/name \
  --query 'Volumes[].[VolumeId,Size,CreateTime]'
```

Then remove the `loop-eks-router` machine from the
[Tailscale admin console](https://login.tailscale.com/admin/machines).

## Cost (rough, on-demand)

EKS control plane $0.10/h + 2× t3.xlarge ~$0.35/h + NAT ~$0.05/h + router ~$0.017/h ≈ **$12/day**.
Set `node_capacity_type = "SPOT"` to cut the node cost. Destroy when done.


## Files

```
versions.tf              providers + version pins
variables.tf             all inputs (region, sizes, router type, tailscale vars)
vpc.tf                   VPC module: egress-only network
eks.tf                   cluster, node group, add-ons, IAM roles (plain resources)
tailscale.tf             subnet router: instance, egress-only SG, SSM-stored auth key, user_data
outputs.tf               endpoint, VPC CIDR, kubeconfig command, router instance id
terraform.tfvars.example copy to terraform.tfvars to override defaults
```
