"""Provider-owned crew records and immutable certificate files."""

from uuid import UUID

from scopeiq.common.errors import NotFound, PermissionDenied
from scopeiq.config import get_settings

MEMBERS = "CORE.CREW_DIRECTORY_MEMBER"
CERTIFICATES = "CORE.CREW_DIRECTORY_CERTIFICATE"
ROLES = ("Site Supervisor", "Tower Technicians/Riggers", "Ground Technicians", "Crane operator", "Signal persons", "Spotter")


def provider_for(user: dict) -> str:
    provider = user.get("sp") or user.get("org")
    if user["role"] != "CX_SP" or not provider:
        raise PermissionDenied("The crew directory belongs to your service provider organisation.")
    return provider


def member_for(repository, provider: str, crew_id: str) -> dict:
    return repository.get(MEMBERS, PROVIDER=provider, CREW_ID=crew_id)


def certificate_path(certificate_id: str):
    return get_settings().path("paths.output_dir").parent / "crew_directory_uploads" / UUID(certificate_id).hex


def certificate_file(certificate_id: str):
    path = certificate_path(certificate_id)
    if not path.is_file():
        raise NotFound("Crew certificate file not found.")
    return path
