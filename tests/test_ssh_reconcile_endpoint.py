"""验证从机实际 SSH 端口与任务配置端口不同时仍精确回收原端点。"""

import pytest
from camera_logs.collection.ssh_admission import (
    SshAdmission,
    SshSlotUncertain,
    normalize_ssh_endpoint,
    reconcile_confirmed_closed_slot,
    reconcile_preconnect_uncertain_slot,
)
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient


@pytest.mark.parametrize("address", ["192.0.2.91", "2001:db8::91"])
@pytest.mark.parametrize("preconnect", [False, True])
async def test_reconcile_uses_actual_admission_endpoint_not_task_config(tmp_path, address, preconnect):
    repo = Repository(AsyncMongoMockClient().db, Settings(
        _env_file=None, encryption_key=Fernet.generate_key().decode(), log_root=tmp_path,
    ))
    await repo.initialize()
    task = {"id": "slave", "runId": "run", "generation": 2, "nodeId": "node", "ip": address, "port": 22}
    actual = task | {"port": 18080}
    own = SshAdmission(repo, actual)
    token = await own.acquire()
    other = SshAdmission(repo, actual | {"id": "other", "runId": "other-run"})
    other_token = await other.acquire()
    host = SshAdmission(repo, task)
    host_token = await host.acquire()
    uncertainty = SshSlotUncertain(normalize_ssh_endpoint(address, 18080), token,
                                   admission_epoch=0, preconnect=preconnect, release_confirmed=not preconnect)
    reconcile = reconcile_preconnect_uncertain_slot if preconnect else reconcile_confirmed_closed_slot
    await reconcile(repo, task, uncertainty)
    await reconcile(repo, task, uncertainty)
    actual_record = await repo.db.ssh_connection_slots.find_one({"_id": own.endpoint})
    host_record = await repo.db.ssh_connection_slots.find_one({"_id": host.endpoint})
    assert [claim["token"] for claim in actual_record["claims"]] == [other_token]
    assert [claim["token"] for claim in host_record["claims"]] == [host_token]


async def test_reconcile_rejects_foreign_endpoint_before_mutation(tmp_path):
    repo = Repository(AsyncMongoMockClient().db, Settings(
        _env_file=None, encryption_key=Fernet.generate_key().decode(), log_root=tmp_path,
    ))
    task = {"id": "slave", "runId": "run", "generation": 2, "nodeId": "node", "ip": "192.0.2.91", "port": 22}
    with pytest.raises(ValueError):
        await reconcile_confirmed_closed_slot(repo, task, SshSlotUncertain(
            "192.0.2.92:18080", "token", release_confirmed=True,
        ))
    assert await repo.db.ssh_connection_slots.count_documents({}) == 0
