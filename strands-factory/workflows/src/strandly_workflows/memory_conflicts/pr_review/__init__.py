"""The PR review memory: rules a reviewer agent learned from a repository's past reviews.

Its rules are about a codebase, so the current code decides who wins (:mod:`.evidence`, over a
snapshot downloaded by :mod:`.repo`). :mod:`.scopes` names the reviewed repositories.
"""
