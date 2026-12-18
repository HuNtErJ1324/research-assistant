"""Signals endpoints (docs/API.md "Signals"): research interests and the GitHub connection."""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Response

from .. import github, interests
from ..models import (
    GithubConnectRequest,
    GithubDeviceStart,
    GithubProject,
    GithubProjectPatch,
    GithubStatus,
    Interest,
    InterestCreate,
    InterestPatch,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["signals"])


# ------------------------------------------------------------------------------------------------
# Interests
# ------------------------------------------------------------------------------------------------
@router.get("/interests", response_model=list[Interest])
def list_interests() -> list[Interest]:
    return interests.list_interests()


@router.post("/interests", response_model=Interest)
def create_interest(req: InterestCreate) -> Interest:
    try:
        return interests.create_interest(req, source="manual")
    except interests.InterestConflict as e:
        raise HTTPException(409, str(e)) from e
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


@router.patch("/interests/{interest_id}", response_model=Interest)
def patch_interest(interest_id: int, patch: InterestPatch) -> Interest:
    try:
        return interests.patch_interest(interest_id, patch)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except interests.InterestConflict as e:
        raise HTTPException(409, str(e)) from e
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


@router.delete("/interests/{interest_id}", status_code=204)
def delete_interest(interest_id: int) -> Response:
    try:
        interests.delete_interest(interest_id)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    return Response(status_code=204)


# ------------------------------------------------------------------------------------------------
# GitHub
# ------------------------------------------------------------------------------------------------
@router.get("/github", response_model=GithubStatus)
def github_status() -> GithubStatus:
    return github.get_status()


@router.post("/github/connect", response_model=GithubStatus)
def github_connect(req: GithubConnectRequest) -> GithubStatus:
    try:
        github.connect(req.mode, req.token)
    except github.GithubError as e:
        raise HTTPException(400, str(e)) from e
    try:
        github.submit_refresh()
    except Exception as e:  # noqa: BLE001 - connecting succeeded; the refresh can be retried
        log.warning("could not submit github_refresh: %s", e)
    return github.get_status()


@router.post("/github/device/start", response_model=GithubDeviceStart)
def github_device_start() -> GithubDeviceStart:
    try:
        return github.start_device_flow()
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except github.GithubError as e:
        raise HTTPException(502, str(e)) from e


@router.post("/github/disconnect", response_model=GithubStatus)
def github_disconnect() -> GithubStatus:
    return github.disconnect()


@router.patch("/github/projects/{owner}/{repo}", response_model=GithubProject)
def github_patch_project(owner: str, repo: str, patch: GithubProjectPatch) -> GithubProject:
    try:
        return github.set_project_included(f"{owner}/{repo}", patch.included)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
