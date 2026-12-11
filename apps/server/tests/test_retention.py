"""Documents, outputs and jobs deleted past RETENTION_DAYS (#132)."""

import asyncio
from datetime import timedelta

import pytest

from src.domain.pipeline import PipelineSpec, Step
from src.services.files import FileStore
from src.services.job_store import utc_now
from tests.test_jobs import finished, open_service, registry_of, start_job, upload

FORMAT_STEP = {"processor": "vitepress-format", "params": {}}


def files_under(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def test_a_purge_past_the_period_deletes_old_jobs_documents_and_files(
    jobs_client, tmp_path
):
    old_document = upload(jobs_client).json()["document_id"]
    old_job = start_job(jobs_client, old_document, steps=[FORMAT_STEP]).json()["job_id"]
    finished(jobs_client, old_job)
    service = jobs_client.app.state.jobs
    later = utc_now() + timedelta(days=8)

    # A document and job of the day the purge runs: they stay.
    async def age(job_id, document_id):
        await service.store.update_job(job_id, created_at=later, finished_at=later)
        await service.store.update_document(document_id, created_at=later)

    new_document = upload(jobs_client).json()["document_id"]
    new_job = start_job(jobs_client, new_document).json()["job_id"]
    finished(jobs_client, new_job)
    jobs_client.portal.call(age, new_job, new_document)

    purged = jobs_client.portal.call(service.purge, later)

    assert purged == {"jobs": 1, "documents": 1}
    assert jobs_client.get(f"/jobs/{old_job}").status_code == 404
    assert jobs_client.get(f"/jobs/{old_job}/events").status_code == 404
    assert jobs_client.get(f"/jobs/{new_job}").json()["status"] == "succeeded"
    assert jobs_client.get(f"/jobs/{new_job}/outputs/vitepress").status_code == 200
    stored = files_under(tmp_path / "files")
    assert not any(old_job in name or old_document in name for name in stored)
    assert any(new_job in name for name in stored)
    assert any(new_document in name for name in stored)


def test_a_purge_within_the_period_deletes_nothing(jobs_client):
    document_id = upload(jobs_client).json()["document_id"]
    job_id = start_job(jobs_client, document_id).json()["job_id"]
    finished(jobs_client, job_id)
    service = jobs_client.app.state.jobs

    purged = jobs_client.portal.call(service.purge, utc_now() + timedelta(days=6))

    assert purged == {"jobs": 0, "documents": 0}
    assert jobs_client.get(f"/jobs/{job_id}").status_code == 200


def test_an_unfinished_job_and_its_document_are_kept(tmp_path):
    async def scenario():
        service = await open_service(tmp_path, registry_of())
        try:
            document = await service.add_document("owner", "guide.md", b"# Guide")
            spec = PipelineSpec(
                steps=[Step(processor="crashing")], exports=["streamed"]
            )
            job = await service.submit("owner", document.id, spec)
            purged = await service.purge(utc_now() + timedelta(days=30))
            return purged, await service.store.job(job.id)
        finally:
            await service.close()

    purged, job = asyncio.run(scenario())

    assert purged == {"jobs": 0, "documents": 0}
    assert job.status == "queued"


def test_the_purge_runs_at_once_then_again_on_its_period(tmp_path):
    async def finished_days_ago(service, days):
        document = await service.add_document("owner", "guide.md", b"# Guide")
        spec = PipelineSpec(steps=[], exports=["streamed"])
        job = await service.submit("owner", document.id, spec)
        await service.run(job.id, llm=None)
        then = utc_now() - timedelta(days=days)
        await service.store.update_job(job.id, finished_at=then)
        await service.store.update_document(document.id, created_at=then)
        return job.id

    async def scenario():
        service = await open_service(tmp_path, registry_of())
        try:
            first = await finished_days_ago(service, 8)
            service.keep_purging(every_seconds=0.05)
            await asyncio.sleep(0.02)
            after_start = await service.store.job(first)
            second = await finished_days_ago(service, 8)
            await asyncio.sleep(0.1)
            return after_start, await service.store.job(second)
        finally:
            await service.close()

    after_start, second = asyncio.run(scenario())

    assert after_start is None  # purged as it started
    assert second is None  # purged by the next turn


def test_a_document_a_new_job_uses_is_not_deleted(tmp_path):
    async def scenario():
        service = await open_service(tmp_path, registry_of())
        try:
            document = await service.add_document("owner", "guide.md", b"# Guide")
            later = utc_now() + timedelta(days=30)
            # Selected as expired, then a job comes for it before the delete.
            spec = PipelineSpec(steps=[], exports=["streamed"])
            await service.submit("owner", document.id, spec)
            deleted = await service.store.delete_expired_documents(later)
            return deleted, await service.store.document(document.id)
        finally:
            await service.close()

    deleted, document = asyncio.run(scenario())

    assert deleted == []
    assert document is not None


def test_many_expired_jobs_are_purged_in_batches(tmp_path):
    async def scenario():
        service = await open_service(tmp_path, registry_of())
        try:
            spec = PipelineSpec(steps=[], exports=["streamed"])
            document = await service.add_document("owner", "guide.md", b"# Guide")
            then = utc_now() - timedelta(days=30)
            for _ in range(7):
                job = await service.submit("owner", document.id, spec)
                await service.store.update_job(
                    job.id, status="succeeded", finished_at=then
                )
            await service.store.update_document(document.id, created_at=then)
            return await service.purge(batch=3)
        finally:
            await service.close()

    assert asyncio.run(scenario()) == {"jobs": 7, "documents": 1}


def test_an_output_whose_file_is_gone_is_not_found(jobs_client, tmp_path):
    import shutil

    document_id = upload(jobs_client).json()["document_id"]
    job_id = start_job(jobs_client, document_id).json()["job_id"]
    finished(jobs_client, job_id)
    shutil.rmtree(tmp_path / "files" / "outputs" / job_id)

    response = jobs_client.get(f"/jobs/{job_id}/outputs/vitepress")

    assert response.status_code == 404
    assert response.json()["code"] == "output_not_found"


def test_a_file_or_a_directory_is_deleted_and_a_missing_one_ignored(tmp_path):
    files = FileStore(tmp_path)

    async def scenario():
        await files.put("documents/a", b"a")
        await files.put("outputs/j/1/markdown", b"m")
        await files.delete("documents/a")
        await files.delete("outputs/j")
        await files.delete("outputs/missing")

    asyncio.run(scenario())

    assert files_under(tmp_path) == []


def test_a_key_leaving_the_store_is_not_deleted(tmp_path):
    files = FileStore(tmp_path / "files")

    with pytest.raises(ValueError, match="leaves the store"):
        asyncio.run(files.delete("../outside"))
