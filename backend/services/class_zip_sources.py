"""Recover a class upload without re-reading members that already have results."""
from __future__ import annotations

import hashlib

from backend.db import file_repository
from backend.db.class_zip_repository import REJECTED_MEMBERS, unavailable, validate_container, validate_member
from backend.services.class_zip_capacity import read_stored_submission
from backend.services.upload_contract import submission_upload_limit, validate_submission_upload
from backend.storage import StorageObjectNotFound, get_storage
from backend.tools.file_processing import RawUploadSource, extract_raw_files_from_archive


def _read(file, maximum):
    storage = get_storage()
    if (file.storage_backend != storage.name or file.size_bytes > maximum
            or file.availability_status not in {"available", "cleanup_pending"}):
        raise unavailable()
    try:
        data = read_stored_submission(storage, file, maximum)
    except StorageObjectNotFound:
        raise unavailable() from None
    if len(data) != file.size_bytes or hashlib.sha256(data).hexdigest() != file.sha256:
        raise unavailable()
    return data


def _extract(container, manifest, saved):
    from backend.services.host_budget import reserve_now
    with reserve_now("archive", 2 * container.size_bytes + sum(manifest["sizes"]),
                     code="submission_archive_processing_unavailable"):
        return _extract_reserved(container, manifest, saved)


def _extract_reserved(container, manifest, saved):
    data = _read(container, submission_upload_limit(container.original_name, True))
    if validate_submission_upload(container.original_name, data, class_zip=True) != sum(manifest["sizes"]):
        raise unavailable()
    members = extract_raw_files_from_archive(data, container.original_name, content_type=container.content_type,
        large_zip_pdfs=True, defer_class_pdfs=True, saved_members=saved)
    if len(members) != len(manifest["sizes"]):
        raise unavailable()
    return members


def prepare_members(owner_id, task_id, manifest):
    files = {f.id: f for f in file_repository.list_files(owner_id=owner_id, assignment_id=task_id)}
    container = files.get(manifest["id"])
    validate_container(container, manifest, owner_id, task_id)
    saved, originals = {}, {}
    for index in range(len(manifest["sizes"])):
        entry = manifest["members"].get(str(index))
        if entry is None:
            if manifest.get("complete"):
                raise unavailable()
            rejected = manifest.get("rejections", {}).get(str(index))
            if rejected:
                pointer = files.get(rejected["id"])
                expected = file_repository.archive_member_reference_content(
                    container_sha256=container.sha256, member_name=rejected["name"])
                if (not pointer or pointer.kind != "submission_archive_member_reference"
                        or pointer.id not in manifest["pointers"] or pointer.availability_status != "available"
                        or pointer.sha256 != hashlib.sha256(expected).hexdigest() or rejected["error"] not in REJECTED_MEMBERS):
                    raise unavailable()
                originals[index] = pointer
                saved[index] = RawUploadSource(rejected["name"], None, container.content_type,
                                               rejected["error"], "archive")
            continue
        file = files.get(entry["id"])
        validate_member(file, container, manifest, index)
        if file.availability_status != "available":
            raise unavailable()
        originals[index] = file
        saved[index] = RawUploadSource(file.original_name, None, file.content_type, entry["error"],
                                       entry["phase"], saved_sha256=file.sha256)
    if saved and len(saved) == len(manifest["sizes"]):
        members = list(saved.values())
    else:
        members = _extract(container, manifest, saved)
    return container, members, originals


def read_member(file, container, manifest, index, fence):
    from backend.domain.errors import InvalidTransition

    try:
        return _read(file, file.size_bytes)
    except InvalidTransition:
        # The fallback is bound to the same upload, position, name and SHA.
        # Re-extract only this member, even when other members failed too.
        if container.availability_status == "unavailable":
            raise
        skip = {i: RawUploadSource("", None, "") for i in range(len(manifest["sizes"])) if i != index}
        raw = _extract(container, manifest, skip)[index]
        if raw.load_pdf:
            raw = raw.load_pdf()
        if (raw.filename != file.original_name or raw.content is None or len(raw.content) != file.size_bytes
                or hashlib.sha256(raw.content).hexdigest() != file.sha256):
            raise unavailable() from None
        from backend.db.class_zip_repository import restore_member
        restore_member(file, index, raw.content, get_storage(), **fence)
        return raw.content
