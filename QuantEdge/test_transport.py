"""Local transport integration tests; no exchange credentials or remote calls."""
import asyncio
from concurrent.futures import Future
import http.client
import json
import os
import queue
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock

from collector import consume
from depth import DepthSession, depth_view
from engine import Journal
import test_foundation as fixtures
import test_depth as depth_fixtures


class LocalTransportTests(unittest.TestCase):
    def test_websocket_frames_reach_synchronized_book(self):
        try:
            from websockets.asyncio.server import serve
            from websockets.asyncio.client import connect
        except ImportError:
            self.skipTest("Install requirements.txt to test WebSocket transport.")

        async def exercise(directory):
            journal=Journal("paper",directory)
            futures={symbol:Future() for symbol in ("BTCUSDT","ETHUSDT")}
            for future in futures.values():
                future.set_result(depth_fixtures.seed())
            session=DepthSession(journal,submit=lambda symbol:futures[symbol])
            journal.set("stream_state","connected")
            async def handler(socket):
                for event in (depth_fixtures.diff(),depth_fixtures.diff(symbol="ETHUSDT"),
                              fixtures.event(),fixtures.event("ETHUSDT")):
                    await socket.send(json.dumps({"data":event}))
                await socket.wait_closed()
            try:
                async with serve(handler,"127.0.0.1",0) as server:
                    port=server.sockets[0].getsockname()[1]
                    async with connect(f"ws://127.0.0.1:{port}") as socket:
                        await asyncio.wait_for(consume(socket,journal,Mock(),depth=session,max_events=4),5)
                self.assertTrue(all(item["fresh"] for item in depth_view(journal)))
                self.assertEqual(journal.db.execute("SELECT count(*) FROM market_events").fetchone()[0],2)
            finally:
                session.close()
                journal.db.close()
        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(exercise(directory))

    def test_dashboard_http_headers_host_guard_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            for restart in range(2):
                env=dict(os.environ,QE_STATE_DIR=directory)
                process=subprocess.Popen([sys.executable,"quantedge.py","dashboard","--port","0"],
                                         cwd=Path(__file__).resolve().parent,env=env,
                                         stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
                try:
                    # A reader thread works for stdout pipes on Windows and Unix.
                    lines=queue.Queue(maxsize=1)
                    reader=threading.Thread(target=lambda:lines.put(process.stdout.readline()),daemon=True)
                    reader.start()
                    line=lines.get(timeout=10)
                    self.assertIn("http://127.0.0.1:",line)
                    port=int(line.split("127.0.0.1:")[1].split()[0])
                    connection=http.client.HTTPConnection("127.0.0.1",port,timeout=3)
                    try:
                        connection.request("GET","/")
                        response=connection.getresponse()
                        body=response.read().decode()
                        self.assertEqual(response.status,200)
                        self.assertIn("Collector health",body)
                        self.assertIn("No orders yet",body)
                        self.assertEqual(response.getheader("Cache-Control"),"no-store")
                        self.assertIn("frame-ancestors 'none'",response.getheader("Content-Security-Policy"))
                        connection.request("GET","/",headers={"Host":"attacker.example"})
                        denied=connection.getresponse()
                        denied.read()
                        self.assertEqual(denied.status,404)
                    finally:
                        connection.close()
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                    process.stdout.close()
                    process.stderr.close()
                    reader.join(timeout=2)


if __name__=="__main__":
    unittest.main()
