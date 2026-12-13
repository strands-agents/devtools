"""Schedule actors (audit identity) keep issuer, subject and surface."""

from strandly.ops.schedules.model import Actor


def test_identity_round_trip():
    actor = Actor("portal:immutable-sub", "agent", "https://issuer/pool")
    assert Actor.from_item(actor.to_item()) == actor


def test_legacy_actor_round_trip_does_not_invent_issuer():
    item = {"actor": "portal:alice@example.com", "surface": "dashboard"}
    assert Actor.from_item(item).to_item() == item
    assert Actor.from_item(item).issuer == ""
