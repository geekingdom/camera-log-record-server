"""归档目录收据损坏后的后台恢复、阻塞诊断和 ACK 遗留保护。"""

import asyncio
import json
import os
import threading
from pathlib import Path

import pytest
from camera_logs.logs import archive_catalog_recovery
from camera_logs.logs.archive_receipts import (
    ArchiveIntegrityError,
    MetadataCorruptError,
    receipt_path,
    verify_stable_archive,
)
from test_archive_receipts import published, repository


async def _settle(root):
    """等待测试创建的有界恢复任务，不以任意 sleep 猜测磁盘任务完成。"""
    for _ in range(20):
        tasks = archive_catalog_recovery._recovery_tasks.get(str(root.resolve()), set())
        if not tasks:
            return
        await asyncio.gather(*tuple(tasks), return_exceptions=True)
    raise AssertionError("归档恢复任务未在有界轮次内完成")


async def test_corrupt_receipt_recovers_by_stable_full_verification_without_rewriting_proof(tmp_path):
    """损坏 receipt 只能全文确认同一版本后登记并确认，不能伪造新证明。"""
    target, member = published(tmp_path)
    receipt = receipt_path(target)
    receipt.write_text("{", encoding="utf-8")
    repo = repository(tmp_path)
    registered = []

    async def register(_repo, path, members, size):
        registered.append((path, members, size))

    completed = await archive_catalog_recovery.reconcile_receipts(repo, [receipt], register)
    assert not completed and receipt.exists()
    await _settle(tmp_path)
    completed = await archive_catalog_recovery.reconcile_receipts(repo, [receipt], register)
    assert completed == {target.resolve()}
    assert registered[0][0] == target
    assert registered[0][1][0]["taskId"] == member["taskId"]
    assert not receipt.exists()


async def test_corrupt_metadata_stays_blocked_without_deleting_any_archive_material(tmp_path):
    """无法证明成员身份时，只报告受阻状态，不能删除或猜测任何归档材料。"""
    target, member = published(tmp_path)
    receipt = receipt_path(target)
    metadata = target.with_name(target.name + ".metadata.json")
    metadata.write_text("{", encoding="utf-8")
    repo = repository(tmp_path)

    await archive_catalog_recovery.reconcile_receipts(repo, [receipt], lambda *_: None)
    await _settle(tmp_path)
    diagnostic = archive_catalog_recovery.recovery_snapshot(tmp_path, [receipt])
    assert diagnostic["recoveryBlockedJobs"] == 1
    assert diagnostic["recoveryError"] == "METADATA_CORRUPT"
    assert target.exists() and receipt.exists() and metadata.exists()
    assert (target.parent / member["indexName"]).exists()


async def test_missing_metadata_with_pending_receipt_is_blocked_and_retries_after_restore(tmp_path):
    """pending 尚在时缺少 metadata 不是正常确认，应保留受阻诊断并等待文件恢复。"""
    target, _ = published(tmp_path)
    receipt = receipt_path(target)
    metadata = target.with_name(target.name + ".metadata.json")
    original = metadata.read_bytes()
    metadata.unlink()
    repo = repository(tmp_path)

    await archive_catalog_recovery.reconcile_receipts(repo, [receipt], lambda *_: None)
    await _settle(tmp_path)
    assert archive_catalog_recovery.recovery_snapshot(tmp_path, [receipt])["recoveryError"] == "ARCHIVE_INPUT_UNAVAILABLE"
    metadata.write_bytes(original)
    registered = []

    async def register(_repo, path, *_args):
        registered.append(path)

    await archive_catalog_recovery.reconcile_receipts(repo, [receipt], register)
    await _settle(tmp_path)
    completed = await archive_catalog_recovery.reconcile_receipts(repo, [receipt], register)
    assert completed == {target.resolve()} and registered == [target] and not receipt.exists()


