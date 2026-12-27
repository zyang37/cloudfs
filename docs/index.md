---
title: Home
hide:
  - navigation
  - toc
---

<div class="cfs-hero" markdown>

<img class="cfs-logo" src="assets/logo.svg" alt="" width="92" height="77">

# Cloud as Filesystem

Manage your cloud infrastructure as simply as your files.
{ .cfs-lead }

<div class="cfs-actions" markdown>

[:material-rocket-launch-outline: Get started](getting-started/quickstart.md){ .md-button .md-button--primary }
[:simple-arxiv: Paper](https://arxiv.org/abs/2612.23711){ .md-button }
[:fontawesome-brands-github: GitHub](https://github.com/zyang37/cloudfs){ .md-button }

<div class="cfs-install" markdown>

```sh
uv tool install cloudfs-cli
```

```sh
cfs shell
```

</div>

</div>

<picture class="cfs-demo cfs-demo--light">
  <source srcset="assets/demo-browse-light.png" media="(prefers-reduced-motion: reduce)">
  <img src="assets/demo-browse-light.gif" loading="lazy" width="1648" height="724" alt="Listing EC2 instances, SQS queues, S3 buckets and Lambda functions takes a different AWS CLI command for each: ec2 describe-instances, sqs list-queues, s3 ls and lambda list-functions. CloudFS lists the services in a region with ls, then uses ls, ll and cd for all of them.">
</picture>
<picture class="cfs-demo cfs-demo--dark">
  <source srcset="assets/demo-browse-dark.png" media="(prefers-reduced-motion: reduce)">
  <img src="assets/demo-browse-dark.gif" loading="lazy" width="1648" height="724" alt="Listing EC2 instances, SQS queues, S3 buckets and Lambda functions takes a different AWS CLI command for each: ec2 describe-instances, sqs list-queues, s3 ls and lambda list-functions. CloudFS lists the services in a region with ls, then uses ls, ll and cd for all of them.">
</picture>

</div>

<div class="grid cards cfs-features" markdown>

-   :material-console:{ .lg .middle } **Commands you already know**

    ---

    `ls`, `cd`, `cat`, `find` and `grep` work the same on every service,
    where the AWS CLI has a different command for each.

    [:octicons-arrow-right-24: Commands](usage/commands.md)

-   :material-lightning-bolt-outline:{ .lg .middle } **Adaptive prefetching**

    ---

    CloudFS reads ahead between commands, starting with what is near your
    current directory and what you visited recently. Moving around feels
    almost like a local filesystem.

    [:octicons-arrow-right-24: Caching and prefetch](usage/loading.md#prefetch)

-   :material-file-edit-outline:{ .lg .middle } **Writes from a template**

    ---

    `new`, `update` and `rm` resolve the resource type from the path and
    generate a template for the operation. `push` sends it, and `status`
    tracks every operation, including those still in progress.

    [:octicons-arrow-right-24: Write mode](write-mode/index.md)

</div>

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

## Start here

- Browse an AWS account: [Quick start](getting-started/quickstart.md)
- Try CloudFS without an AWS account: [AWS Emulator](getting-started/aws-emulator.md)
- CloudFS for AI agents: [Scripting](usage/scripting.md) and [Socket sessions](usage/socket-sessions.md)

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
