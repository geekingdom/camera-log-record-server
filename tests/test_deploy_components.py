"""独立部署组件的配置预检与 Compose 展开测试，不创建 Docker 容器或卷。"""

import base64
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "scripts"))
spec = importlib.util.spec_from_file_location("deploy_component", root / "scripts" / "deploy_component.py")
component = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(component)

verifier_spec = importlib.util.spec_from_file_location(
    "verify_component_deployment", root / "scripts" / "verify_component_deployment.py"
)
verifier = importlib.util.module_from_spec(verifier_spec)
assert verifier_spec and verifier_spec.loader
verifier_spec.loader.exec_module(verifier)


def _key():
    """生成部署预检所需但不含真实环境凭据的有效 Fernet 密钥。"""
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()


def _services(component_name, values, *, directories=("/srv/one", "/srv/two", "/srv/three")):
    """构造与 Compose JSON 相同的最小服务投影，隔离验证输入而不解析 YAML。"""
    target = {"frontend": "frontend", "backend": "api", "worker": "worker", "database": "mongo1"}[component_name]
    services = {target: {"environment": values, "volumes": []}}
    if component_name == "database":
        services = {
            f"mongo{index}": {"environment": {"MONGO_PORT": str(27116 + index), "DATABASE_HOST": "127.0.0.1",
                                                 "MONGO_INITDB_ROOT_USERNAME": "camera_admin",
                                                 "MONGO_INITDB_ROOT_PASSWORD": "temporary"},
                               "volumes": [{"type": "bind", "source": directory, "target": "/data/db"}]}
            for index, directory in enumerate(directories, 1)
        }
        services["key-init"] = {"environment": {"MONGO_REPLICA_KEY": base64.b64encode(b"component-test-key").decode()}}
    return {"services": services}


def _runtime_values():
    """返回后端和采集节点必须共享的一组非生产测试凭据。"""
    return {"MONGO_URI": "mongodb://camera_admin:encoded@127.0.0.1:27117,127.0.0.1:27118,127.0.0.1:27119/camera_logs?replicaSet=rs0",
            "ENCRYPTION_KEY": _key(), "BOOTSTRAP_TOKEN": "bootstrap", "INTERNAL_TOKEN": "internal"}


@pytest.mark.parametrize("name,values", [
    ("frontend", {"BACKEND_UPSTREAM": "http://172.17.0.1:18000"}),
    ("backend", _runtime_values() | {"API_PORT": "18000"}),
    ("worker", _runtime_values() | {"NODE_ID": "component-test", "NODE_URL": "http://127.0.0.1:18001", "NODE_PORT": "18001"}),
    ("database", {}),
])
def test_component_validation_accepts_complete_isolated_configuration(name, values):
    """每个独立组件仅在它自身的完整配置满足时通过预检。"""
    resolved = component.validate(name, _services(name, values))
    if name == "database":
        assert resolved["MONGO_PORT"] == "27117" and resolved["DATABASE_HOST"] == "127.0.0.1"
    else:
        assert resolved == values


@pytest.mark.parametrize("name,values", [
    ("frontend", {"BACKEND_UPSTREAM": "http://user:password@host:18000/path"}),
    ("backend", _runtime_values() | {"MONGO_URI": "https://not-mongodb"}),
    ("worker", _runtime_values() | {"NODE_ID": "node", "NODE_URL": "https://host/path", "NODE_PORT": "18001"}),
])
def test_component_validation_rejects_unsafe_or_wrong_upstream_values(name, values):
    """前端代理和节点公布地址不能接受路径、凭据或非 MongoDB 连接串。"""
    with pytest.raises(ValueError):
        component.validate(name, _services(name, values))


def test_database_validation_requires_distinct_safe_data_directories_and_ports():
    """三成员数据库不可复用目录或端口，也不能把根目录作为数据目录。"""
    with pytest.raises(ValueError, match="不同"):
        component.validate("database", _services("database", {}, directories=("/srv/one", "/srv/one", "/srv/three")))
    unsafe = _services("database", {}, directories=("/", "/srv/two", "/srv/three"))
    with pytest.raises(ValueError, match="非根目录"):
        component.validate("database", unsafe)
    duplicate_port = _services("database", {})
    duplicate_port["services"]["mongo2"]["environment"]["MONGO_PORT"] = "27117"
    with pytest.raises(ValueError, match="互不相同"):
        component.validate("database", duplicate_port)