async def test_ack_left_by_interrupted_confirmation_is_restored_then_registered(tmp_path):
    """确认阶段断电留下 ACK 时，恢复原 pending 后仍由幂等目录登记收尾。"""
    target, _ = published(tmp_path)
    receipt = receipt_path(target)
    ack = receipt.with_name(receipt.name + ".interrupted.ack")
    os.replace(receipt, ack)
    repo = repository(tmp_path)
    registered = []

    async def register(_repo, path, *_args):
        registered.append(path)

    await archive_catalog_recovery.restore_acknowledgements([ack])
    assert receipt.exists() and not ack.exists()
    completed = await archive_catalog_recovery.reconcile_receipts(repo, [receipt], register)
    assert completed == {target.resolve()} and registered == [target]


async def test_ack_restore_failure_keeps_its_evidence_and_does_not_block_later_ack(tmp_path, monkeypatch):
    """一个 ACK 只读失败时，后续 ACK 仍需恢复，失败项保留供下一轮重试。"""
    first, _ = published(tmp_path, "first")
    second, _ = published(tmp_path, "second")
    first_receipt, second_receipt = receipt_path(first), receipt_path(second)
    first_ack = first_receipt.with_name(first_receipt.name + ".first.ack")
    second_ack = second_receipt.with_name(second_receipt.name + ".second.ack")
    os.replace(first_receipt, first_ack)
    os.replace(second_receipt, second_ack)
    original_link = archive_catalog_recovery.os.link

    def fail_first_link(source, destination):
        if source == first_ack:
            raise PermissionError("synthetic readonly first ACK")
        return original_link(source, destination)

    monkeypatch.setattr(archive_catalog_recovery.os, "link", fail_first_link)
    restored = await archive_catalog_recovery.restore_acknowledgements([first_ack, second_ack])
    assert restored == [second_receipt]
    assert first_ack.exists() and not first_receipt.exists()
    assert second_receipt.exists() and not second_ack.exists()


async def test_ack_delete_failure_keeps_claimed_evidence_and_does_not_block_later_ack(tmp_path, monkeypatch):
    """已链接 pending 后 ACK 删除失败，仍保留 ACK 且继续恢复后续项。"""
    first, _ = published(tmp_path, "delete-first")
    second, _ = published(tmp_path, "delete-second")
    first_receipt, second_receipt = receipt_path(first), receipt_path(second)
    first_ack = first_receipt.with_name(first_receipt.name + ".first.ack")
    second_ack = second_receipt.with_name(second_receipt.name + ".second.ack")
    os.replace(first_receipt, first_ack)
    os.replace(second_receipt, second_ack)
    original_unlink = Path.unlink

    def fail_first_unlink(path, *args, **kwargs):
        if path == first_ack:
            raise PermissionError("synthetic ACK delete failure")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_first_unlink)
    restored = await archive_catalog_recovery.restore_acknowledgements([first_ack, second_ack])
    assert restored == [first_receipt, second_receipt]
    assert first_ack.exists() and first_receipt.exists()
    assert second_receipt.exists() and not second_ack.exists()


async def test_acknowledge_failure_does_not_report_catalog_target_completed(tmp_path, monkeypatch):
    """确认 rename 失败必须保留 pending，并让 reconcile 不把目标从积压指标移除。"""
    target, _ = published(tmp_path)
    receipt = receipt_path(target)
    repo = repository(tmp_path)

    def denied_replace(*_args):
        raise PermissionError("synthetic receipt acknowledge failure")

    monkeypatch.setattr("camera_logs.logs.archive_receipts.os.replace", denied_replace)

    async def register(*_args):
        return None

    completed = await archive_catalog_recovery.reconcile_receipts(repo, [receipt], register)
    assert not completed and receipt.exists()


