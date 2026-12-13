"""The Monty check runtime behind check jobs (``ops.schedules.checks``).

:mod:`~strandly.ops.watches.runner` runs one check in Monty with only the host functions in
:mod:`~strandly.ops.watches.host`; the check-runner Lambda (``ops.lambdas.check_runner``) hosts it.
stdlib + boto3 only at import (ships in the Lambda bundle); Monty is imported when a check runs.
"""
