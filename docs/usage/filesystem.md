# Directory layout

Every region has the same directories. IAM, CloudFront and Route 53 are global
services and are under `/global/`.

| Path | Contents |
|---|---|
| `ec2/instances/<id>/`, `volumes/`, `security-groups/`, `vpcs/`, `subnets/`, `route-tables/`, `internet-gateways/`, `nat-gateways/`, `network-acls/`, `network-interfaces/`, `vpc-endpoints/`, `peering-connections/` | `metadata.json`, `rules.json` / `routes.json`, and links to related resources (subnet, VPC, interfaces, ACL, `attached-to` owner) |
| `s3/<bucket>/<key...>` | objects as files; hidden `.metadata.json`, `.policy.json` (the bucket policy; `"PolicyDocument": null` = none), `.versions/`, `.uploads/`, `.notifications/` (direct Lambda triggers); directory and table buckets too |
| `sqs/<queue>/` | `metadata.json`, `attributes.json`, `dead-letter-queue` link, `metrics/` |
| `sns/<topic>/` | `attributes.json`, `subscriptions/<protocol>-<endpoint>.json` |
| `cloudwatch/alarms/<name>/` | `metadata.json`, `state.json`, a `watches` link to the metric's resource, `actions/` links |
| `cloudwatch/metrics/<Namespace/Parts>/<Metric>/<Dim=Value>.json` | metric data, read with `cat` |
| `lambda/functions/<name>/` | `metadata.json`; links to its `role`, `log-group`, `security-groups/`, `subnets/` |
| `logs/log-groups/<name>/` | `metadata.json`; a pattern (`'logs/log-groups/app-*'`, `find -name 'app-*'`) asks CloudWatch Logs for the names, so it finds a group among tens of thousands |
| `kms/keys/<id>/` | every key, pending deletion too: `metadata.json` (state, manager, aliases), `policy.json`, `grants.json` |
| `batch/job-definitions/<name>:<rev>/` | every revision, INACTIVE too |
| `acm/` | certificates of every key type |
| `backup/` | plans, selections, vaults; `region-settings.json` (the region's opt-ins) |
| `rbin/` | Recycle Bin rules, and the images, snapshots and volumes it holds |
| `serverlessrepo/` | SAR applications with their sharing `policy.json` |
| `/global/iam/roles/<name>/` | `metadata.json` with `RoleLastUsed` (`{}` = never used), `managed-policies/` links |
| `/global/iam/instance-profiles/<name>/` | `metadata.json`, `roles/` links |
| `/global/route53/hosted-zones/<zone-id>/` | `metadata.json`; `ls -l` shows each zone's domain name. Also `health-checks/`, `query-logging-configs/` |
| `wafv2/web-acls/`, `wafv2/rule-groups/` | `metadata.json`; named `<name>|<id>|<scope>`. The CloudFront-scope ones are in `/us-east-1/wafv2/`, next to that region's own |
| `logs/account-policies/` | the account's log policies of every policy type, in one directory |
| `dynamodb/tables/<name>/`, `ecs/clusters/<name>/`, … | resource properties in `metadata.json` |

## Hidden S3 directories

`aws s3 ls` prints nothing for this bucket, but it is still storing a 48.3 GB old
version and an unfinished upload. `tree -a` shows both, under `.versions/` and
`.uploads/`.

![In CloudFS, tree -a on an S3 bucket shows an old 48.3 GB version of ledger.csv under .versions/ and an unfinished upload of export.bin under .uploads/.](../assets/demo-bucket-light.png#only-light){ .cfs-shot width=1648 height=768 loading=lazy }
![In CloudFS, tree -a on an S3 bucket shows an old 48.3 GB version of ledger.csv under .versions/ and an unfinished upload of export.bin under .uploads/.](../assets/demo-bucket-dark.png#only-dark){ .cfs-shot width=1648 height=768 loading=lazy }

## `used-by/`

`used-by/` lists the resources that use a resource. CloudFS looks them up only
when you list the directory; recursive commands skip it. The listing ends with a
note that says what was searched:

- security group: network interfaces carrying it (named by owner), and groups whose rules refer to it
- subnet: the network interfaces in it (named by owner)
- IAM role: instance profiles holding it, Lambda functions running as it
- IAM instance profile: its instances

## Escaped names

Names that are not valid path segments are escaped: `%2F` for `/`, `%` for an
empty segment. Control characters, and characters that reorder text, are escaped too:
`%1B` for the escape character. In other text output, such as Name tags, they are
written as in JSON (`\u001b`), so a name cannot change your terminal.
