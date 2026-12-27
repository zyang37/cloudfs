# `new`

Create a resource. Start the session with `--write`:

```sh
cfs shell --write
```

!!! warning
    `push` changes live resources. Try these on the
    [AWS Emulator](../getting-started/aws-emulator.md) or in a disposable account first.

## Create a queue

**1. Plan it.** `new` opens your editor on a file of the queue's settings:

```console
cloudfs[write]:/us-east-1$ new sqs/orders
```

**2. Fill in the settings you want.** Leave the rest as they are (shortened here):

```yaml
QueueName: "orders"                   # [create-only] string
# --- optional ---
FifoQueue: "<boolean>"                # [create-only] boolean
VisibilityTimeout: 30                 # integer
DelaySeconds: "<integer>"             # integer
```

**3. Check it.** CloudFS checks the file when you close the editor. Nothing has been sent
to AWS yet:

```console
[1] new /us-east-1/sqs/orders (AWS::SQS::Queue): valid
cloudfs[write]:/us-east-1$ status
  #  ACTION  PATH                   STATE  TIME
  1  new     /us-east-1/sqs/orders  valid  14:02:11
1 valid (push sends it)
```

**4. Send it.**

```console
cloudfs[write]:/us-east-1$ push
[1] new /us-east-1/sqs/orders: succeeded in 61 s
  identifier  https://sqs.us-east-1.amazonaws.com/123456789012/orders
  read back   {"QueueName": "orders", "VisibilityTimeout": 30, ...}
```

## Change your mind

Before you push, `edit` reopens the file and `drop` removes the action from the plan:

```console
cloudfs[write]:/us-east-1$ edit 1
cloudfs[write]:/us-east-1$ drop 1
[1] new /us-east-1/sqs/orders: dropped
```

See also: [Write mode](../write-mode/index.md), [`undo`](../write-mode/undo.md)
