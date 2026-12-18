---
title: Home
hide:
  - navigation
  - toc
---

<div class="cfs-hero" markdown>

<img class="cfs-logo" src="assets/logo.svg" alt="" width="92" height="77">

# Cloud as Filesystem

Browse an AWS account with `ls`, `cd`, `cat` and `grep`: one set of commands for
every service.
{ .cfs-lead }

[:material-rocket-launch-outline: Get started](getting-started/quickstart.md){ .md-button .md-button--primary }
[:simple-arxiv: Paper](https://arxiv.org/abs/2612.23711){ .md-button }
[:fontawesome-brands-github: GitHub](https://github.com/zyang37/cloudfs-aws){ .md-button }

<picture class="cfs-demo cfs-demo--light">
  <source srcset="assets/demo-browse-light.png" media="(prefers-reduced-motion: reduce)">
  <img src="assets/demo-browse-light.gif" loading="lazy" width="1648" height="768" alt="Browsing through your cloud infrastructure. Listing EC2 instances, SQS queues, S3 buckets and Lambda functions takes a different AWS CLI command for each: ec2 describe-instances, sqs list-queues, s3 ls and lambda list-functions. CloudFS lists the services in a region with ls, then uses ls, ll and cd for all of them.">
</picture>
<picture class="cfs-demo cfs-demo--dark">
  <source srcset="assets/demo-browse-dark.png" media="(prefers-reduced-motion: reduce)">
  <img src="assets/demo-browse-dark.gif" loading="lazy" width="1648" height="768" alt="Browsing through your cloud infrastructure. Listing EC2 instances, SQS queues, S3 buckets and Lambda functions takes a different AWS CLI command for each: ec2 describe-instances, sqs list-queues, s3 ls and lambda list-functions. CloudFS lists the services in a region with ls, then uses ls, ll and cd for all of them.">
</picture>

</div>

## Start here

CloudFS turns an AWS account into a directory tree. `ls` lists resources, and
`cat` prints a resource's configuration, an S3 object's metadata, or a
CloudWatch metric.

Where to start depends on what you want to do:

- Browse an AWS account: [Quick start](getting-started/quickstart.md)
- Try CloudFS without an AWS account: [AWS Emulator](getting-started/aws-emulator.md)
- Use CloudFS from a script or an agent: [Scripting](usage/scripting.md) and [Socket sessions](usage/socket-sessions.md)
- Create, update or delete resources: [Write mode](write-mode/index.md)
- Contribute to CloudFS: [Developer guide](developer-guide/index.md)

## Your account as a directory tree

Regions, services and resources are directories. Configuration is a JSON file, and
a relationship between two resources is a link. This is part of a sample account:

<pre class="cfs-tree" tabindex="0">
<b>/</b>
<s>├── </s><b>global/</b>                                                      <i># services without a region</i>
<s>│   └── </s><b>iam/roles/</b>
<s>│       └── </s><b>process-orders-role/</b>
<s>└── </s><b>us-east-1/</b>                                                   <i># region</i>
<s>    ├── </s><b>ec2/</b>                                                     <i># service</i>
<s>    │   └── </s><b>instances/</b>                                           <i># resource type</i>
<s>    │       └── </s><b>i-0a1b2c3d/</b>                                      <i># resource</i>
<s>    │           ├── </s>metadata.json                                <i># its configuration</i>
<s>    │           └── </s><b class="cfs-link">vpc</b> -&gt; /us-east-1/ec2/vpcs/vpc-0a1b2c3d      <i># link to a related resource</i>
<s>    ├── </s><b>s3/</b>
<s>    │   └── </s><b>example-documents/</b>                                   <i># bucket</i>
<s>    │       └── </s>readme.txt                                       <i># object (metadata only)</i>
<s>    ├── </s><b>sqs/</b>
<s>    │   └── </s><b>orders/</b>                                              <i># queue</i>
<s>    │       ├── </s>metadata.json
<s>    │       ├── </s><b class="cfs-link">dead-letter-queue</b> -&gt; /us-east-1/sqs/orders-dlq   <i># link to another queue</i>
<s>    │       └── </s><b>metrics/</b>                                         <i># CloudWatch metrics</i>
<s>    └── </s><b>lambda/functions/</b>
<s>        └── </s><b>process-orders/</b>                                      <i># function</i>
<s>            ├── </s>metadata.json
<s>            └── </s><b class="cfs-link">role</b> -&gt; /global/iam/roles/process-orders-role    <i># link to its IAM role</i>
</pre>

Run `tree` in any directory to see your own. [Directory layout](usage/filesystem.md)
lists the path of each service.

## The bucket `aws s3 ls` calls empty

`aws s3 ls` prints nothing for this bucket, but it is still storing a 48.3 GB old
version and an unfinished upload. The AWS CLI needs a different command for each.
In CloudFS, `tree -a` shows both, under `.versions/` and `.uploads/`.

<picture class="cfs-demo cfs-demo--light">
  <source srcset="assets/demo-bucket-light.png" media="(prefers-reduced-motion: reduce)">
  <img src="assets/demo-bucket-light.gif" loading="lazy" width="1648" height="768" alt="What is in my S3 bucket? With the AWS CLI, s3 ls prints nothing, and list-object-versions and list-multipart-uploads then show an old version and an unfinished upload. In CloudFS, tree -a shows both.">
</picture>
<picture class="cfs-demo cfs-demo--dark">
  <source srcset="assets/demo-bucket-dark.png" media="(prefers-reduced-motion: reduce)">
  <img src="assets/demo-bucket-dark.gif" loading="lazy" width="1648" height="768" alt="What is in my S3 bucket? With the AWS CLI, s3 ls prints nothing, and list-object-versions and list-multipart-uploads then show an old version and an unfinished upload. In CloudFS, tree -a shows both.">
</picture>

## Features

<div class="grid cards cfs-features" markdown>

-   :material-file-tree:{ .lg .middle } **One directory tree**

    ---

    Resources have paths such as `/us-east-1/sqs/orders` and
    `/global/iam/roles/<name>`. Every region has the same layout.

    [:octicons-arrow-right-24: Directory layout](usage/filesystem.md)

-   :material-console:{ .lg .middle } **Commands you already know**

    ---

    `ls`, `cd`, `cat`, `tree`, `find` and `grep` work on any resource. Add
    `--json` for JSON output.

    [:octicons-arrow-right-24: Commands](usage/commands.md)

-   :material-link-variant:{ .lg .middle } **Relationships**

    ---

    A Lambda function has a link to its role, and an SQS queue has a link to its
    dead-letter queue. `rel` lists references in both directions.

    [:octicons-arrow-right-24: `rel`](usage/commands.md)

-   :material-list-status:{ .lg .middle } **Listings that admit what they don't know**

    ---

    `ls` marks results that are partial, out of date or not checked.

    [:octicons-arrow-right-24: Reading `ls`](usage/reading-ls.md)

-   :material-lock-outline:{ .lg .middle } **Read-only unless you say otherwise**

    ---

    Only a session started with `--write` can change resources. CloudFS never
    reads S3 object contents or SQS message bodies.

    [:octicons-arrow-right-24: AWS credentials](getting-started/installation.md#aws-credentials)

-   :material-file-edit-outline:{ .lg .middle } **Review before you push, undo after**

    ---

    Each change is a local YAML file until you run `push`. `undo` plans the
    reverse of a change you pushed.

    [:octicons-arrow-right-24: Write mode](write-mode/index.md)

</div>

## Ways to run it

=== "Interactive shell"

    ```sh
    uv run cloudfs shell --region us-east-1
    ```

=== "Scripts"

    `exec` runs the commands you pass and prints JSON. See [Scripting](usage/scripting.md).

    ```sh
    uv run cloudfs exec --region us-east-1 "cd ec2/volumes" "ls -l"
    ```

=== "Socket session"

    `serve` keeps one session open for several processes. See
    [Socket sessions](usage/socket-sessions.md).

    ```sh
    uv run cloudfs serve --socket PATH
    ```

All three are read-only unless you add `--write`.

## Paper

For the design and evaluation of CloudFS, read the paper,
[*CloudFS: An Agent-Native Interface for Cloud Infrastructure Management*](https://arxiv.org/abs/2612.23711).
If you use CloudFS in your research, please cite:

```bibtex
@misc{yang2026cloudfsagentnativeinterfacecloud,
      title={CloudFS: An Agent-Native Interface for Cloud Infrastructure Management},
      author={Zhenning Yang and Minghao Li and Kaden Gruizenga and Yiming Qiu and Hui Guan and Ang Chen},
      year={2026},
      eprint={2612.23711},
      archivePrefix={arXiv},
      primaryClass={cs.DC},
      url={https://arxiv.org/abs/2612.23711},
}
```
