# JSON output

Process results with [`jq`](https://jqlang.org/). `cfs exec` prints one JSON object for
the session, then one for each command.

## See the format

```sh
cfs exec --region us-east-1 "find s3 -name '*.csv'" |
  jq 'select(.command != "startup")'
```

```json
{
  "command": "find s3 -name '*.csv'",
  "ok": true,
  "error": null,
  "output": {
    "matches": [
      "s3/example-documents/reports/daily.csv",
      "s3/example-documents/reports/2026/january.csv"
    ],
    "complete": true,
    "stopped": null,
    "skipped": [],
    "partial": []
  }
}
```

## Get one setting

```sh
cfs exec --region us-east-1 "cat lambda/functions/process-orders" |
  jq -r 'select(.command != "startup") | .output.Runtime'
```

```text
python3.13
```

## Make a table

```sh
cfs exec --region us-east-1 "ls ec2/volumes" |
  jq -r 'select(.command != "startup") | .output.entries[]
         | [.name, .summary.VolumeType, .summary.Size] | @tsv'
```

```text
vol-0a1b2c3d	gp3	8
vol-0spare01	gp2	100
```

## Get JSON in the shell

Add `--json` to any command:

```console
cloudfs:/us-east-1$ cat sqs/orders --json
```

See also: [`cfs exec`](exec.md)
