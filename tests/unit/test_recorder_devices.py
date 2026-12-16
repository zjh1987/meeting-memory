"""Windows 录音设备合并与排序。"""

from desktop import recorder


class FakeSoundDevice:
    def __init__(self, devices, hostapis, default_index):
        self._devices = devices
        self._hostapis = hostapis
        self.default = type("Default", (), {"device": (default_index, -1)})

    def query_devices(self):
        return self._devices

    def query_hostapis(self):
        return self._hostapis


def _device(name, hostapi, channels=1, rate=48000):
    return {"name": name, "hostapi": hostapi,
            "max_input_channels": channels, "default_samplerate": rate}


def test_same_device_merged_and_labelled(monkeypatch):
    hostapis = [
        {"name": "MME"},
        {"name": "Windows DirectSound"},
        {"name": "Windows WASAPI"},
        {"name": "Windows WDM-KS"},
    ]
    devices = [
        _device("麦克风 (USB Audio Device)", 0),
        _device("麦克风 (USB Audio Device)", 2, channels=2),
        _device("立体声混音 (Realtek(R) Audio)", 0, channels=2),
        _device("麦克风阵列 (Realtek(R) Audio)", 0, channels=2),
        _device("线路输入 (USB Audio Device)", 0, channels=2),
        _device("扬声器 (Realtek(R) Audio)", 0, channels=0),
    ]
    monkeypatch.setattr(recorder, "sd", FakeSoundDevice(devices, hostapis, 0))

    result = recorder.list_input_devices()

    names = [item.label for item in result]
    assert len(result) == 3
    assert not any("立体声混音" in name for name in names)
    usb = [item for item in result if "USB Audio Device" in item.label
           and "线路输入" not in item.label]
    assert len(usb) == 1
    assert usb[0].kind == "外接"
    assert "（系统默认）" in usb[0].label
    # 外接设备排在前面，方便直接选到拾音器。
    assert result[0].kind == "外接"
    assert recorder.default_device_key(result) == usb[0].key


def test_truncated_mme_name_merged(monkeypatch):
    hostapis = [{"name": "MME"}, {"name": "Windows WASAPI"}]
    devices = [
        _device("Microphone (USB Audio Device Long Na", 0, channels=2),
        _device("Microphone (USB Audio Device Long Name)", 1, channels=2),
        _device("麦克风阵列 (Realtek(R) Audio)", 0, channels=2),
    ]
    monkeypatch.setattr(recorder, "sd", FakeSoundDevice(devices, hostapis, 1))

    result = recorder.list_input_devices()

    assert len(result) == 2
    merged = [item for item in result if "Microphone" in item.label]
    assert len(merged) == 1
    # 合并后保留更完整的设备名，并标记为系统默认。
    assert merged[0].label == "[外接] Microphone (USB Audio Device Long Name)（系统默认）"
