import threading

import numpy as np
import pytest

from beamic_pro.bridge_client import BridgeClient
from beamic_pro.preview import PreviewFrame


def transport(raw, divisor, *, preview=True):
    client = object.__new__(BridgeClient)
    client.map_lock = threading.Lock()
    client.control_generation = 3
    memory = bytearray(8 + raw.nbytes)
    np.ndarray((1,), np.uint64, buffer=memory)[0] = 2
    np.ndarray(raw.shape, raw.dtype, buffer=memory, offset=8)[:] = raw
    client.maps = {'encoded': memory}
    frame = {'frame_id':1, 'coordinate_key':'fixed', 'received_ns':0}
    if not preview:
        frame.update(exposure_us=300, full_scale=4095, exposure_epoch=1,
                     exposure_verified=True, saturation_verified=True)
    descriptor = {'map_name':'encoded','shape':raw.shape,'dtype':raw.dtype.str,
                  'offset':0,'sequence':2,'control_generation':3,'preview_only':preview,
                  'wire_encoding':'fixed_point_int32_v1','normalization_divisor':divisor,
                  'frame':frame}
    return client, descriptor, memory


@pytest.mark.parametrize('divisor', [1, 2, 256, 1 << 30, -(1 << 31)])
@pytest.mark.parametrize('preview', [False, True])
def test_integer_transport_decodes_bit_exact_float64_and_owns_pixels(divisor, preview):
    raw = np.array([[-2147483648,-1234567,-1],[0,1,2147483647]],dtype='<i4')
    client, descriptor, memory = transport(raw,divisor,preview=preview)
    received = client.read_frame(descriptor)
    expected = np.array([[float(value)/divisor for value in row] for row in raw],np.float64)
    np.testing.assert_array_equal(received.pixels.view(np.uint64),expected.view(np.uint64))
    assert received.pixels.dtype == np.float64 and not received.pixels.flags.writeable
    assert received.metadata['wire_bytes'] == received.pixels.nbytes//2
    assert isinstance(received,PreviewFrame) == preview
    assert received.exposure_verified == (not preview)
    np.ndarray(raw.shape,raw.dtype,buffer=memory,offset=8)[:] = 99
    np.testing.assert_array_equal(received.pixels.view(np.uint64),expected.view(np.uint64))
    descriptor['sequence'] = 4
    assert client.read_frame(descriptor) is None
    descriptor['control_generation'] = 2
    assert client.read_frame(descriptor) is None


@pytest.mark.parametrize('divisor', [None, True, 0, 3, -256, 1 << 31, 256.0, '256'])
def test_invalid_integer_normalization_is_rejected(divisor):
    client, descriptor, _ = transport(np.array([[1,2]],dtype='<i4'),divisor)
    with pytest.raises(ValueError,match='归一化'):
        client.read_frame(descriptor)


def test_encoding_cannot_be_ignored_or_applied_to_wrong_dtype():
    client, descriptor, _ = transport(np.array([[1,2]],dtype='<f8'),256)
    with pytest.raises(ValueError,match='归一化'):
        client.read_frame(descriptor)
    descriptor['wire_encoding'] = 'unknown'
    with pytest.raises(ValueError,match='编码'):
        client.read_frame(descriptor)
    descriptor['wire_encoding'] = 'identity'
    with pytest.raises(ValueError,match='编码'):
        client.read_frame(descriptor)


def test_changed_seqlock_during_decode_discards_owned_output(monkeypatch):
    client, descriptor, memory = transport(np.array([[1,2]],dtype='<i4'),256)
    original_multiply = np.multiply
    def change_during_decode(*args,**kwargs):
        result = original_multiply(*args,**kwargs)
        np.ndarray((1,),np.uint64,buffer=memory)[0] = 4
        return result
    monkeypatch.setattr(np,'multiply',change_during_decode)
    assert client.read_frame(descriptor) is None
