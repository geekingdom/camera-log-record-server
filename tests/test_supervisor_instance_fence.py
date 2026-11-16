"""监督器恢复必须围栏旧实例，不能把旧 token 应用于已接班的 Worker。"""

import pytest
from camera_logs.common import audited_mutations
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from camera_logs.node.deployment_recovery import (
    complete_deployment_recovery,
    prepare_deployment_recovery,
)
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient


async def _transactionless(_repo, callback):
    """MongoMock 无事务实现；单元测试保留回调内所有精确 CAS。"""
    return await callback(None)


async def _repository(tmp_path):
    settings = Settings(
        _env_file=None,
        encryption_key=Fernet.generate_key().decode(),
        log_root=tmp_path,
        node_id="fenced-node",
    )
    repository = Repository(AsyncMongoMockClient().db, settings)
    await repository.initialize()
    return repository


async def _insert_owned_state(repository, *, owner):
    """构造同一节点上的完整运行、文件和端点锁，验证恢复不会误伤接班者。"""
    await repository.db.nodes.insert_one({"id": "fenced-node", "workerInstanceId": owner})
    await repository.db.tasks.insert_one(
        {
            "id": "task-new",
            "runId": "run-new",
            "nodeId": "fenced-node",
            "generation": 8,
            "sessionId": "session-new",
            "desiredState": "RUNNING",
            "status": "COLLECTING",
            "controlClaimVersion": 3,
            "controlOperationId": "new-control",
        }
    )
    await repository.db.runs.insert_one(
        {
            "id": "run-new",
            "taskId": "task-new",
            "nodeId": "fenced-node",
            "generation": 8,
            "sessionId": "session-new",
        }
    )
    await repository.db.files.insert_one(
        {
            "id": "file-new",
            "taskId": "task-new",
            "runId": "run-new",
            "nodeId": "fenced-node",
            "sessionId": "session-new",
            "status": "OPEN",
            "path": str(repository.settings.log_root / "new.log"),
        }
    )
    await repository.db.endpoint_locks.insert_one(
        {"taskId": "task-new", "runId": "run-new", "endpoint": "192.0.2.88:22"}
    )


@pytest.mark.asyncio
async def test_expected_old_instance_cannot_prepare_or_complete_successor_state(tmp_path, monkeypatch):
    """旧父在 read 与 prepare 间失权时，不能给接班任务写 token 或释放其锁。"""
    repository = await _repository(tmp_path)
    await _insert_owned_state(repository, owner="successor-instance")
    monkeypatch.setattr(audited_mutations, "mutation_transaction", _transactionless)

    before_task = await repository.db.tasks.find_one({"id": "task-new"})
    before_run = await repository.db.runs.find_one({"id": "run-new"})
    before_file = await repository.db.files.find_one({"id": "file-new"})

    with pytest.raises(RuntimeError, match="实例"):
        await prepare_deployment_recovery(
            repository,
            "fenced-node",
            token="a" * 32,
            expected_instance="old-instance",
        )
    assert await repository.db.tasks.find_one({"id": "task-new"}) == before_task
    assert await repository.db.runs.find_one({"id": "run-new"}) == before_run
    assert await repository.db.files.find_one({"id": "file-new"}) == before_file

    # 模拟旧 prepare 已标记运行、随后恰在 complete 前被接班实例取得节点围栏。
    marker = {
        "token": "a" * 32,
        "nodeId": "fenced-node",
        "id": "task-new",
        "taskId": "task-new",
        "runId": "run-new",
        "generation": 8,
        "sessionId": "session-new",
        "desiredState": "RUNNING",
        "controlClaimVersion": 3,
        "controlOperationId": "new-control",
    }
    await repository.db.tasks.update_one({"id": "task-new"}, {"$set": {"deploymentRecovery": marker}})
    await repository.db.runs.update_one({"id": "run-new"}, {"$set": {"deploymentRecovery": marker}})
    await repository.db.files.update_one({"id": "file-new"}, {"$set": {"deploymentRecovery": marker}})
    before_complete_task = await repository.db.tasks.find_one({"id": "task-new"})
    before_complete_run = await repository.db.runs.find_one({"id": "run-new"})
    before_complete_file = await repository.db.files.find_one({"id": "file-new"})

    with pytest.raises(RuntimeError, match="实例"):
        await complete_deployment_recovery(
            repository,
            "fenced-node",
            "a" * 32,
            expected_instance="old-instance",
        )

    assert await repository.db.tasks.find_one({"id": "task-new"}) == before_complete_task
    assert await repository.db.runs.find_one({"id": "run-new"}) == before_complete_run
    assert await repository.db.files.find_one({"id": "file-new"}) == before_complete_file
    assert await repository.db.endpoint_locks.find_one({"taskId": "task-new", "runId": "run-new"})


@pytest.mark.asyncio
async def test_expected_old_instance_keeps_normal_prepare_complete_recovery(tmp_path, monkeypatch):
    """围栏匹配时仍完成旧运行证明并仅释放该旧 owner。"""
    repository = await _repository(tmp_path)
    await _insert_owned_state(repository, owner="old-instance")
    monkeypatch.setattr(audited_mutations, "mutation_transaction", _transactionless)

    prepared = await prepare_deployment_recovery(
        repository,
        "fenced-node",
        token="b" * 32,
        expected_instance="old-instance",
    )
    completed = await complete_deployment_recovery(
        repository,
        "fenced-node",
        "b" * 32,
        expected_instance="old-instance",
    )

    assert prepared["prepared"] == 1
    assert completed["proved"] == completed["released"] == 1
    task = await repository.db.tasks.find_one({"id": "task-new"})
    run = await repository.db.runs.find_one({"id": "run-new"})
    assert task["nodeId"] is None and task["status"] == "STOPPED"
    assert run["deploymentClosedProof"]["token"] == "b" * 32
    assert await repository.db.endpoint_locks.find_one({"taskId": "task-new"}) is None
