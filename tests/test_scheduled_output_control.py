"""定时命令禁止任何位置包含输出开关，初始化命令保持可用。"""
import pytest
from camera_logs.common.models import InitialCommand, ScheduledCommand, TaskPatch
from pydantic import ValidationError


@pytest.mark.parametrize('command', ['outputOpen', 'outputClose', 'outputOpen;ls', 'ls;outputClose', 'echo outputOpen', 'OUTPUTOPEN; ls'])
def test_scheduled_output_control_rejected(command):
    with pytest.raises(ValidationError, match='定时命令禁止'):
        ScheduledCommand(command=command)
    with pytest.raises(ValidationError, match='定时命令禁止'):
        TaskPatch(version=1, scheduledCommands=[{'command': command}])
    assert InitialCommand(command=command).command == command


def test_custom_scheduled_command_preserved():
    assert ScheduledCommand(command='ls;uptime').command == 'ls;uptime'
