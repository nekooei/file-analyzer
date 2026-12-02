"""Inventory a folder, ask the gateway, and apply the rules locally."""

from __future__ import annotations

from dataclasses import dataclass

from file_analyzer.core.organize.errors import OrganizeError
from file_analyzer.core.organize.gateway import (
    GatewayConfig,
    UrlOpen,
    assistant_content,
    missing_gateway_settings,
    organization_messages,
    post_chat,
)
from file_analyzer.core.organize.inventory import FOLDER_LIMIT, build_inventory, format_inventory
from file_analyzer.core.organize.rules import (
    Collision,
    FileMove,
    OrganizeRule,
    Proposal,
    RejectedRule,
    RuleApplication,
    apply_rules,
    parse_proposal,
)


@dataclass(frozen=True, slots=True)
class OrganizePreview:
    summary: str
    rules: tuple[OrganizeRule, ...]
    rejected: tuple[RejectedRule, ...]
    moves: tuple[FileMove, ...]
    collisions: tuple[Collision, ...]
    counts: tuple[tuple[str, int], ...]
    omitted_folders: int
    skipped_in_place: int
    skipped_protected: int
    skipped_unsafe: int

    @classmethod
    def from_parts(
        cls,
        proposal: Proposal,
        applied: RuleApplication,
        *,
        omitted_folders: int,
    ) -> OrganizePreview:
        return cls(
            summary=proposal.summary,
            rules=proposal.rules,
            rejected=proposal.rejected,
            moves=applied.moves,
            collisions=applied.collisions,
            counts=applied.counts(),
            omitted_folders=omitted_folders,
            skipped_in_place=applied.skipped_in_place,
            skipped_protected=applied.skipped_protected,
            skipped_unsafe=applied.skipped_unsafe,
        )


def propose(
    root: str,
    config: GatewayConfig,
    *,
    allow_appdata: bool = False,
    protected_paths: tuple[str, ...] = (),
    timeout: float = 60.0,
    urlopen: UrlOpen | None = None,
    folder_limit: int = FOLDER_LIMIT,
) -> OrganizePreview:
    """Build an inventory, call the gateway, and plan moves. Nothing is moved."""
    if missing_gateway_settings(config.url, config.api_key, config.model):
        raise OrganizeError("gateway settings are incomplete")
    inventory = build_inventory(
        root,
        allow_appdata=allow_appdata,
        protected_paths=protected_paths,
        folder_limit=folder_limit,
    )
    if not any(folder.file_count for folder in inventory.folders):
        raise OrganizeError("that folder has no files to organize")
    payload = post_chat(
        url=config.url,
        api_key=config.api_key,
        payload={
            "model": config.model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": organization_messages(format_inventory(inventory)),
        },
        timeout=timeout,
        urlopen=urlopen,
    )
    proposal = parse_proposal(assistant_content(payload))
    applied = apply_rules(
        root,
        proposal.rules,
        allow_appdata=allow_appdata,
        protected_paths=protected_paths,
    )
    return OrganizePreview.from_parts(proposal, applied, omitted_folders=inventory.omitted_folders)
