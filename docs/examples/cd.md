# `cd` and `pwd`

Move between regions, services and resources.

## Enter a directory

```console
cloudfs:/us-east-1$ cd sqs/orders
cloudfs:/us-east-1/sqs/orders$ pwd
/us-east-1/sqs/orders
```

## Go back

```console
cloudfs:/us-east-1/sqs/orders$ cd /global/iam/roles
cloudfs:/global/iam/roles$ cd -
cloudfs:/us-east-1/sqs/orders$ cd ..
cloudfs:/us-east-1/sqs$ cd
cloudfs:/us-east-1$
```

`cd -` returns to the previous directory, and `cd` alone returns to your home region.

## Switch regions

```console
cloudfs:/us-east-1$ ls /
global/  us-east-1/  us-west-2/
cloudfs:/us-east-1$ cd /us-west-2/sqs
cloudfs:/us-west-2/sqs$ ls
orders/
```

See also: [`cd` options](../usage/commands.md#cd), [Directory layout](../usage/filesystem.md)
