"""Station mode: the settings and failure handling a Jetson feeding IoTiView depends on."""
import importlib
import json
import socket
import threading
import time
import numpy as np
import pytest
from fastapi.testclient import TestClient
import backend.camera as camera_module
from backend.camera import CameraManager
from backend.config import ConfigStore, Settings
from backend.runtime import Runtime
from backend.storage import Database
from backend.watchdog import heartbeat

CALIBRATION = {'adapter': 'v4l2', 'device': 10, 'barcode_mode': 'data_matrix', 'exposure_compensation': 1.25}


@pytest.fixture
def defaults(tmp_path):
    path = tmp_path/'calibration.json'
    path.write_text(json.dumps(CALIBRATION))
    return path


def station_client(tmp_path, monkeypatch, **environment):
    monkeypatch.setenv('DPM_DATA', str(tmp_path))
    monkeypatch.setenv('DPM_STATION', '1')
    monkeypatch.delenv('DPM_TOKEN', raising=False)
    monkeypatch.delenv('DPM_ALLOW_QR', raising=False)
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    import backend.app as module
    return TestClient(importlib.reload(module).app)


def test_fresh_station_starts_from_the_calibration_not_the_browser_camera(tmp_path, defaults):
    store = ConfigStore(tmp_path, station=True, defaults=defaults)
    assert (store.settings.adapter, store.settings.device) == ('v4l2', 10)
    assert store.settings.exposure_compensation == 1.25
    # The camera producer reads this file at boot to restore exposure.
    assert json.loads((tmp_path/'settings.json').read_text())['adapter'] == 'v4l2'
    assert store.notes


def test_lab_installation_keeps_its_original_defaults(tmp_path, defaults):
    store = ConfigStore(tmp_path, defaults=defaults)
    assert store.settings.adapter == 'browser'
    assert not (tmp_path/'settings.json').exists()
    assert 'QR + Data Matrix' in store.presets()
    assert store.update({'barcode_mode': 'qr_and_data_matrix'}).barcode_mode == 'qr_and_data_matrix'


def test_station_repairs_saved_settings_that_break_iotiview(tmp_path, defaults):
    saved = Settings(adapter='browser', barcode_mode='qr_and_data_matrix', sharpen=1.5).model_dump()
    (tmp_path/'settings.json').write_text(json.dumps(saved))
    store = ConfigStore(tmp_path, station=True, defaults=defaults)
    assert (store.settings.adapter, store.settings.device, store.settings.barcode_mode) == ('v4l2', 10, 'data_matrix')
    assert store.settings.sharpen == 1.5  # Unrelated calibration is preserved.
    assert json.loads((tmp_path/'settings.json').read_text())['barcode_mode'] == 'data_matrix'


def test_station_keeps_valid_saved_settings_untouched(tmp_path, defaults):
    saved = Settings(adapter='v4l2', device=10, exposure_compensation=0.5).model_dump()
    (tmp_path/'settings.json').write_text(json.dumps(saved))
    store = ConfigStore(tmp_path, station=True, defaults=defaults)
    assert store.settings.exposure_compensation == 0.5 and not store.notes


def test_station_refuses_breaking_settings_and_hides_the_qr_preset(tmp_path, defaults):
    store = ConfigStore(tmp_path, station=True, defaults=defaults)
    with pytest.raises(ValueError, match='Browser camera'):
        store.update({'adapter': 'browser'})
    with pytest.raises(ValueError, match='QR decoding'):
        store.update({'barcode_mode': 'qr_and_data_matrix'})
    assert store.settings.adapter == 'v4l2' and store.settings.barcode_mode == 'data_matrix'
    presets = store.presets()
    assert 'QR + Data Matrix' not in presets
    assert all(preset['adapter'] != 'browser' for preset in presets.values())


def test_station_permits_qr_only_when_explicitly_allowed(tmp_path, defaults):
    store = ConfigStore(tmp_path, station=True, defaults=defaults, allow_qr=True)
    assert store.update({'barcode_mode': 'qr_and_data_matrix'}).barcode_mode == 'qr_and_data_matrix'
    assert 'QR + Data Matrix' in store.presets()
    assert ConfigStore(tmp_path, station=True, defaults=defaults, allow_qr=True).settings.barcode_mode == 'qr_and_data_matrix'


def test_station_api_reports_mode_and_rejects_breaking_settings(tmp_path, monkeypatch):
    with station_client(tmp_path, monkeypatch) as client:
        health = client.get('/api/health').json()
        assert health['station'] is True and 'commit' in health
        settings = client.get('/api/settings').json()
        assert (settings['adapter'], settings['device'], settings['barcode_mode']) == ('v4l2', 10, 'data_matrix')
        for breaking in ({'adapter': 'browser'}, {'barcode_mode': 'qr_and_data_matrix'}):
            response = client.patch('/api/settings', json=breaking)
            assert response.status_code == 422 and 'station' in response.json()['detail']
        assert client.get('/api/settings').json() == settings


