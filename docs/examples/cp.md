# `cp`

Create a resource from an existing one's settings. Start the session with
`cfs shell --write`.

## Copy a queue

`cp` takes only the resource to copy. You name the new one in the file:

```console
cloudfs[write]:/us-east-1$ cp sqs/orders
```

Replace the `<CHANGE: ...>` value with the new name (shortened here):

```yaml
QueueName: "<CHANGE: was orders>"     # was "orders" · [create-only] string
VisibilityTimeout: 30                 # integer
```

Then send it:

```console
cloudfs[write]:/us-east-1$ push
```

The copy has the same settings, but not the contents, such as messages or objects.

See also: [Write mode](../write-mode/index.md), [`new`](new.md)
