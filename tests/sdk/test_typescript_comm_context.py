"""Drive overlapping requests and cancellation through the TypeScript runner's JSON-lines entry point."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

SDK_DIR = Path(__file__).resolve().parents[2] / "sdk" / "typescript"
NODE = shutil.which("node")


def run_plugin(setup, messages):
    source = (
        'import { FloweriePlugin } from "./flowerie_sdk.ts";\n'
        "const plugin = new FloweriePlugin();\n" + setup + "\nawait plugin.run();"
    )
    completed = subprocess.run(
        [NODE, "--experimental-strip-types", "--input-type=module", "-e", source],
        cwd=SDK_DIR, input="".join(json.dumps(msg) + "\n" for msg in messages),
        text=True, capture_output=True, timeout=10, check=True,
    )
    replies = [json.loads(line) for line in completed.stdout.splitlines()]
    return {reply["id"]: reply["result"] for reply in replies}


def request(seq, operation, **params):
    return {"id": seq, "method": operation, "params": params}


@unittest.skipUnless(NODE, "Node.js required")
class TypeScriptCommTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        version = subprocess.check_output([NODE, "--version"], text=True)
        if tuple(map(int, version.strip().lstrip("v").split(".")[:2])) < (22, 6):
            raise unittest.SkipTest("direct TypeScript execution requires Node.js 22.6+")

    def test_overlapping_call_and_event_keep_their_trace(self):
        setup = """
          let releaseCall, releaseEvent, seenByEvent;
          const callGate = new Promise(resolve => { releaseCall = resolve; });
          const eventGate = new Promise(resolve => { releaseEvent = resolve; });
          plugin.expose("observe", async () => {
            await callGate;
            const ownTrace = plugin.commTrace();
            releaseEvent();
            return ownTrace;
          });
          plugin.on("hold", async () => {
            await eventGate;
            seenByEvent = plugin.commTrace();
          });
          plugin.registerHook("release", () => {
            releaseCall();
            return plugin.commTrace();
          });
          plugin.registerHook("seen", async () => { await eventGate; return seenByEvent; });
        """
        replies = run_plugin(setup, [
            request(1, "plugin.call", method="observe", request_id="r1", trace_id="call",
                    hop_count=1, source={"plugin_id": "caller"}),
            request(2, "plugin.event", name="hold", trace_id="event", hop_count=4,
                    source={"plugin_id": "sender"}),
            request(3, "hook", name="release"), request(4, "hook", name="seen"),
        ])
        self.assertEqual(replies[1]["result"], {
            "request_id": "r1", "trace_id": "call", "hop_count": 1, "source": {"plugin_id": "caller"}})
        self.assertEqual(replies[2], {"ok": True, "handled": 1})
        self.assertEqual(replies[3]["result"], {"request_id": "", "trace_id": "", "hop_count": 0, "source": {}})
        self.assertEqual(replies[4]["result"], {
            "request_id": "", "trace_id": "event", "hop_count": 4, "source": {"plugin_id": "sender"}})

    def test_full_cancel_cache_retains_recent_requests(self):
        messages = [request(i, "plugin.cancel", request_id=str(i)) for i in range(1, 258)]
        for seq, rid in [(300, 257), (301, 2), (302, 1), (303, 257)]:
            messages.append(request(seq, "plugin.call", method="go", request_id=str(rid)))
        replies = run_plugin('plugin.expose("go", () => "ran");', messages)
        for seq in (300, 301):
            self.assertEqual(replies[seq].get("error", {}).get("code"), "CANCELLED", replies[seq])
        for seq in (302, 303):
            self.assertEqual(replies[seq], {"ok": True, "result": "ran"})

    def test_first_config_save_creates_data_directory(self):
        with TemporaryDirectory() as tmp:
            data = Path(tmp) / "plugin-data"
            replies = run_plugin("", [
                request(1, "initialize", context={"data_dir": str(data)}),
                request(2, "config.set", values={"theme": "light"}),
            ])
            self.assertTrue(replies[2]["ok"], replies[2])
            self.assertEqual(json.loads((data / "config.json").read_text()), {"theme": "light"})

    def test_invalid_overlay_is_preserved_on_save(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            for original in ("[]", '{"theme":'):
                with self.subTest(original=original):
                    path.write_text(original)
                    replies = run_plugin("", [
                        request(1, "initialize", context={"data_dir": tmp}),
                        request(2, "config.set", values={"theme": "light"}),
                    ])
                    self.assertFalse(replies[2]["ok"])
                    self.assertEqual(path.read_text(), original)

    def test_emit_returns_structured_failure_for_invalid_payload(self):
        replies = run_plugin('plugin.expose("send", () => plugin.emit("notice", {bad: NaN}));', [
            request(1, "plugin.call", method="send"),
        ])
        self.assertTrue(replies[1]["ok"], replies[1])
        result = replies[1]["result"]
        self.assertEqual((result["ok"], result["delivered"], result["failed"]), (False, 0, []))
        self.assertEqual(result["error"]["code"], "SERIALIZATION_ERROR")

    def test_nested_result_matches_host_depth_limit(self):
        replies = run_plugin("""
          plugin.expose("nest", req => {
            let result = "leaf";
            for (let i = 0; i < req.params.depth; i++) result = {child: result};
            return result;
          });
        """, [request(n, "plugin.call", method="nest", params={"depth": n}) for n in (32, 33)])
        self.assertTrue(replies[32]["ok"])
        self.assertEqual(replies[33].get("error", {}).get("code"), "SERIALIZATION_ERROR")

    def test_sparse_array_cannot_silently_become_null(self):
        replies = run_plugin('plugin.expose("holes", () => Array(2));', [
            request(1, "plugin.call", method="holes"),
        ])
        self.assertEqual(replies[1].get("error", {}).get("code"), "SERIALIZATION_ERROR")