def test_chromium_private_network_preflight_is_accepted(tmp_path, monkeypatch):
    # Chromium sends this from the public IoTiView origin before calling 127.0.0.1.
    with station_client(tmp_path, monkeypatch) as client:
        preflight = client.options('/api/status', headers={
            'Origin': 'https://uat.iotiview.io', 'Access-Control-Request-Method': 'GET',
            'Access-Control-Request-Private-Network': 'true'})
        assert preflight.status_code == 200
        assert preflight.headers['access-control-allow-private-network'] == 'true'
        refused = client.options('/api/status', headers={
            'Origin': 'https://example.org', 'Access-Control-Request-Method': 'GET',
            'Access-Control-Request-Private-Network': 'true'})
        assert refused.status_code == 400


def test_status_answers_while_the_decoder_holds_its_lock(tmp_path):
    runtime = Runtime(ConfigStore(tmp_path), Database(tmp_path/'test.sqlite3'), tmp_path)
    answered = []
    with runtime.lock:  # What a decode call that never returns looks like.
        reader = threading.Thread(target=lambda: answered.append(runtime.status()), daemon=True)
        reader.start()
        reader.join(timeout=2)
        assert answered and answered[0]['camera']['state'] == 'STOPPED'


def test_shared_virtual_camera_retries_until_stopped(monkeypatch):
    camera = CameraManager()
    opened = []

    class FailingThenWorking:
        def __init__(self, cfg): self.attempt = len(opened)
        def open(self): opened.append(self)
        def read(self):
            if self.attempt < 5:
                return False, None
            camera.stop_event.set()
            return True, np.zeros((10, 20, 3), np.uint8)
        def close(self): pass

    monkeypatch.setattr(camera_module, 'OpenCVAdapter', FailingThenWorking)
    monkeypatch.setattr(camera.stop_event, 'wait', lambda seconds: False)
    camera.config = Settings(adapter='v4l2', device=10)
    camera._run()
    assert len(opened) == 6 and camera.snapshot() is not None and camera.error is None


def test_other_sources_still_give_up_after_three_failures(monkeypatch):
    camera = CameraManager()
    opened = []

    class AlwaysFailing:
        def __init__(self, cfg): pass
        def open(self): opened.append(self)
        def read(self): return False, None
        def close(self): pass

    monkeypatch.setattr(camera_module, 'opencv_gstreamer', lambda: True)
    monkeypatch.setattr(camera_module, 'OpenCVAdapter', AlwaysFailing)
    monkeypatch.setattr(camera.stop_event, 'wait', lambda seconds: False)
    camera.config = Settings(adapter='csi')
    camera._run()
    assert len(opened) == 3 and camera.state == 'ERROR'


@pytest.mark.skipif(not hasattr(socket, 'AF_UNIX'), reason='systemd notification sockets are Unix-only')
def test_decode_loop_heartbeat_reaches_the_service_manager(tmp_path, monkeypatch):
    address = str(tmp_path/'notify')
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    listener.bind(address)
    listener.settimeout(2)
    monkeypatch.setenv('NOTIFY_SOCKET', address)
    runtime = Runtime(ConfigStore(tmp_path), Database(tmp_path/'test.sqlite3'), tmp_path)
    runtime.start_worker()
    try:
        assert listener.recv(64) == b'WATCHDOG=1'
    finally:
        runtime.close()
        listener.close()


def test_heartbeat_is_rate_limited_and_silent_outside_systemd(tmp_path, monkeypatch):
    monkeypatch.delenv('NOTIFY_SOCKET', raising=False)
    heartbeat()()  # No service manager: must not raise.
    if not hasattr(socket, 'AF_UNIX'):
        return
    address = str(tmp_path/'notify')
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    listener.bind(address)
    listener.setblocking(False)
    monkeypatch.setenv('NOTIFY_SOCKET', address)
    beat = heartbeat(interval=60)
    for _ in range(5):
        beat()
    time.sleep(0.05)
    assert listener.recv(64) == b'WATCHDOG=1'
    with pytest.raises(BlockingIOError):
        listener.recv(64)
    listener.close()


def test_station_resumes_capture_the_client_had_running(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(CameraManager, 'start', lambda self, cfg: started.append(cfg.adapter))
    with station_client(tmp_path, monkeypatch) as client:
        assert started == []  # A fresh station waits for the client.
        assert client.post('/api/camera/start').status_code == 200
        assert (tmp_path/'capture-wanted').exists()
    started.clear()
    with station_client(tmp_path, monkeypatch) as client:  # Restarted under an open scan dialog.
        assert started == ['v4l2']
        assert client.post('/api/camera/stop').status_code == 200
        assert not (tmp_path/'capture-wanted').exists()
    started.clear()
    with station_client(tmp_path, monkeypatch):  # Restarted after the dialog was closed.
        assert started == []


def test_lab_installation_never_starts_capture_by_itself(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(CameraManager, 'start', lambda self, cfg: started.append(cfg.adapter))
    (tmp_path/'capture-wanted').touch()
    monkeypatch.setenv('DPM_DATA', str(tmp_path))
    monkeypatch.delenv('DPM_STATION', raising=False)
    import backend.app as module
    with TestClient(importlib.reload(module).app):
        assert started == []