def test_database_compose_prepares_each_empty_volume_off_host_network_before_member_start():
    """首次认证必须在隔离网络完成，host 网络成员只在对应作业成功后才可启动。"""
    source = (root / "deploy" / "database.yml").read_text(encoding="utf-8")
    headers = list(re.finditer(r"^  ([A-Za-z0-9-]+):$", source, re.MULTILINE))
    blocks = {
        header.group(1): source[header.end():headers[position + 1].start() if position + 1 < len(headers) else len(source)]
        for position, header in enumerate(headers)
    }
    for index in (1, 2, 3):
        job = f"mongo{index}-user-init"
        assert "network_mode: host" not in blocks[job]
        assert f'"${{MONGO_DATA_{index}:-mongo{index}-data}}:/data/db"' in blocks[job]
        assert f"{job}: {{condition: service_completed_successfully}}" in blocks[f"mongo{index}"]


def test_database_user_initializer_skips_nonempty_volumes_before_starting_mongod_and_hides_password():
    """重复部署不能抢占活动数据锁，凭据也不能出现在 Shell 输出或命令参数中。"""
    source = (root / "deploy" / "mongo-host-user-init.sh").read_text(encoding="utf-8")
    skip = source.index("find /data/db")
    start = source.index("gosu mongodb mongod")
    assert skip < start
    assert "process.env.MONGO_INITDB_ROOT_PASSWORD" in source
    assert "echo \"$MONGO_INITDB_ROOT_PASSWORD\"" not in source
    assert "--password" not in source


