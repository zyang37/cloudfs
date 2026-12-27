# `tree`

See several levels at once.

## Show a service

```console
cloudfs:/us-east-1$ tree lambda
/us-east-1/lambda
└── functions/
    └── process-orders/
        ├── metadata.json
        ├── role -> /global/iam/roles/process-orders-role
        ├── log-group -> /us-east-1/logs/log-groups/%2Faws%2Flambda%2Fprocess-orders
        ├── security-groups/  empty
        └── subnets/  empty

4 directories, 1 file, 2 links
```

## Limit the depth

```console
cloudfs:/us-east-1$ tree -L 1 /
/
├── global/
├── us-east-1/
└── us-west-2/

3 directories, 0 files
```

## Show directories only

```console
cloudfs:/us-east-1$ tree -d /global
/global
└── iam/
    └── roles/
        └── process-orders-role/

3 directories, 0 files
```

See also: [`tree` options](../usage/commands.md#tree)
