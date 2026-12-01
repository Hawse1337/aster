"""Worker recovery must respect the launcher's ownership of a desktop."""
from unittest.mock import Mock, patch

from aster.aedt_host import SupervisedDesktop
from aster.runtime.runner import Attempt, RealRunManager


def test_attached_desktop_cannot_be_killed(tmp_path):
    desktop = SupervisedDesktop(tmp_path / "ansysedt.exe", 51111)
    with patch("aster.aedt_host.running_aedt", return_value=[800]), \
            patch("aster.aedt_host.aedt_reachable", return_value=True):
        assert desktop.ensure() and desktop.pid() == 800
    assert not desktop.stop(800)
    manager = RealRunManager(campaign_dir=tmp_path)
    assert not manager._kill_owned(Attempt(number=1, started=0., owned_pid=800))


def test_unreachable_unowned_process_is_left_for_recovery(tmp_path):
    desktop = SupervisedDesktop(tmp_path / "ansysedt.exe", 51111)
    with patch("aster.aedt_host.running_aedt", return_value=[800]), \
            patch("aster.aedt_host.aedt_reachable", return_value=False), \
            patch("aster.aedt_host.start_aedt") as launch:
        assert not desktop.ensure()
        launch.assert_not_called()


def test_owned_session_is_bound_to_pid_and_creation_time(tmp_path):
    import pytest
    psutil = pytest.importorskip("psutil")
    desktop = SupervisedDesktop(tmp_path / "ansysedt.exe", 51111)
    proc, child = Mock(), Mock()
    proc.pid, proc.create_time.return_value = 800, 100
    proc.children.return_value = [child]
    desktop.owned, desktop.created = proc, 100
    assert not desktop.stop(801)
    proc.kill.assert_not_called()
    with patch.object(psutil, "wait_procs", return_value=([], [])):
        assert desktop.stop(800)
    proc.kill.assert_called_once()
    child.kill.assert_called_once()
    desktop.owned, desktop.created = proc, 99
    proc.kill.reset_mock()
    desktop.stop(800)
    proc.kill.assert_not_called()
