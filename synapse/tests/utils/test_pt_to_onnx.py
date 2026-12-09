import pytest

torch = pytest.importorskip("torch")
onnx = pytest.importorskip("onnx")

from synapse.utils.model_converter.pt_to_onnx import ONNX_OPSET, convert_pt_to_onnx


class TinyDecoder(torch.nn.Module):
    """Causal self-attention + LayerNorm: the ops a transformer decoder (e.g. Whisper) needs."""

    def __init__(self):
        super().__init__()
        self.norm = torch.nn.LayerNorm(8)

    def forward(self, x):
        t = x.shape[1]
        mask = torch.triu(torch.full((t, t), float("-inf")), diagonal=1)
        att = torch.softmax(x @ x.transpose(1, 2) + mask, -1)
        return self.norm(att @ x)


def test_transformer_decoder_exports_within_device_runtime_opset(tmp_path):
    pt = tmp_path / "m.pt"
    torch.save(TinyDecoder(), pt)
    out = convert_pt_to_onnx(str(pt), str(tmp_path / "m.onnx"), input_shape=(1, 4, 8))
    assert out, "export failed"
    g = onnx.load(out)
    assert {o.version for o in g.opset_import if o.domain in ("", "ai.onnx")} == {ONNX_OPSET}
    assert ONNX_OPSET <= 19  # ONNX Runtime 1.16.3 on device
    assert "Trilu" in {n.op_type for n in g.graph.node}