async def test_full_recovery_is_background_work_and_does_not_hold_the_pump(tmp_path, monkeypatch):
    """全文恢复由有界后台任务执行，单轮 pump 仍能及时返回给 spool 调度。"""
    target, _ = published(tmp_path)
    receipt = receipt_path(target)
    receipt.write_text("{", encoding="utf-8")
    repo = repository(tmp_path)
    started = threading.Event()
    release = threading.Event()
    original = archive_catalog_recovery.verify_stable_archive

    def slow_verify(path, cancelled=None):
        started.set()
        if not release.wait(2):
            raise TimeoutError("测试未释放后台归档恢复")
        return original(path)

    monkeypatch.setattr(archive_catalog_recovery, "verify_stable_archive", slow_verify)
    try:
        await asyncio.wait_for(archive_catalog_recovery.reconcile_receipts(repo, [receipt], lambda *_: None), .2)
        assert await asyncio.to_thread(started.wait, .2)
    finally:
        release.set()
    await _settle(tmp_path)


def test_full_recovery_rejects_truncated_gzip_trailer(tmp_path):
    """tar 成员读取完成不等于 gzip 校验完成，截断 trailer 必须保持受阻。"""
    target, _ = published(tmp_path)
    # 旧版 metadata 没有压缩字节证据时，仍须实际读到 gzip trailer 而非只凭成员结束。
    metadata = target.with_name(target.name + '.metadata.json')
    document = json.loads(metadata.read_text(encoding='utf-8'))
    document.pop('archiveSha256')
    document.pop('archiveBytes')
    metadata.write_text(json.dumps(document), encoding='utf-8')
    target.write_bytes(target.read_bytes()[:-8])
    with pytest.raises(ArchiveIntegrityError, match="cannot be fully verified"):
        verify_stable_archive(target)


def test_full_recovery_rejects_metadata_member_with_unusable_identity(tmp_path):
    """键齐全但没有可登记身份的 metadata 不能被当成普通数据库重试。"""
    target, _ = published(tmp_path)
    metadata = target.with_name(target.name + ".metadata.json")
    document = json.loads(metadata.read_text(encoding="utf-8"))
    document["members"][0]["hourStart"] = "not-an-iso-hour"
    metadata.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises((ArchiveIntegrityError, MetadataCorruptError)):
        verify_stable_archive(target)


def test_recovery_rejects_mismatched_public_compressed_byte_proof(tmp_path):
    """恢复不得接受指向不同公开 tar 大小的 metadata 下载凭据。"""
    target, _ = published(tmp_path)
    metadata = target.with_name(target.name + '.metadata.json')
    document = json.loads(metadata.read_text(encoding='utf-8'))
    document['archiveBytes'] += 1
    metadata.write_text(json.dumps(document), encoding='utf-8')

    with pytest.raises(ArchiveIntegrityError, match='compressed-byte proof'):
        verify_stable_archive(target)


async def test_shutdown_cancels_verification_without_ack_and_restart_can_retry(tmp_path, monkeypatch):
    """退出取消必须等待读取线程结束，不能确认未校验收据或遗留占槽。"""
    target, _ = published(tmp_path)
    receipt = receipt_path(target)
    receipt.write_text('{')
    started = threading.Event()
    finished = threading.Event()
    original = archive_catalog_recovery.verify_stable_archive
    repo = repository(tmp_path)

    def interrupted(_target, cancelled):
        started.set()
        try:
            if not cancelled.wait(5):
                raise AssertionError('未收到恢复校验的取消信号')
            raise InterruptedError('injected cancellation')
        finally:
            finished.set()

    async def register(*_):
        return None

    monkeypatch.setattr(archive_catalog_recovery, 'verify_stable_archive', interrupted)
    await archive_catalog_recovery.reconcile_receipts(repo, [receipt], register)
    assert await asyncio.to_thread(started.wait, 2)
    await asyncio.wait_for(archive_catalog_recovery.shutdown_reconciler(tmp_path), 2)
    assert finished.is_set() and receipt.exists()
    assert not archive_catalog_recovery._inflight.get(str(tmp_path.resolve()))
    monkeypatch.setattr(archive_catalog_recovery, 'verify_stable_archive', original)
    await archive_catalog_recovery.reconcile_receipts(repo, [receipt], register)
    await _settle(tmp_path)
    assert await archive_catalog_recovery.reconcile_receipts(repo, [receipt], register) == {target.resolve()}
    assert not receipt.exists()
