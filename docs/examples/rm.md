# `rm`

Delete a resource. Start the session with `cfs shell --write`.

## Delete a queue

`rm` only plans the delete. `push` sends it:

```console
cloudfs[write]:/us-east-1$ rm sqs/old
[1] rm /us-east-1/sqs/old: valid
cloudfs[write]:/us-east-1$ push
[1] rm /us-east-1/sqs/old: succeeded in 60 s
```

## Delete several resources

Name each one. `rm` does not accept patterns or directories of resources:

```console
cloudfs[write]:/us-east-1$ rm sqs/old sqs/older
```

## Ignore missing resources

```console
cloudfs[write]:/us-east-1$ rm sqs/missing
rm: /us-east-1/sqs/missing: No such file or directory
cloudfs[write]:/us-east-1$ rm -f sqs/missing
```

See also: [Write mode](../write-mode/index.md), [`undo`](../write-mode/undo.md)
