from synapse.api.nodes.disk_writer_pb2 import DiskWriterFormat
from synapse.client.nodes.disk_writer import DiskWriter


def test_format_defaults_to_hdf5():
    n = DiskWriter(filename="rec", storage_device_id=1)._to_proto()
    assert n.disk_writer.format == DiskWriterFormat.kHdf5


def test_binary_round_trips():
    proto = DiskWriter("rec", 2, format=DiskWriterFormat.kBinary)._to_proto().disk_writer
    back = DiskWriter._from_proto(proto)
    assert (back.filename, back.storage_device_id, back.format) == ("rec", 2, DiskWriterFormat.kBinary)
