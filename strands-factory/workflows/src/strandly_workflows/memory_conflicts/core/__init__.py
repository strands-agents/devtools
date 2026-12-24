"""The memory-agnostic pipeline. Each step was measured on the PR review memory on held-out modules.

1. :mod:`.records`  list every record and group them (by a metadata key; one group per value). A
                    :class:`.records.View` picks what the models see of each record.
2. :mod:`.scan`     an agent reads each whole group and proposes pairs a reader could not both
                    follow, with the situation where they collide. Two passes in different orders.
3. :mod:`.judge`    an agent writes the case and what each record says there; the Decider answers
                    when it is confident, a stronger model judges the rest.
4. :mod:`.arbiter`  decide who wins: the one memory-specific step, plugged in per scope.
5. :mod:`.triage`   run the steps for the records that changed in a window; build the entries.

:mod:`.decisions` is the lasting record of every judged pair and its answer (also the labelled
history, see :func:`.decisions.labels`); :mod:`.github` opens or updates the one PR that carries it.
:mod:`.scope` names what a memory scope needs.
"""
