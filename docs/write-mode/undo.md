# Undo

`undo N` plans the reverse of an action that succeeded. It sends nothing: it
stages ordinary `rm`, `new` and `update` actions, and `push` sends them.

```console
cloudfs[write]:/us-east-1$ undo 1                          # action 1 made a VPC; 2 to 4 were built in it
Compensation plan for [1] new /us-east-1/ec2/vpcs/vpc-789:

  [5]  DELETE  /us-east-1/ec2/instances/i-123        undoes 4
  [6]  DELETE  /us-east-1/ec2/security-groups/sg-9   undoes 3
  [7]  DELETE  /us-east-1/ec2/subnets/subnet-456     undoes 2
  [8]  DELETE  /us-east-1/ec2/vpcs/vpc-789           undoes 1

4 actions staged (status lists them; push sends them, in this order).
cloudfs[write]:/us-east-1$ push
```

| Action N was | Its reverse |
|---|---|
| a create | a delete of what it made |
| a delete | a create with the settings the resource had. For a resource CloudFS made, those are the settings it asked for, at the values last read. For any other resource, they are the settings as last read |
| an update | an update that puts back the values it changed, and only those |

## How it works

- **Dependent resources.** If another action created a resource that refers to
  the one being deleted, that resource is deleted first. If an action only
  changed a resource to refer to it, the changed properties are restored and the
  resource stays. A later change to the same property is also reversed. Later
  changes to other properties are kept.
- **New ids.** A recreated resource gets a new id where AWS assigns one, and
  references are updated to match. If you undo the delete of a VPC and then the
  delete of its subnet, the subnet is created in the new VPC. `status N` shows
  the ids a resource has had (`resource  R1: vpc-111 -> vpc-999`).
- **Repeated undo.** If a resource is already deleted, restored or planned,
  `undo` says so and does not plan it again. You can also undo a pushed undo.
- **Order.** `push` sends an undo's actions in order, even if you pass their
  numbers in another order. An interrupted undo continues from the plan on disk.

## When undo is refused

`undo` gives the reason and plans nothing in these cases:

- The action was made in a different AWS account from the one you are signed in to.
- Something other than CloudFS has changed the value since.
- A reference was not made by any action in the plan.
- A create requires a setting that AWS never returns.
- Two resources refer to each other.
- Another action on the same resources is still planned or running.

## Limits

Undo does not restore the contents of a deleted resource (objects, messages,
data), its original id, or anything AWS created alongside it.

Undo finds a dependency only if one resource holds another's id or ARN, which is
the same rule `rel` uses. It does not find references by plain name. If one
exists, AWS refuses the delete.
