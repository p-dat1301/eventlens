"""Trusted issuer registries for live activation (D31).

``NoTrustedIssuers`` is the default: a policy file can never approve itself.
``PinnedIssuers`` approves exact ``(issuer, policy_id, sha256)`` triples that
the composition root pins in code, so editing a policy file (or swapping in
another one) stops matching until the pin is reviewed and changed.
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class NoTrustedIssuers:
    """Default registry: approves nothing, so live always fails closed."""

    def approves(self, issuer: str, policy_id: str, policy_sha256: str) -> bool:
        """Never approve."""
        del issuer, policy_id, policy_sha256
        return False


@dataclass(frozen=True, slots=True)
class PinnedIssuers:
    """Approve only exact pinned (issuer, policy ID, artifact digest) triples."""

    pins: frozenset[tuple[str, str, str]]

    def approves(self, issuer: str, policy_id: str, policy_sha256: str) -> bool:
        """Exact triple membership; no prefix, wildcard or digest-less match."""
        return (issuer, policy_id, policy_sha256) in self.pins
