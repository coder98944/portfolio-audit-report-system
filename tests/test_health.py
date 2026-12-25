from audit_system.health import system_status


def test_system_status_is_ready() -> None:
    assert system_status() == "ready"
