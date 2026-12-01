"""trace_codec: every backend is byte-identical to json.dumps(obj, ensure_ascii=False, default=str) (t_844bd60f)."""
import enum
import json
import os
import unittest
from pathlib import Path

import trace_codec


class Color(enum.IntEnum):
    RED = 1


class Name(str, enum.Enum):
    A = "a"


class Weird:
    def __str__(self):
        return "weird \"obj\" \u00e9"


class FloatSub(float):
    pass


def corpus():
    yield {}
    yield []
    yield {"t": 0.001, "wall": 1795869526.755, "ev": "rx", "src": "provider", "type": "session.started",
           "event": {"type": "session.started", "session": {"id": "rtc_u4_En8v", "expires_at": 1795388291}}}
    yield {"s": "plain ascii", "u": "caf\u00e9 \u0b87\u0bb2\u0bcd\u0bb2\u0bc8 \U0001F600 \u2028 \u2029"}
    yield {"esc": "\"quote\" \\back\\ /slash/ \n\r\t\b\f \x00\x01\x1f\x7f"}
    yield {"ints": [0, -1, 1, 2 ** 31, 2 ** 63 - 1, 2 ** 63, -(2 ** 63), 2 ** 64, 10 ** 40, -(10 ** 40)]}
    yield {"floats": [0.0, -0.0, 1.0, 1.5, 0.1, 1e-05, 1e-7, 123456789.123, 1e16, 1e22, 1.7976931348623157e308,
                      5e-324, float("nan"), float("inf"), float("-inf"), round(1795869526.7554, 3)]}
    yield {"bools": [True, False, None], "tuple": (1, "two", (3,)), "nested": {"a": {"b": {"c": [[], {}, [[]]]}}}}
    yield {1: "int key", 2.5: "float key", True: "bool key", None: "none key", -3: "neg"}
    yield {"enum": Color.RED, "strenum": Name.A, "fsub": FloatSub(2.5), "path": Path("/tmp/x y"), "obj": Weird(),
           "bytes": b"raw", "set": {1}}
    deep = [1]
    for _ in range(40):
        deep = {"d": [deep, 0]}
    yield {"long": "x" * 5000, "deep": deep}
    yield "top-level string"
    yield 42
    yield None
    yield [1, "a", None, True, 2.5]
    for p in sorted((Path(__file__).parent / "fixtures" / "takes").glob("take1*.jsonl"))[:2]:
        for raw in p.read_text().splitlines()[:400]:
            yield json.loads(raw)


class Backends(unittest.TestCase):
    def backends(self):
        names = ["python"]
        for name in ("rust", "go"):
            got = trace_codec.use(name)
            if got == name:
                names.append(name)
            elif os.environ.get("Z0LIVE_TRACE_CODEC_REQUIRE") == name:
                self.fail(f"required backend {name} did not load: {trace_codec.BACKEND_ERROR}")
        trace_codec.use(os.environ.get("Z0LIVE_TRACE_CODEC", trace_codec.DEFAULT))
        return names

    def tearDown(self):
        trace_codec.use(os.environ.get("Z0LIVE_TRACE_CODEC", trace_codec.DEFAULT))

    def test_byte_identical_to_stdlib(self):
        for name in self.backends():
            trace_codec.use(name)
            with self.subTest(backend=name):
                for obj in corpus():
                    want = json.dumps(obj, ensure_ascii=False, default=str)
                    self.assertEqual(trace_codec.dumps(obj), want)
                    self.assertEqual(trace_codec.line(obj), (want + "\n").encode("utf-8"))

    def test_lone_surrogate_is_a_value_error_for_line(self):
        for name in self.backends():
            trace_codec.use(name)
            with self.subTest(backend=name):
                self.assertEqual(trace_codec.dumps({"s": "a\ud800b"}),
                                 json.dumps({"s": "a\ud800b"}, ensure_ascii=False, default=str))
                with self.assertRaises(ValueError):
                    trace_codec.line({"s": "a\ud800b"})

    def test_unsupported_key_and_cycle_raise_like_stdlib(self):
        cyc = []
        cyc.append(cyc)
        for name in self.backends():
            trace_codec.use(name)
            with self.subTest(backend=name):
                with self.assertRaises(TypeError):
                    trace_codec.dumps({(1, 2): "tuple key"})
                with self.assertRaises((ValueError, RecursionError)):
                    trace_codec.dumps(cyc)

    def test_unknown_backend_falls_back_to_python(self):
        self.assertEqual(trace_codec.use("cobol"), "python")
        self.assertIn("cobol", trace_codec.BACKEND_ERROR)


if __name__ == "__main__":
    unittest.main()
