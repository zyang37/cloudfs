# Metrics

Print a CloudWatch metric with `cat`.

## Find a resource's metrics

```console
cloudfs:/us-east-1$ ls sqs/orders/metrics
ApproximateAgeOfOldestMessage.json          NumberOfMessagesSent.json
ApproximateNumberOfMessagesDelayed.json     SentMessageSize.json
ApproximateNumberOfMessagesNotVisible.json
ApproximateNumberOfMessagesVisible.json
NumberOfEmptyReceives.json
NumberOfMessagesDeleted.json
NumberOfMessagesReceived.json
cloudfs:/us-east-1$ cd sqs/orders/metrics
```

## Print recent values

The highest value in each five minutes of the last hour:

```sh
cat NumberOfMessagesSent.json --since 1h --period 300 --stat Maximum
```

## Print a time window

```sh
cat ApproximateNumberOfMessagesVisible.json --start 2026-01-15T09:00Z --end 2026-01-15T10:00Z
```

The values are under `Datapoints` (shortened here):

```json
{
  "MetricName": "ApproximateNumberOfMessagesVisible",
  "Statistic": "Average",
  "Period": 60,
  "Unit": "Count",
  "Datapoints": [
    {
      "Timestamp": "2026-01-15T09:30:00Z",
      "Value": 80.0
    },
    {
      "Timestamp": "2026-01-15T09:31:00Z",
      "Value": 120.0
    }
  ]
}
```

See also: [`cat` options](../usage/commands.md#cat)
