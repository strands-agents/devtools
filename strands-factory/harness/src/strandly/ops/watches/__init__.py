"""Watches: a small check, written by the agent, that wakes the session that armed it.

A watch holds Python for the Monty interpreter, a polling interval and an expiry. The watcher
Lambda (``ops.lambdas.watches``) runs every due check with only the host functions in
:mod:`~strandly.ops.watches.host`, and when one fires, invokes the session that armed it again, with
the trigger context it was armed with. A long wait (CI, a review, a deploy) then costs no agent
runtime, and every wake-up is a new run with its own lifetime.

stdlib + boto3 only at import (ships in the Lambda bundle); Monty is imported when a check runs.
"""
