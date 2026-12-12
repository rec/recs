from collections.abc import Callable, Sequence
from time import perf_counter
from typing import Any, cast, override

import numpy as np
from dvice import discovery
from dvice.device import DeviceDict, device_key, input_device_index
from threa import Runnable, Wrapper

from recs.base import app_command, times
from recs.base.prefix_dict import PrefixDict
from recs.base.types import SdType

from .source import Source, Update


class InputDevice(Source):
    def __init__(self, info: DeviceDict) -> None:
        self.info = info
        super().__init__(
            channels=cast(int, self.info['max_input_channels']),
            key=device_key(info),
            name=cast(str, self.info['name']),
            samplerate=int(self.info['default_samplerate']),
        )

    @override
    def input_stream(
        self,
        sdtype: SdType,
        update_callback: Callable[[Update], None],
        blocksize: int | None = None,
        *,
        latency: float | None = None,
    ) -> Runnable:
        from .profile_devices import FakeInputStream, inventory

        if (devices := inventory()) is not None:
            if not any(d['name'] == self.name for d in devices):
                raise ValueError(f'Unknown profiling device: {self.name}')
            return FakeInputStream(self.channels, sdtype, update_callback, blocksize)
        import sounddevice

        stream: sounddevice.InputStream

        def callback(
            indata: np.ndarray,
            frames: int,
            time: Any,
            status: int,
        ) -> None:
            started = perf_counter()
            timestamp = times.timestamp() - (time.currentTime - time.inputBufferAdcTime)
            array = indata.copy()
            update_callback(
                Update(
                    array,
                    timestamp,
                    str(status) if status else '',
                    perf_counter() - started,
                )
            )

        stream = sounddevice.InputStream(
            callback=callback,
            channels=self.channels,
            device=input_device_index(sounddevice.query_devices(), self.key),
            dtype=sdtype,
            samplerate=self.samplerate,
            **({'blocksize': blocksize} if blocksize is not None else {}),
            **({'latency': latency} if latency is not None else {}),
        )
        return Wrapper(stream)


InputDevices = PrefixDict[InputDevice]


def get_input_devices(
    devices: Sequence[DeviceDict], muted_device_name: str | None = None
) -> InputDevices:
    return PrefixDict(
        {
            d.key: d
            for i in devices
            if i['name'] != muted_device_name and (d := InputDevice(i)).channels
        }
    )


def query_devices() -> Sequence[DeviceDict]:
    return discovery.query_devices(app_command.command('query-devices'))


def input_devices() -> InputDevices:
    return get_input_devices(query_devices())
