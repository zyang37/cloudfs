# `update`

Change a resource's settings. Start the session with `cfs shell --write`.

## Change a setting

**1. Plan it.** `update` opens your editor on the current settings:

```console
cloudfs[write]:/us-east-1$ update sqs/orders
```

**2. Edit the value.** Here, `VisibilityTimeout` was `30`:

```yaml
VisibilityTimeout: 60                 # integer
```

**3. Review the change.** CloudFS checks the file when you close the editor:

```console
[1] update /us-east-1/sqs/orders: valid (1 change, in place)
cloudfs[write]:/us-east-1$ status
  #  ACTION  PATH                   STATE  TIME
  1  update  /us-east-1/sqs/orders  valid  14:02:40
1 valid (push sends it)
```

`status 1` shows the exact change:

```text
change      replace /VisibilityTimeout: 30 -> 60 (in place)
```

**4. Send it.** Only the values you changed are sent:

```console
cloudfs[write]:/us-east-1$ push
```

## Remove a setting

Delete its line from the file, then `push`.

See also: [Write mode](../write-mode/index.md), [`undo`](../write-mode/undo.md)
