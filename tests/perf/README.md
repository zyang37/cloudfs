# Performance tests

These run only with `--perf`. "Saved" numbers are in `baseline.json`, and the limits are in `conftest.py`.

| File | Test | What it measures | Fails when |
|---|---|---|---|
| `test_requests.py` | `test_requests_per_command[20]` | AWS requests to open a session and to run each of 22 commands, with 20 resources of each type | More than 5% above the saved number |
| `test_requests.py` | `test_requests_per_command[200]` | The same, with 200 resources of each type | More than 5% above the saved number |
| `test_requests.py` | `test_a_repeated_command_is_answered_from_the_cache` | AWS requests when each of the 22 commands runs a second time | Any request is sent |
| `test_requests.py` | `test_reading_one_resource_costs_the_same_in_a_large_account` | Extra AWS requests for `cat` of a queue, function, log group, table or role with 200 resources of each type instead of 20 | Any extra request is sent |
| `test_waiting.py` | `test_waiting_on_aws` | Time waiting on AWS for `ls`, `ls -l '/*/sqs'`, `tree sqs`, `find .`, and `grep -r` on queues and on functions | More than 25% plus half a request above the saved number |
| `test_hit_rate.py` | `test_prefetch` | Cache hit rate, without prefetch and with 5 prefetch settings | More than 2 points below the saved rate |
| `test_hit_rate.py` | `test_prefetch` | Background requests per command | More than 10% above the saved number |
| `test_hit_rate.py` | `test_prefetch` | Hit rate added by prefetch | Less than 5 points |
| `test_hit_rate.py` | `test_prefetch` | Requests the user waits for, compared with no prefetch | More than 95% |
| `test_hit_rate.py` | `test_the_same_session_gives_the_same_numbers` | The same simulated session, run twice | The numbers differ |
| `test_own_cost.py` | `test_time_grows_with_the_directory_and_not_faster[ls sqs]` | CloudFS's own time for `ls` with 5000 entries, compared with 1000 | More than 10 times as long |
| `test_own_cost.py` | `test_time_grows_with_the_directory_and_not_faster[ls -l sqs]` | The same, for `ls -l` | More than 10 times as long |
| `test_own_cost.py` | `test_time_grows_with_the_directory_and_not_faster[ls --json sqs]` | The same, for `ls --json` | More than 10 times as long |
| `test_own_cost.py` | `test_time_grows_with_the_directory_and_not_faster[find sqs -name '*9']` | The same, for `find -name` | More than 10 times as long |
| `test_own_cost.py` | `test_time_grows_with_the_directory_and_not_faster[tree -L 1 --limit 0 sqs]` | The same, for `tree` | More than 10 times as long |
| `test_own_cost.py` | `test_start` | Startup time of the command line and of `cloudfs exec pwd` | Never for being slow, it only prints the time |
| `test_own_cost.py` | `test_a_long_session_does_not_keep_growing` | Memory from minute 15 to minute 60 of a session | More than 1.5 times as much |
| `test_own_cost.py` | `test_a_long_session_does_not_keep_growing` | Cache size from minute 15 to minute 60 of a session | More than 1.5 times as much |
