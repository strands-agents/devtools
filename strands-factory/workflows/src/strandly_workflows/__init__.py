"""Strandly workflows: discrete background procedures on a dedicated AgentCore Runtime.

Define one with :func:`~strandly_workflows.registry.workflow`; the runtime app
(:mod:`strandly_workflows.app`) runs it when its EventBridge schedule fires, recording every run in
the workflows run table (:mod:`strandly_workflows.runs`).
"""
