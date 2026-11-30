"""损坏封存清单保留原文、有界重试且不阻塞后续正常小时。"""

import json

from camera_logs.logs import maintenance
from camera_logs.logs.archive_spool import persist
from camera_logs.node.performance_runtime import archive_snapshot
from test_maintenance import repository


async def test_corrupt_spool_is_bounded_visible_and_recovers_on_replacement(tmp_path, monkeypatch, caplog):
    raw = tmp_path / 'preserved.log'
    raw.write_bytes(b'precious original log\n')
    broken = tmp_path / 'bad.tar.gz.pending.1.json'
    broken.write_text('{')
    good = persist(tmp_path / 'good.tar.gz', [{'logPath': str(raw)}])
    queued = []
    reads = []
    original = maintenance.load_archive_spool

    def read(path):
        reads.append(path)
        return original(path)

    monkeypatch.setattr(maintenance, 'load_archive_spool', read)
    monkeypatch.setattr(maintenance, 'schedule_pending_archive', lambda path, **_: queued.append(path))
    repo = repository(tmp_path)
    await maintenance.pump_pending_archives(repo)
    await maintenance.pump_pending_archives(repo)
    assert reads.count(broken) == 1
    assert queued.count(good) == 2
    assert broken.read_text() == '{' and raw.read_bytes() == b'precious original log\n'
    assert archive_snapshot()['recoveryBlockedJobs'] == 1
    broken.write_text(json.dumps({'target': str(tmp_path / 'bad.tar.gz'), 'segments': [{'logPath': str(raw)}]}))
    await maintenance.pump_pending_archives(repo)
    assert broken in queued
    assert archive_snapshot().get('recoveryBlockedJobs', 0) == 0


async def test_corrupt_pending_journal_never_occupies_compression_slot(tmp_path, monkeypatch):
    pending = tmp_path / 'hour.tar.gz.pending.json'
    pending.write_text('{')
    calls = []
    monkeypatch.setattr(maintenance, 'schedule_recovery_archive', lambda path: calls.append(path))
    await maintenance.pump_pending_archives(repository(tmp_path))
    assert not calls
    assert pending.read_text() == '{'
    assert archive_snapshot()['recoveryBlockedJobs'] == 1


async def test_pump_restores_ack_left_by_process_exit(tmp_path):
    """确认动作中断后仅剩ACK时，新扫描仍会补登记并结束待办。"""
    from camera_logs.logs.archive_receipts import receipt_path
    from test_archive_receipts import published

    target, _ = published(tmp_path)
    receipt = receipt_path(target)
    claimed = receipt.with_name(receipt.name + '.' + 'a' * 32 + '.ack')
    receipt.replace(claimed)
    before = target.read_bytes()
    repo = repository(tmp_path)
    await maintenance.pump_pending_archives(repo)
    assert await repo.db.files.count_documents({'status': 'READY'}) == 1
    assert not receipt.exists() and not claimed.exists()
    assert target.read_bytes() == before
    assert archive_snapshot()['diskPendingJobs'] == 0


async def test_manifest_and_receipt_failure_for_same_hour_count_once(tmp_path, monkeypatch):
    """一个小时两种恢复材料同时损坏，不应吞掉另一个正常小时的排队数。"""
    from camera_logs.logs import archive_catalog_recovery

    target = tmp_path / 'broken.tar.gz'
    target.with_name(target.name + '.pending.json').write_text('{')
    target.with_name(target.name + '.catalog.pending.json').write_text('{')
    persist(tmp_path / 'good.tar.gz', [{'logPath': str(tmp_path / 'source.log')}])

    async def no_receipts(*_):
        return set()

    monkeypatch.setattr(archive_catalog_recovery, 'reconcile_receipts', no_receipts)
    monkeypatch.setattr(archive_catalog_recovery, 'recovery_blocked_targets', lambda *_: {target: 'METADATA_CORRUPT'})
    monkeypatch.setattr(maintenance, 'schedule_pending_archive', lambda *_args, **_kwargs: None)
    await maintenance.pump_pending_archives(repository(tmp_path))
    snapshot = archive_snapshot()
    assert snapshot['diskPendingJobs'] == 2
    assert snapshot['recoveryBlockedJobs'] == 1
    assert snapshot['waitingJobs'] == 1


async def test_unrestorable_ack_remains_visible_without_blocking_other_hour(tmp_path, monkeypatch):
    """唯一ACK链接失败不能从看板消失，且其它正常小时仍能完成目录登记。"""
    from camera_logs.logs import archive_catalog_recovery
    from camera_logs.logs.archive_receipts import receipt_path
    from test_archive_receipts import published

    bad, _ = published(tmp_path, 'bad')
    good, _ = published(tmp_path, 'good')
    receipt = receipt_path(bad)
    claimed = receipt.with_name(receipt.name + '.' + 'b' * 32 + '.ack')
    receipt.replace(claimed)
    original = archive_catalog_recovery.os.link

    def link(source, destination):
        if source == claimed:
            raise PermissionError('injected acknowledgement failure')
        return original(source, destination)

    monkeypatch.setattr(archive_catalog_recovery.os, 'link', link)
    repo = repository(tmp_path)
    await maintenance.pump_pending_archives(repo)
    assert claimed.exists() and not receipt.exists()
    assert await repo.db.files.count_documents({'path': str(good), 'status': 'READY'}) == 1
    assert archive_snapshot()['recoveryBlockedJobs'] == 1
    assert archive_snapshot()['diskPendingJobs'] == 1