def test_database_health_requires_all_one_shot_jobs_to_exit_successfully(monkeypatch):
    """预初始化或副本集初始化缺失、失败时，独立部署不可误报健康。"""
    calls = []

    def fake_run(command, deadline, **_kwargs):
        calls.append(command)
        if command[-2:] == ["-q", "mongo2-user-init"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        return subprocess.CompletedProcess(command, 0, "container-id\n", "")

    monkeypatch.setattr(component, "_run", fake_run)
    assert not component.completed_successfully(["docker", "compose"], "mongo2-user-init", time.monotonic() + 1)
    assert not any(command[:2] == ["docker", "inspect"] for command in calls)


def test_worker_deploy_proves_old_container_stop_before_completing_recovery(monkeypatch):
    """新协议必须绑定精确旧实例，并按完整容器 ID 停止后才 finalize。"""
    calls = []

    full_id = "a" * 64

    def fake_run(command, _deadline, **_kwargs):
        calls.append(command)
        if command[-3:] == ["ps", "-q", "worker"]:
            return subprocess.CompletedProcess(command, 0, "old-worker\n", "")
        if command[:2] == ["docker", "inspect"] and command[3] == "{{.Id}} {{.State.StartedAt}}":
            return subprocess.CompletedProcess(command, 0, full_id + " 2026-11-30T00:00:00Z\n", "")
        if command[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(command, 0, "false\n", "")
        if command[:3] == ["docker", "exec", full_id]:
            return subprocess.CompletedProcess(command, 0, '{"ready": true, "instanceId": "old-instance"}\n', "")
        if "camera_logs.node.deployment_recovery" in command:
            phase = command[command.index("camera_logs.node.deployment_recovery") + 1]
            token = "a" * 32
            payload = ({"token": token, "nodeId": "node", "expectedInstance": "old-instance", "prepared": 1}
                       if phase == "begin" else {"token": token, "proved": 1})
            return subprocess.CompletedProcess(command, 0, json.dumps(payload) + "\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(component, "_run", fake_run)
    monkeypatch.setattr(component.secrets, "token_hex", lambda _size: "a" * 32)
    result = component.deploy_worker_with_recovery(["docker", "compose"], 10)

    begin = next(index for index, command in enumerate(calls)
                 if "camera_logs.node.deployment_recovery" in command and "begin" in command)
    stop = next(index for index, command in enumerate(calls) if command[:3] == ["docker", "stop", "--time"])
    inspect = next(index for index, command in enumerate(calls)
                   if index > stop and command[:2] == ["docker", "inspect"] and command[-1] == full_id)
    finalize = next(index for index, command in enumerate(calls)
                    if "camera_logs.node.deployment_recovery" in command and "finalize" in command)
    start = next(index for index, command in enumerate(calls) if command[-3:] == ["up", "--detach", "worker"])
    assert begin < stop < inspect < finalize < start
    assert calls[stop][-1] == full_id
    assert "--expected-instance" in calls[begin] and "old-instance" in calls[begin]
    assert result["proved"] == 1


def test_worker_recovery_lets_backend_reject_stopped_new_journal_without_durable_begin(monkeypatch, tmp_path):
    """host 落盘前崩溃时仍调用 finalize，由后端 marker 安全拒绝并保留现场。"""
    journal = tmp_path / ".worker-deployment-recovery.json"
    journal.write_text(json.dumps({
        "token": "a" * 32, "container": "a" * 64, "instance": "old-instance",
        "startedAt": "2026-11-30T00:00:00Z", "compose": ["docker", "compose"],
    }))

    def fake_run(command, _deadline, **_kwargs):
        if command[:2] == ["docker", "inspect"] and command[3] == "{{.Id}} {{.State.StartedAt}}":
            return subprocess.CompletedProcess(command, 0, "a" * 64 + " 2026-11-30T00:00:00Z\n", "")
        if command[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(command, 0, "false\n", "")
        if "camera_logs.node.deployment_recovery" in command:
            return subprocess.CompletedProcess(command, 1, "marker missing", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(component, "_run", fake_run)
    with pytest.raises(RuntimeError, match="finalize阶段失败"):
        component.deploy_worker_with_recovery(["docker", "compose"], 10, build=False, journal=journal)
    assert journal.exists()


def test_worker_recovery_begin_and_finalize_receive_full_phase_timeout(monkeypatch):
    """begin/finalize 可超过健康探测十秒，停止仍受120秒宽限期约束。"""
    timeouts = {}
    full_id = "b" * 64

    def fake_run(command, _deadline, **kwargs):
        if command[-3:] == ["ps", "-q", "worker"]:
            return subprocess.CompletedProcess(command, 0, "old-worker\n", "")
        if command[:2] == ["docker", "inspect"] and command[3] == "{{.Id}} {{.State.StartedAt}}":
            return subprocess.CompletedProcess(command, 0, full_id + " 2026-11-30T00:00:00Z\n", "")
        if command[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(command, 0, "false\n", "")
        if command[:3] == ["docker", "exec", full_id]:
            return subprocess.CompletedProcess(command, 0, '{"ready": true, "instanceId": "old-instance"}\n', "")
        if "camera_logs.node.deployment_recovery" in command:
            phase = command[command.index("camera_logs.node.deployment_recovery") + 1]
            timeouts[phase] = kwargs["command_timeout"]
            payload = ({"token": "a" * 32, "nodeId": "node", "expectedInstance": "old-instance"}
                       if phase == "begin" else {"proved": 1})
            return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
        if command[:3] == ["docker", "stop", "--time"]:
            timeouts["stop"] = kwargs["command_timeout"]
        if command[-3:] == ["up", "--detach", "worker"]:
            timeouts["up"] = kwargs["command_timeout"]
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(component, "_run", fake_run)
    monkeypatch.setattr(component.secrets, "token_hex", lambda _size: "a" * 32)
    component.deploy_worker_with_recovery(["docker", "compose"], 240, build=False)

    assert timeouts["begin"] > 10 and timeouts["finalize"] > 10
    assert timeouts["stop"] == 150 and timeouts["up"] > 10


def test_worker_health_deadline_starts_after_build_and_recovery(monkeypatch, tmp_path):
    """构建和受控恢复耗时后，健康检查仍获得完整配置的等待窗口。"""
    observed = []
    clock = iter((0.0, 100.0, 101.0))

    monkeypatch.setattr(component, "_run", lambda command, deadline, **_kwargs: subprocess.CompletedProcess(
        command, 0, json.dumps({"services": {}}) if "config" in command else "", ""))
    monkeypatch.setattr(component, "validate", lambda _component, _config: {"NODE_ID": "node"})
    monkeypatch.setattr(component, "deploy_worker_with_recovery", lambda *_args, **_kwargs: {"proved": 1})
    monkeypatch.setattr(component, "worker_runtime_diagnostic", lambda *_args: "已诊断")
    def service_ready(*args, **_kwargs):
        observed.append(args[-1])
        return True

    monkeypatch.setattr(component, "_service_ready", service_ready)
    monkeypatch.setattr(component, "worker_ready", lambda *_args: True)
    monkeypatch.setattr(component, "time", type("Clock", (), {"monotonic": staticmethod(lambda: next(clock)),
                                                                  "sleep": staticmethod(lambda _seconds: None)}))

    component.deploy("worker", "project", tmp_path / "compose.yml", tmp_path / ".env", 240)

    assert observed == [340.0]


def test_worker_runtime_diagnostic_reads_loaded_collector_signature(monkeypatch):
    """诊断必须在实际运行容器内读取签名，且只报告结果不操作容器。"""
    calls = []

    def fake_run(command, _deadline, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, '{"monitorEnabledKeywordOnly": true}\n', "")

    monkeypatch.setattr(component, "_run", fake_run)

    result = component.worker_runtime_diagnostic(["docker", "compose"], time.monotonic() + 10)

    assert result == "Worker 容器内代码支持 monitor_enabled 关键字回调"
    assert calls[0][-4:-1] == ["worker", "python", "-c"]
    assert "inspect.signature" in calls[0][-1]


def test_worker_runtime_diagnostic_reports_old_or_unavailable_worker_without_stopping_it(monkeypatch):
    """旧代码或诊断命令失败只给出可操作提示，不能改变运行中的采集容器。"""
    calls = []

    def old_signature(command, _deadline, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, '{"monitorEnabledKeywordOnly": false}\n', "")

    monkeypatch.setattr(component, "_run", old_signature)
    assert "旧代码" in component.worker_runtime_diagnostic(["docker", "compose"], time.monotonic() + 10)
    assert not any(command[:3] == ["docker", "stop", "--time"] for command in calls)

    monkeypatch.setattr(component, "_run", lambda command, _deadline, **_kwargs: subprocess.CompletedProcess(command, 1, "", ""))
    assert "无法读取" in component.worker_runtime_diagnostic(["docker", "compose"], time.monotonic() + 10)


def test_worker_deploy_without_running_container_does_not_create_a_closure_proof(monkeypatch):
    """首次安装没有本次部署停止的旧容器，不能据此解除任何旧任务的隔离。"""
    calls = []

    def fake_run(command, _deadline, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(component, "_run", fake_run)
    result = component.deploy_worker_with_recovery(["docker", "compose"], 10)

    assert result == {"prepared": 0, "proved": 0, "released": 0, "reason": "NO_RUNNING_OLD_WORKER"}
    assert not any("camera_logs.node.deployment_recovery" in command for command in calls)


def test_worker_begin_failure_preserves_safe_tail_diagnostic_and_never_stops(monkeypatch):
    """begin 失败需要给出已脱敏尾部证据，且旧容器必须保持运行。"""
    calls = []
    full_id = "c" * 64

    def fake_run(command, _deadline, **_kwargs):
        calls.append(command)
        if command[-3:] == ["ps", "-q", "worker"]:
            return subprocess.CompletedProcess(command, 0, "old-worker\n", "")
        if command[:2] == ["docker", "inspect"] and command[3] == "{{.Id}} {{.State.StartedAt}}":
            return subprocess.CompletedProcess(command, 0, full_id + " 2026-11-30T00:00:00Z\n", "")
        if command[:3] == ["docker", "exec", full_id]:
            return subprocess.CompletedProcess(command, 0, '{"ready": true, "instanceId": "old-instance"}\n', "")
        if "camera_logs.node.deployment_recovery" in command:
            return subprocess.CompletedProcess(command, 1, "x" * 1300 + "mongodb://user:password@mongo/test\n{\"TOKEN\":\"private\"}", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(component, "_run", fake_run)
    with pytest.raises(RuntimeError, match="begin阶段失败 exit=1") as error:
        component.deploy_worker_with_recovery(["docker", "compose"], 10, build=False)

    assert "password" not in str(error.value) and "private" not in str(error.value)
    assert not any(command[:3] == ["docker", "stop", "--time"] for command in calls)


def test_worker_deploy_does_not_start_after_supervisor_journal_changes(monkeypatch):
    """complete 报告新 child 已替换旧 journal 时，停止事实不能授权再次启动。"""
    calls = []
    full_id = "d" * 64

    def fake_run(command, _deadline, **_kwargs):
        calls.append(command)
        if command[-3:] == ["ps", "-q", "worker"]:
            return subprocess.CompletedProcess(command, 0, "old-worker\n", "")
        if command[:2] == ["docker", "inspect"] and command[3] == "{{.Id}} {{.State.StartedAt}}":
            return subprocess.CompletedProcess(command, 0, full_id + " 2026-11-30T00:00:00Z\n", "")
        if command[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(command, 0, "false\n", "")
        if command[:3] == ["docker", "exec", full_id]:
            return subprocess.CompletedProcess(command, 0, '{"ready": true, "instanceId": "old-instance"}\n', "")
        if "camera_logs.node.deployment_recovery" in command:
            phase = command[command.index("camera_logs.node.deployment_recovery") + 1]
            payload = ({"token": "a" * 32, "nodeId": "node", "expectedInstance": "old-instance"}
                       if phase == "begin" else {"supervisorJournalChanged": 1})
            return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(component, "_run", fake_run)
    monkeypatch.setattr(component.secrets, "token_hex", lambda _size: "a" * 32)
    with pytest.raises(RuntimeError, match="journal 已变化"):
        component.deploy_worker_with_recovery(["docker", "compose"], 10, build=False)
    assert not any(command[-3:] == ["up", "--detach", "worker"] for command in calls)


def test_deployment_diagnostic_redacts_quoted_prefixed_json_and_mongo_credentials_before_tail_cut():
    """诊断尾部不能泄漏带空格引号值、前缀密钥、JSON 密钥或 Mongo URI 凭据。"""
    secrets = ("two words", "api-secret", "debug-secret", "json-secret", "mongo-password")
    result = subprocess.CompletedProcess(
        ["docker"], 1,
        'password="two words" API_KEY=api-secret '
        'DEBUG_SECRET=debug-secret {"token":"json-secret"} '
        "mongodb://user:mongo-password@mongo.example/camera_logs?replicaSet=rs0",
        "",
    )

    diagnostic = component._diagnostic(result)

    assert all(secret not in diagnostic for secret in secrets)
    assert "<redacted>" in diagnostic and "<redacted-mongo-uri>" in diagnostic
    tail_result = subprocess.CompletedProcess(["docker"], 1, 'password="two words"' + "x" * 1190, "")
    tail_diagnostic = component._diagnostic(tail_result)
    assert "words\"" not in tail_diagnostic and len(tail_diagnostic) <= 1200


def test_recovery_failure_reports_json_reason_counts_without_token(monkeypatch):
    """后端拒绝 finalize 时保留逐项计数，不能把 token 混入部署错误。"""
    failure = subprocess.CompletedProcess(
        ["docker"], 1, '{"token":"private", "missingRun":2, "ownerChanged":1}', "",
    )
    monkeypatch.setattr(component, "_run", lambda *_args, **_kwargs: failure)

    with pytest.raises(RuntimeError, match='"missingRun": 2') as error:
        component._recovery_result(["docker", "compose"], "finalize", time.monotonic() + 5,
                                   token="a" * 32, expected_instance="old")

    assert "private" not in str(error.value)


def test_worker_deploy_replays_journal_only_after_inspect_confirms_stopped(monkeypatch, tmp_path):
    """停止后 complete 暂失败，下一次只能凭同项目 journal 和 Docker 停止事实重放。"""
    journal = tmp_path / ".worker-deployment-recovery.json"
    journal.write_text(json.dumps({"token": "a" * 32, "container": "old", "compose": ["docker", "compose"]}))
    calls = []

    def fake_run(command, _deadline, **_kwargs):
        calls.append(command)
        if command[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(command, 0, "exited\n", "")
        if "camera_logs.node.deployment_recovery" in command:
            return subprocess.CompletedProcess(command, 0, json.dumps({"token": "a" * 32, "proved": 1}) + "\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(component, "_run", fake_run)
    assert component.deploy_worker_with_recovery(["docker", "compose"], 10, journal=journal)["proved"] == 1
    assert not journal.exists() and any(command[-3] == "complete" for command in calls)


def test_worker_deploy_replay_does_not_start_after_supervisor_journal_changes(monkeypatch, tmp_path):
    """中断后的 complete 重放也必须保留替换后的 child journal 并停止部署。"""
    journal = tmp_path / ".worker-deployment-recovery.json"
    journal.write_text(json.dumps({"token": "a" * 32, "container": "old", "compose": ["docker", "compose"]}))
    calls = []

    def fake_run(command, _deadline, **_kwargs):
        calls.append(command)
        if command[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(command, 0, "exited\n", "")
        if "camera_logs.node.deployment_recovery" in command:
            return subprocess.CompletedProcess(command, 0, json.dumps({"supervisorJournalChanged": 1}), "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(component, "_run", fake_run)
    with pytest.raises(RuntimeError, match="journal 已变化"):
        component.deploy_worker_with_recovery(["docker", "compose"], 10, build=False, journal=journal)
    assert journal.exists()
    assert not any(command[-3:] == ["up", "--detach", "worker"] for command in calls)


def test_worker_deploy_rejects_foreign_or_unconfirmed_journal(monkeypatch, tmp_path):
    """错误项目记录或 inspect 失败均不能绕过尚未完成的关闭证明启动新 Worker。"""
    journal = tmp_path / ".worker-deployment-recovery.json"
    journal.write_text(json.dumps({"token": "a" * 32, "container": "old", "compose": ["other"]}))
    monkeypatch.setattr(component, "_run", lambda command, deadline, **_kwargs: subprocess.CompletedProcess(command, 0, "", ""))
    with pytest.raises(RuntimeError, match="不属于"):
        component.deploy_worker_with_recovery(["docker", "compose"], 10, journal=journal)
    journal.write_text(json.dumps({"token": "a" * 32, "container": "old", "compose": ["docker", "compose"]}))
    monkeypatch.setattr(component, "_run", lambda command, deadline, **_kwargs: subprocess.CompletedProcess(
        command, 1 if command[:2] == ["docker", "inspect"] else 0, "", ""))
    with pytest.raises(RuntimeError, match="无法确认"):
        component.deploy_worker_with_recovery(["docker", "compose"], 10, build=False, journal=journal)


def test_backend_and_worker_require_the_same_shared_credentials():
    """独立 Worker 不生成自身密钥，测试配置显式复用后端的数据库和三项认证材料。"""
    shared = _runtime_values()
    backend = component.validate("backend", _services("backend", shared | {"API_PORT": "18000"}))
    worker = component.validate("worker", _services("worker", shared | {
        "NODE_ID": "component-test", "NODE_URL": "http://127.0.0.1:18001", "NODE_PORT": "18001",
    }))
    assert {key: backend[key] for key in shared} == {key: worker[key] for key in shared}


def test_component_wrappers_delegate_to_only_their_own_component():
    """四个入口必须固定组件参数；验证器据此使用不同随机 Compose 项目名避免服务碰撞。"""
    for name in ("database", "backend", "worker", "frontend"):
        script = (root / f"deploy-{name}.sh").read_text(encoding="utf-8")
        assert f'--component {name}' in script
    verifier_source = (root / "scripts" / "verify_component_deployment.py").read_text(encoding="utf-8")
    assert 'project_base = f"camera-components-{identity}"' in verifier_source
    assert 'projects = {name: f"{project_base}-{name}" for name in COMPONENTS}' in verifier_source
    assert "deploy_component(name, project_base" in verifier_source


def test_verifier_passes_the_same_temporary_environment_to_wrappers_and_compose(monkeypatch, tmp_path):
    """直接 Compose 重启和正式入口启动都必须向 YAML 的 env_file 注入同一临时文件。"""
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "", "")

    environment = tmp_path / ".backend.env"
    environment.write_text("API_PORT=18000\n", encoding="utf-8")
    monkeypatch.setattr(verifier.subprocess, "run", fake_run)
    verifier.deploy_component("backend", "component-test", environment, 1)
    verifier.restart_component("component-test-backend", "backend", environment)

    wrapper_call, compose_call = calls
    assert wrapper_call[1]["env"]["COMPOSE_PROJECT_NAME"] == "component-test"
    assert wrapper_call[1]["env"]["DEPLOY_ENV_FILE"] == str(environment)
    assert compose_call[0][:2] == ["docker", "compose"]
    assert compose_call[1]["env"]["DEPLOY_ENV_FILE"] == str(environment)


def test_verifier_worker_restart_probe_checks_local_health_and_mongo_heartbeat(monkeypatch, tmp_path):
    """重启后的独立节点必须在自身容器中同时证明 HTTP 健康和最新 MongoDB 心跳。"""
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "", "")

    environment = tmp_path / ".worker.env"
    environment.write_text("NODE_PORT=18001\n", encoding="utf-8")
    monkeypatch.setattr(verifier.subprocess, "run", fake_run)

    assert verifier.worker_ready("component-test-worker", environment, deadline=time.monotonic() + 1)

    command, kwargs = calls[0]
    assert command[:2] == ["docker", "compose"]
    assert "--project-name" in command and command[command.index("--project-name") + 1] == "component-test-worker"
    assert command[-6:-1] == ["exec", "-T", "worker", "python", "-c"]
    assert 'nodes.find_one({"id": settings.node_id})' in command[-1]
    assert '"/health"' in command[-1]
    assert kwargs["env"]["DEPLOY_ENV_FILE"] == str(environment)


def test_failed_component_deploy_keeps_diagnostic_without_echoing_secret(monkeypatch, tmp_path):
    """部署前失败也应保留故障类别，stderr 中临时凭据必须先脱敏。"""
    env_file = tmp_path / ".database.env"
    env_file.write_text("MONGO_ROOT_PASSWORD=private-component-password\n", encoding="utf-8")
    monkeypatch.setattr(verifier.subprocess, "run", lambda command, **kwargs: subprocess.CompletedProcess(
        command, 1, "", "toomanyrequests: registry rate limit; private-component-password"))
    monkeypatch.setattr(verifier, "component_states", lambda _project: "未发现容器")
    with pytest.raises(RuntimeError) as caught:
        verifier.deploy_component("database", "test-project", env_file, 1,
                                  secret_values=("private-component-password",))
    message = str(caught.value)
    assert "Registry 限流" in message and "未发现容器" in message
    assert "private-component-password" not in message


def test_verifier_cleanup_checks_labeled_objects_and_removes_root_owned_bind_content(monkeypatch, tmp_path):
    """清理只检查随机项目 label，并用一次性容器清空可能由 Mongo 创建的挂载内容。"""
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "", "")

    environment = tmp_path / ".database.env"
    environment.write_text("MONGO_PORT_1=27117\n", encoding="utf-8")
    data_root = Path(tempfile.mkdtemp(prefix="camera-component-deploy-"))
    (data_root / "mongo1").mkdir()
    (data_root / "mongo1" / "state").write_text("temporary", encoding="utf-8")
    monkeypatch.setattr(verifier.subprocess, "run", fake_run)

    verifier.cleanup({"database": "component-test-database"}, {"database": environment}, data_root)

    commands = [command for command, _ in calls]
    assert any(command[:2] == ["docker", "compose"] and command[-3:] == ["down", "--volumes", "--remove-orphans"]
               for command in commands)
    assert ["docker", "ps", "--all", "--quiet", "--filter",
            "label=com.docker.compose.project=component-test-database"] in commands
    assert ["docker", "volume", "ls", "--quiet", "--filter",
            "label=com.docker.compose.project=component-test-database"] in commands
    assert any(command[:3] == ["docker", "run", "--rm"] and "alpine:3.21" in command for command in commands)
    assert not data_root.exists()


def _component_deployment_copy(tmp_path):
    """复制独立入口所需的最小文件集，让项目名规则在真实 Bash 进程中执行。"""
    app = tmp_path / "component-app"
    (app / "deploy").mkdir(parents=True)
    (app / "scripts").mkdir()
    shutil.copy2(root / "deploy.sh", app / "deploy.sh")
    for name in ("configure_nfs_export.py", "deploy_env.py", "deploy_docker.sh", "deploy_work_directories.py"):
        shutil.copy2(root / "scripts" / name, app / "scripts" / name)
    for name in ("backend.yml", "worker.yml", "database.yml", "frontend.yml"):
        (app / "deploy" / name).write_text("services: {}\n", encoding="utf-8")
    (app / "scripts" / "deploy_component.py").write_text(
        "import os, sys\n"
        "with open(os.environ['MOCK_COMPONENT_LOG'], 'a', encoding='utf-8') as output:\n"
        "    output.write(' '.join(sys.argv[1:]) + '\\n')\n",
        encoding="utf-8",
    )
    return app


def _component_mock_bin(tmp_path):
    """提供满足入口预检的 Docker 替身，只记录而不访问本机 daemon。"""
    directory = tmp_path / "component-bin"
    directory.mkdir()
    (directory / "uname").write_text("#!/bin/sh\necho Linux\n", encoding="utf-8")
    (directory / "docker").write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = compose ] || [ \"$1\" = info ] || [ \"$1\" = volume ]; then exit 0; fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    (directory / "systemctl").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (directory / "sudo").write_text("#!/bin/sh\nexec \"$@\"\n", encoding="utf-8")
    for path in directory.iterdir():
        path.chmod(0o755)
    return directory


def test_component_entrypoints_append_distinct_suffixes_to_one_explicit_project_base(tmp_path):
    """同一 COMPOSE_PROJECT_NAME 启动后端和 Worker 时，入口必须生成互不冲突的项目名。"""
    app, bin_dir = _component_deployment_copy(tmp_path), _component_mock_bin(tmp_path)
    backend_env, worker_env = app / ".backend.env", app / ".worker.env"
    backend_env.write_text("API_PORT=18000\n", encoding="utf-8")
    worker_env.write_text("NODE_PORT=18001\n", encoding="utf-8")
    log = app / "components.log"
    environment = os.environ | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "COMPOSE_PROJECT_NAME": "shared-component-test",
        "MOCK_COMPONENT_LOG": str(log),
    }
    for name, environment_file in (("backend", backend_env), ("worker", worker_env)):
        result = subprocess.run(["bash", str(app / "deploy.sh"), "--component", name,
                                 "--env-file", str(environment_file)], cwd=app, env=environment, text=True,
                                capture_output=True, check=False)
        assert result.returncode == 0, result.stderr

    commands = log.read_text(encoding="utf-8").splitlines()
    assert any("--component backend --project shared-component-test-backend" in command for command in commands)
    assert any("--component worker --project shared-component-test-worker" in command for command in commands)


@pytest.mark.skipif(shutil.which("docker") is None, reason="需要 Docker Compose 仅作配置展开")
@pytest.mark.parametrize("name", ["database", "backend", "worker", "frontend"])
def test_real_compose_config_expands_each_component_without_printing_test_secrets(tmp_path, name):
    """真实 Docker Compose 只展开组件配置；测试捕获输出且不把密钥写入断言消息。"""
    version = subprocess.run(["docker", "compose", "version"], capture_output=True, text=True, check=False)
    if version.returncode:
        pytest.skip("Docker Compose 不可用")
    secret = secrets.token_urlsafe(24)
    values = _runtime_values() | {"BOOTSTRAP_TOKEN": secret, "INTERNAL_TOKEN": secret + "-internal"}
    values.update({
        "DATABASE_HOST": "127.0.0.1", "DATABASE_BIND_IP": "0.0.0.0", "MONGO_PORT_1": "27117",
        "MONGO_PORT_2": "27118", "MONGO_PORT_3": "27119", "MONGO_ROOT_USERNAME": "camera_admin",
        "MONGO_ROOT_PASSWORD": "encoded", "MONGO_REPLICA_KEY": base64.b64encode(secrets.token_bytes(48)).decode(),
        "MONGO_DATA_1": str(tmp_path / "mongo1"), "MONGO_DATA_2": str(tmp_path / "mongo2"),
        "MONGO_DATA_3": str(tmp_path / "mongo3"), "API_BIND_IP": "0.0.0.0", "API_PORT": "18000",
        "API_DATA_ROOT": str(tmp_path / "api"), "FORWARDED_ALLOW_IPS": "172.17.0.1",
        "NODE_ID": "component-test", "NODE_URL": "http://127.0.0.1:18001", "NODE_PORT": "18001",
        "HOST_LOG_ROOT": str(tmp_path / "worker"), "BACKEND_UPSTREAM": "http://172.17.0.1:18000",
        "FRONTEND_PORT": "15174", "DEPLOY_ENV_FILE": str(tmp_path / ".env"),
    })
    env_file = tmp_path / ".env"
    env_file.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    result = subprocess.run(["docker", "compose", "--env-file", str(env_file), "--file", str(root / "deploy" / f"{name}.yml"),
                             "config", "--format", "json"], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert json.loads(result.stdout)["services"]
    assert secret not in result.stderr


@pytest.mark.parametrize("address", ["http://0.0.0.0:8001", "http://[::]:8001", "http://host:0", "http://host:65536"])
def test_endpoint_rejects_wildcard_targets_and_invalid_ports(address):
    """公布地址必须可用作连接目标，不能误用监听地址或无效端口。"""
    with pytest.raises(ValueError):
        component.endpoint(address, "NODE_URL")


@pytest.mark.parametrize("address", ["http://node.example:8001", "http://[::1]:8001", "https://node.example"])
def test_endpoint_accepts_dns_ipv6_and_https(address):
    """允许 DNS、明确 IPv6 地址与 HTTPS 默认端口。"""
    component.endpoint(address, "NODE_URL")


@pytest.mark.parametrize("change", [
    {}, {"oldHost": "d" * 12}, {"phase": "STARTING"}, {"oldNamespace": None}, {"boot": "-" * 36},
    {"oldBoot": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "oldNamespace": 2}, {"instanceId": ""}, {"pidMode": "host"},
])
def test_worker_refused_port_requires_matching_private_container_generation(monkeypatch, change):
    """仅同一容器明确跨代时允许从旧监督记录提取 begin 候选，不能据此直接停机。"""
    identifier = "c" * 64
    payload = {"offline": True, "host": identifier[:12], "oldHost": identifier[:12],
               "boot": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "oldBoot": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", "namespace": 2, "oldNamespace": 1,
               "phase": "CHILD_RUNNING", "instanceId": "f" * 32} | change

    def run(command, deadline, **kwargs):
        if command[:3] == ["docker", "exec", identifier]:
            return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
        assert command[:2] == ["docker", "inspect"]
        return subprocess.CompletedProcess(command, 0, f'"{identifier[:12]}" "{payload.get("pidMode", "")}"', "")

    monkeypatch.setattr(component, "_run", run)
    if change:
        with pytest.raises(RuntimeError):
            component._worker_instance([], identifier, time.monotonic() + 10)
    else:
        assert component._worker_instance([], identifier, time.monotonic() + 10) == "f" * 32
