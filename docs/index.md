---
title: Home
hide:
  - navigation
  - toc
---

<div class="cfs-hero" markdown>

<div class="cfs-title" markdown>

<img class="cfs-logo" src="assets/logo.svg" alt="" width="48" height="40">

# <span>Cloud</span> as <span>F</span>ile<span>s</span>ystem

</div>

Manage your cloud infrastructure as simply as your files.
{ .cfs-lead }

<div class="cfs-actions" markdown>

[:material-rocket-launch-outline: Get started](getting-started/installation.md){ .md-button .md-button--primary }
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

<video class="cfs-demo cfs-demo--light" width="1280" height="724" poster="assets/demo-browse-light.png" autoplay loop muted playsinline aria-label="Listing EC2 instances, SQS queues, S3 buckets and Lambda functions takes a different AWS CLI command for each: ec2 describe-instances, sqs list-queues, s3 ls and lambda list-functions. CloudFS lists the services in a region with ls, then uses ls, ll and cd for all of them. Listing an EC2 instance shows its subnet and VPC as links.">
  <source src="assets/demo-browse-light.mp4" type="video/mp4" media="(prefers-reduced-motion: no-preference)">
</video>
<video class="cfs-demo cfs-demo--dark" width="1280" height="724" poster="assets/demo-browse-dark.png" autoplay loop muted playsinline aria-label="Listing EC2 instances, SQS queues, S3 buckets and Lambda functions takes a different AWS CLI command for each: ec2 describe-instances, sqs list-queues, s3 ls and lambda list-functions. CloudFS lists the services in a region with ls, then uses ls, ll and cd for all of them. Listing an EC2 instance shows its subnet and VPC as links.">
  <source src="assets/demo-browse-dark.mp4" type="video/mp4" media="(prefers-reduced-motion: no-preference)">
</video>

</div>

<div class="grid cards cfs-features" markdown>

-   :material-console:{ .lg .middle } **Familiar shell commands**

    ---

    Browse cloud resources with familiar commands (`ls`, `cd`, `cat`, `find`,
    `grep`) instead of service-specific commands in native cloud CLIs.

    [:octicons-arrow-right-24: Examples](examples/index.md)

-   :material-lightning-bolt-outline:{ .lg .middle } **Live infrastructure view**

    ---

    On-demand discovery via cloud read APIs, automatic refresh of active
    directories, and background prefetching for smooth browsing.

    [:octicons-arrow-right-24: Caching and prefetch](usage/loading.md#prefetch)

-   :material-file-edit-outline:{ .lg .middle } **Structured write workflow**

    ---

    Auto-generated operation templates (`new`, `update`, `rm`), staged apply
    (`push`), and built-in progress tracking (`status`).

    [:octicons-arrow-right-24: Write mode](write-mode/index.md)

</div>

## Your cloud infrastructure as a directory tree

Regions, services and resources are directories. Configuration is a JSON file, and
a relationship between two resources is a link.

<pre class="cfs-tree" tabindex="0">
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

## Start here

- Browse an AWS account: [Quick start](getting-started/quickstart.md)
- Learn the commands: [Examples](examples/index.md)
- Try CloudFS without an AWS account: [AWS Emulator](getting-started/aws-emulator.md)
- CloudFS for AI agents: [Agent Native](agent-native/index.md)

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
